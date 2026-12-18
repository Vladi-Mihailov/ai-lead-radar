"""Бизнес-логика проверки одной задачи мониторинга штрафов. Ничего не знает
про Telegram/Scheduler/CommandDispatcher/конкретный сайт-источник — только
FineProvider (интерфейс) и оба Repository. Сам никогда не отправляет
уведомления (это ответственность FineNotificationCoordinator, используется
FineJob и FineCommand) — каждая новая detected_fines-строка рождается с
notification_sent_at=NULL, независимо от того, какой вызывающий код привёл
к её созданию (мониторинг, manual "Проверить сейчас", Add Car, manager
mass refresh или "fine check-all") — все штрафы попадают в единый
FineNotificationCoordinator.flush_pending() одинаково (см. задачу "Fix
Georgia fine notifications": ранее здесь существовал notification_policy
с веткой "silent", которой "fine check-all" подавлял именно эту
доставку — этот механизм удалён как единственный известный gap в
notification pipeline).

Перевод грузинского place/violation_description на русский (см.
reader/fines/translation.py) — тоже единственная точка: и background
(FineJob/ClientFineJob/archive), и manual "Проверить сейчас"
(SubscriptionService.check_now/check_now_task), и Add Car flow — все
вызывают ИСКЛЮЧИТЕЛЬНО check_task(), поэтому перевод/backfill/кеширование
реализованы один раз здесь, а не в каждом из этих caller'ов отдельно.
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Protocol

from reader.fines.detected_fine_repository import DetectedFineRepository
from reader.fines.models import (
    CheckResult,
    FineMonitoringTask,
    NewFineEvent,
    OneOffCheckResult,
    ParsedFineRecord,
)
from reader.fines.provider import (
    FineProvider,
    FineProviderError,
    PoliceGeBlockedError,
    PoliceGeUnavailableError,
    ProviderSearchResult,
    search_detailed,
)
from reader.fines.suppression import is_fine_output_suppressed
from reader.fines.task_repository import FineMonitoringTaskRepository
from reader.fines.translation import (
    FineTranslationError,
    TranslatedFineText,
    contains_georgian,
)

logger = logging.getLogger(__name__)

# "false-zero" guard (см. задачу "guard Georgia debt against false zero
# results") — сколько ждать перед повторным provider-запросом, когда
# предыдущая ЗАДОКУМЕНТИРОВАННАЯ задолженность > 0, а эта проверка внезапно
# вернула 0 — police.ge подтверждённо может отдать технически валидный
# success:true с пустым/усечённым results под нагрузкой (см. production
# incident: mass refresh уничтожил реальную задолженность P004XC163 и ещё
# 17 машин false-empty ответом). НЕ настраивается через config — это
# защитный технический таймаут одного provider-запроса, а не бизнес-
# параметр расписания.
_ZERO_CONFIRMATION_DELAY_SECONDS = 5.0


def _elapsed_ms(started_at: float) -> int:
    return round((time.monotonic() - started_at) * 1000)


def _records_total(records: list[ParsedFineRecord]) -> float:
    """COALESCE(amount, 0) — тот же принцип, что и везде в проекте (штраф без
    распознанной суммы не должен ронять проверку, см. reader/fines/parser.py)."""
    return sum((record.amount or 0.0) for record in records)


def _format_amount(value: float) -> str:
    return f"{value:g}"


def _pick_freshest_task(tasks: list[FineMonitoringTask]) -> FineMonitoringTask:
    """См. FineCheckService.check_plate_for_tasks — та же freshness/tie-
    break семантика, что и FineMonitoringTaskRepository.
    list_debt_car_groups() (max last_successful_checked_at, tie-break —
    БОЛЬШИЙ task.id), применённая к полным FineMonitoringTask вместо
    FineTaskDebtSnapshot (это ОТДЕЛЬНЫЕ данные — group listing читается
    ДО refresh, полные task-объекты запрашиваются ВНУТРИ refresh — но
    правило выбора "самого свежего" должно быть идентичным)."""
    return max(
        tasks,
        key=lambda t: (t.last_successful_checked_at or datetime.min.replace(tzinfo=timezone.utc), t.id),
    )


class FineStatusTrackerLike(Protocol):
    """Ровно то, что нужно отсюда от FineStatusTracker (см.
    reader/fines/payment_status.py) — статусы оплаты обновляются после
    КАЖДОЙ успешной полной проверки номера и каждой находки публичного
    feed'а, но сам этот модуль про статусы ничего не решает."""

    def record_full_check(
        self, car_number: str, records: list[ParsedFineRecord], *, complete: bool, empty_confirmed: bool,
    ) -> object: ...

    def record_listed(self, car_number: str, record: ParsedFineRecord) -> None: ...

    def record_source_updated_on(self, updated_on) -> None: ...

    def has_listed_receipts(self, car_number: str) -> bool: ...

    def is_paid(self, car_number: str, protocol_no: str) -> bool: ...


class FineTranslatorLike(Protocol):
    """Ровно то, что нужно отсюда от FineTranslationService (см.
    reader/fines/translation.py) — тот же приём Protocol, что и везде в
    проекте (BotMessageSenderLike/UserLookupLike и т.п.), чтобы тесты
    могли подменить перевод лёгким фейком без реального OpenAI клиента."""

    async def translate(
        self, *, place: str | None, violation_description: str | None,
    ) -> TranslatedFineText: ...


class FineCheckService:
    def __init__(
        self,
        provider: FineProvider,
        task_repository: FineMonitoringTaskRepository,
        detected_fine_repository: DetectedFineRepository,
        translator: FineTranslatorLike | None = None,
        *,
        zero_confirmation_delay_seconds: float = _ZERO_CONFIRMATION_DELAY_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        status_tracker: FineStatusTrackerLike | None = None,
        dedupe_known_receipts: bool = False,
    ):
        self._provider = provider
        # None — статусы оплаты не ведутся (операторский процесс
        # reader/main.py и существующие тесты) — поведение проверки не
        # меняется ни в чём.
        self._status_tracker = status_tracker
        # True — строка для ещё одной задачи номера рождается
        # "уведомлённой", если оператор уже уведомлён об этой квитанции
        # через другую задачу (см. _finalize). Включается только в боте
        # Грузии (reader/public_bot/main.py); операторский процесс и
        # существующие тесты — прежнее поведение.
        self._dedupe_known_receipts = dedupe_known_receipts
        self._task_repository = task_repository
        self._detected_fine_repository = detected_fine_repository
        # None — как и everywhere в проекте (см. UserRepository|None в
        # FineNotificationCoordinator) — означает "функциональность
        # недоступна" (см. задачу: нет OPENAI_API_KEY -> клиент видит
        # оригинальный грузинский текст вместо перевода), а не ошибку.
        self._translator = translator
        # False-zero guard (см. модульный докстрок про
        # _ZERO_CONFIRMATION_DELAY_SECONDS) — sleep инжектируется (тот же
        # приём, что и остальные Protocol-зависимости в проекте), чтобы
        # тесты могли подменить его лёгким фейком и не ждать реальные 5
        # секунд (см. тесты test_false_zero_confirmation.py).
        self._zero_confirmation_delay_seconds = zero_confirmation_delay_seconds
        self._sleep = sleep

    def provider_available(self) -> bool:
        """См. задачу "back off when police.ge is unavailable" — тонкий
        pass-through к FineProvider.is_available() (True по умолчанию для
        провайдеров без circuit breaker). Используется ИСКЛЮЧИТЕЛЬНО
        scheduled-джобами (FineJob/ArchiveFineJob) ЗАРАНЕЕ, чтобы
        пропустить батч целиком одним логом, а не вызывать check_task()
        для каждой задачи по отдельности, когда источник уже точно
        недоступен (см. задачу п.4: "do not generate hundreds of
        identical errors") — check_task() сам по себе остаётся
        единственным authoritative путём проверки, этот метод НЕ
        заменяет его собственную circuit-breaker проверку внутри
        PoliceGeSession.search_by_plate()."""
        return self._provider.is_available()

    async def check_task_or_read_cached(self, task: FineMonitoringTask) -> CheckResult:
        """Emergency Check Now / Add Car immediate check (см. задачу "back
        off when police.ge is unavailable" + "IMPORTANT PRODUCT DECISION —
        CHANGE PREVIOUS REQUIREMENT": "НЕ показываем пользователю никаких
        предупреждений о недоступности police.ge") — ЕДИНСТВЕННАЯ точка,
        где manual Check Now (SubscriptionService.check_now/check_now_task)
        и self-service Add Car (add_car) решают, звать ли реальный
        check_task() или читать последнее достоверное состояние из нашей
        БД. Circuit breaker открыт ДО вызова (provider_available()=False)
        ИЛИ открылся прямо во время ЭТОГО конкретного запроса (редкий
        TOCTOU race — check_task() сам вернул
        CheckResult.provider_unavailable=True) — в обоих случаях результат
        ОДИНАКОВЫЙ: read_last_known_state(), а не "попробуйте позже"/
        disclaimer (CheckResult.provider_unavailable остаётся полем
        CheckResult/используется FineJob/ArchiveFineJob'ом — ЭТОТ метод
        просто гарантирует, что ни один вызывающий его UI-путь никогда не
        увидит provider_unavailable=True наружу).

        Полностью READ-ONLY в ветке read_last_known_state (см. её докстрок)
        — ничего не пишет сверх того, что уже написал бы обычный
        check_task() в успешном случае."""
        if not self.provider_available():
            return self._read_last_known_state(task)

        result = await self.check_task(task)
        if result.provider_unavailable:
            return self._read_last_known_state(task)
        return result

    def read_last_known_state(self, task: FineMonitoringTask) -> CheckResult:
        """Последнее достоверное состояние задачи из БД без запроса к
        police.ge (см. _read_last_known_state) — для MAX-бота: результат
        только что законченной чужой проверки той же задачи без повторного
        запроса."""
        return self._read_last_known_state(task)

    def _read_last_known_state(self, task: FineMonitoringTask) -> CheckResult:
        """"Текущее состояние по нашей БД" — см. задачу "CAN IDENTIFY
        CURRENT/UNPAID FINES": detected_fines-строки задачи, чей
        last_seen_at не старше last_successful_checked_at ПОСЛЕДНЕЙ
        успешной проверки (см. DetectedFineRepository.list_current_for_
        task докстрок) — ровно то, что police.ge вернул В ПОСЛЕДНИЙ раз,
        когда он ещё отвечал. Задача свежая (перечитана из репозитория, а
        не доверяет переданному объекту — тот же приём, что и
        _zero_needs_confirmation).

        last_successful_checked_at is None (задача ни разу не прошла
        успешную проверку, например только что создана Add Car прямо
        во время outage) — current_fines=[] (см. задачу: "не выдавать
        historical detected_fines-историю за текущее состояние" —
        единственный честный fallback без единого достоверного снимка).
        Сознательно НЕ "error"/provider_unavailable=True — see задача:
        "НЕ показываем пользователю никаких предупреждений", 0 известных
        текущих штрафов показывается как обычное "штрафов не найдено".

        НИКАКИХ записей в БД: ни mark_seen, ни record_successful_check, ни
        create(), ни mark_notified — new_fines ВСЕГДА пуст (см. задачу
        "Emergency Check Now остаётся READ-ONLY") — current_fines ТОЛЬКО
        для отображения, уведомление оператору/клиенту НЕ запускается (оно
        уже было запущено, когда эти штрафы были обнаружены по-настоящему,
        см. FineNotificationCoordinator)."""
        fresh_task = self._task_repository.get(task.id) or task
        if is_fine_output_suppressed(fresh_task.car_number):
            # Denylist и здесь (см. reader/fines/suppression.py): строки,
            # сохранённые до него, не показываются и из кэша — тот же ответ,
            # что у check_task() для такого номера.
            return self._suppressed_result()
        if fresh_task.last_successful_checked_at is None:
            rows = []
        else:
            rows = self._detected_fine_repository.list_current_for_task(
                fresh_task.id, since=fresh_task.last_successful_checked_at,
            )
        current_fines = [
            NewFineEvent.from_detected_fine(row, label=fresh_task.label) for row in rows
        ]
        return CheckResult(
            status="ok",
            new_fines=[],
            current_fines=current_fines,
            error_message=None,
            total_fines_found=len(current_fines),
            duration_ms=0,
            from_cache=True,
        )

    async def _resolve_translation(
        self,
        record: ParsedFineRecord,
        *,
        existing_place_ru: str | None,
        existing_violation_description_ru: str | None,
    ) -> tuple[str | None, str | None]:
        """Итоговые (place_ru, violation_description_ru) для ЭТОГО
        прохода — уже переведённое из кеша БД, свежепереведённое, или то
        же самое (не грузинский текст/уже кешировано/перевод недоступен —
        см. TranslatedFineText/FineTranslationError). Один и тот же
        результат идёт и в DetectedFineRepository.create()/mark_seen()
        (backfill), и в NewFineEvent для manual check — вычисляется
        ровно один раз на штраф за проверку, ОДНИМ запросом на оба поля,
        когда оба нуждаются в переводе (см. задачу)."""
        if self._translator is None:
            return existing_place_ru, existing_violation_description_ru

        needs_place = existing_place_ru is None and contains_georgian(record.place)
        needs_description = (
            existing_violation_description_ru is None
            and contains_georgian(record.violation_description)
        )
        if not needs_place and not needs_description:
            return existing_place_ru, existing_violation_description_ru

        try:
            result = await self._translator.translate(
                place=record.place if needs_place else None,
                violation_description=(
                    record.violation_description if needs_description else None
                ),
            )
        except FineTranslationError:
            # Fail-open (см. задачу: "Ошибка translation API никогда не
            # должна ломать мониторинг штрафов") — НЕ логируем сам
            # грузинский текст (место/описание нарушения могут быть
            # специфичны для конкретного случая) здесь и внутри
            # FineTranslationService.translate уже залогирован факт сбоя.
            # Fallback — оставить то, что уже было (для новой строки —
            # None, format_fine_block() тогда покажет оригинал вместо
            # перевода, а не пустую строку/ошибку).
            logger.warning(
                "fine translation недоступен для car_number=%s — "
                "показываем оригинальный текст, мониторинг продолжается",
                record.car_number,
            )
            return existing_place_ru, existing_violation_description_ru

        return (
            result.place_ru if needs_place else existing_place_ru,
            result.violation_description_ru if needs_description else existing_violation_description_ru,
        )

    async def check_task(self, task: FineMonitoringTask) -> CheckResult:
        """Единственный authoritative check path (см. задачу "manager
        Statistics / refresh для обоих ботов" п.11 и задачу "guard Georgia
        debt against false zero results") — вызывается мониторингом,
        manual "Проверить сейчас", Add Car, manager mass refresh и "fine
        check-all" одинаково, поэтому false-zero guard ниже защищает ВСЕ
        эти пути разом, без отдельной реализации в каждом из них.

        False-zero guard: police.ge подтверждённо может вернуть технически
        валидный success:true с пустым/усечённым results под нагрузкой (см.
        production incident — mass refresh уничтожил реальную задолженность
        нескольких машин, включая P004XC163, именно так). Если ДО этой
        проверки задолженность была известна положительной
        (task.last_successful_total_amount > 0), а ЭТА проверка вернула
        total_amount == 0 — ноль НЕ считается authoritative сразу: делаем
        ОДИН повторный provider-запрос (после паузы), и уже ЕГО результат
        становится финальным. Явно НЕ рекурсия в check_task() — повторный
        запрос идёт напрямую через self._provider (см. _fetch()), а
        persistence/detected_fines/notification-логика (см. _finalize())
        выполняется РОВНО ОДИН раз, над финальным набором records, кто бы
        их ни предоставил — первая или вторая попытка.

        Denylisted car_number (см. reader/fines/suppression.py) — ПЕРВАЯ
        проверка в методе, ДО провайдера, ДО false-zero guard и ДО snapshot:
        провайдер вообще не вызывается, task_repository/detected_fine_repository
        не трогаются вовсе — last_check_status/last_successful_*/detected_fines
        остаются РОВНО такими, какими были (см. задачу: "не изменять
        historical records без необходимости"). Это гарантирует ЛЮБОМУ
        вызывающему коду (мониторинг/manual/Add Car/manager refresh/
        операторские команды/fine check-all — см. check_plate_for_tasks()
        ниже про тот же guard для группового пути) одинаковое поведение без
        отдельной реализации в каждом из них."""
        started_at = time.monotonic()

        if is_fine_output_suppressed(task.car_number):
            return self._suppressed_result()

        answered_at = datetime.now(timezone.utc)
        try:
            search_result, zero_confirmed, contradicted = await self._fetch_trusted(task.car_number, [task])
        except FineProviderError as exc:
            # Ошибка первого ИЛИ подтверждающего запроса — предыдущее
            # достоверное состояние (last_successful_*) остаётся
            # НЕТРОНУТЫМ: record_successful_check здесь не вызывается вовсе.
            return self._record_error(task, exc, started_at)

        records = search_result.records
        # Snapshot принятого результата — ДО медленной обработки штрафов
        # (перевод/detected_fines), см. _persist_snapshot.
        self._persist_snapshot(task, records)
        result = await self._finalize(task, records, started_at)
        self._track_full_check(
            task.car_number, search_result, zero_confirmed=zero_confirmed, contradicted=contradicted,
            answered_at=answered_at,
        )
        return result

    async def check_plate_for_tasks(
        self, car_number: str, tasks: list[FineMonitoringTask], *, refresh_page: bool = False,
        snapshot_only_tasks: list[FineMonitoringTask] | tuple = (),
    ) -> dict[int, CheckResult]:
        """См. задачу "Georgia debt deduplication by physical car_number" —
        когда НЕСКОЛЬКО fine_monitoring_tasks делят один и тот же
        car_number (production-находка: P004XC163, task 892 + task 1381),
        manager debt refresh должен сделать РОВНО ОДИН внешний
        police.ge-запрос (+ не более одного false-zero confirmation
        запроса, см. check_task() докстрок) на физический номер, а НЕ по
        одному на каждую задачу.

        Persistence/detected_fines/translation/notification-семантика для
        КАЖДОЙ задачи остаётся ПОЛНОСТЬЮ идентичной обычному check_task():
        _finalize() вызывается РОВНО ОДИН РАЗ НА ЗАДАЧУ (как и раньше),
        просто над уже ОБЩИМ, один раз полученным набором records, а не
        над независимо запрошенным для каждой задачи — ни одна задача не
        получает ни больше, ни меньше detected_fines-строк/уведомлений,
        чем при вызове check_task() по отдельности для КАЖДОЙ (см. задачу
        Part 6: "no duplicate/lost client notifications").

        False-zero guard (см. check_task() докстрок) применяется ОДИН раз
        для ВСЕЙ группы — "предыдущая известная задолженность" берётся у
        САМОЙ СВЕЖЕЙ задачи (см. _pick_freshest_task, та же freshness/
        tie-break семантика, что и list_debt_car_groups()), НЕ по каждой
        задаче отдельно (см. задачу Part 5: "must NOT independently
        perform the false-zero confirmation once per task").

        Provider ERROR (на любом из двух возможных запросов) — КАЖДАЯ
        задача группы получает СВОЙ error CheckResult (см. _record_error —
        last_successful_* остаётся нетронутым, per-task, как и раньше);
        успех — КАЖДАЯ задача получает результат _finalize() над одним и
        тем же records (см. задачу: "all relevant task rows for that
        plate receive consistent latest successful amount/state").

        Denylisted car_number (см. check_task() докстрок/reader/fines/
        suppression.py) — тот же guard, ДО провайдера, ОДИН раз для ВСЕЙ
        группы: КАЖДАЯ задача группы получает _suppressed_result(), ни один
        внешний запрос не выполняется. Используется DebtRefreshService.
        refresh() — но на практике не ожидается сработать там вовсе:
        list_debt_car_groups() (см. FineMonitoringTaskRepository) уже сам
        исключает denylisted car_number из кандидатов, см. докстрок
        list_tasks_with_known_debt(); guard здесь — страховка на случай
        будущего вызывающего кода, который решит передать car_number не
        через эту выборку."""
        started_at = time.monotonic()

        if is_fine_output_suppressed(car_number):
            return {task.id: self._suppressed_result() for task in tasks}

        # snapshot_only_tasks (вечерняя перепроверка, см. reader/public_bot/
        # daily_recheck.py) — неактивные задачи номера с положительным
        # снимком: им обновляется только снимок суммы (иначе машина
        # навсегда осталась бы в статистике долга), без строк detected_fines
        # и уведомлений — новый штраф уходит оператору ровно по задачам из
        # tasks. Они же — свидетельство долга для false-zero guard.
        answered_at = datetime.now(timezone.utc)
        try:
            search_result, zero_confirmed, contradicted = await self._fetch_trusted(
                car_number, [*tasks, *snapshot_only_tasks], refresh_page=refresh_page,
            )
        except FineProviderError as exc:
            return {task.id: self._record_error(task, exc, started_at) for task in tasks}

        records = search_result.records
        # Snapshot для ВСЕЙ группы сразу — до медленной обработки штрафов
        # первой же задачи (иначе остальные задачи группы оставались бы со
        # старым snapshot всё время обработки предыдущих).
        for task in [*tasks, *snapshot_only_tasks]:
            self._persist_snapshot(task, records)

        results = {
            task.id: await self._finalize(task, records, started_at)
            for task in tasks
        }
        # Статусы — ОДИН раз на физический номер (одна внешняя проверка).
        self._track_full_check(
            car_number, search_result, zero_confirmed=zero_confirmed, contradicted=contradicted,
            answered_at=answered_at,
        )
        return results

    async def check_plate_readonly(self, car_number: str) -> OneOffCheckResult:
        """Разовая проверка номера менеджером БЕЗ сохранения (см. задачу
        "GE-1: сервис проверки без сохранения") — номер не обязан быть на
        мониторинге, ни одна fine_monitoring_task не нужна:

        - denylist — та же ПЕРВАЯ проверка, что и в check_task(): provider
          не вызывается вовсе, результат снаружи неотличим от "штрафов нет";
        - запрос через ТОТ ЖЕ self._provider (в боте это
          AutoFailoverCheckNowProvider, см. reader/public_bot/main.py::
          build_check_now_provider) — failover на REDNET и circuit breaker
          работают ровно так же, как у "🔎 Проверить сейчас";
        - пустой ответ — ВСЕГДА ОДИН повторный запрос после паузы
          _zero_confirmation_delay_seconds (5 с): в отличие от
          _zero_needs_confirmation(), здесь нет snapshot'а, по которому
          можно отличить честный ноль от false-empty ответа police.ge,
          поэтому подтверждается любой пустой результат;
        - перевод — тот же _resolve_translation(), только без кэша из БД
          (fail-open, как и везде), для всех штрафов параллельно: менеджер
          ждёт ответ с "⏳";
        - FineProviderError первого ИЛИ повторного запроса — status="error"
          без отката к сохранённому состоянию: менеджер должен видеть, что
          проверка не выполнена, а не устаревшие данные.

        НИКОГДА не вызывает _persist_snapshot/_finalize/_record_error и не
        пишет ни в один репозиторий: в detected_fines не появляется ни
        одной строки, поэтому, если номер потом поставят на мониторинг, эти
        штрафы будут обнаружены как новые и уведомления уйдут как обычно
        (см. задачу: "без записи результатов в БД и уведомлений")."""
        started_at = time.monotonic()

        if is_fine_output_suppressed(car_number):
            return OneOffCheckResult(
                status="suppressed", car_number=car_number, fines=[], error_message=None, duration_ms=0,
            )

        zero_confirmed = False
        try:
            records = (await self._fetch(car_number)).records
            if not records:
                await self._sleep(self._zero_confirmation_delay_seconds)
                records = (await self._fetch(car_number)).records
                zero_confirmed = not records
        except FineProviderError as exc:
            logger.warning("Georgia one-off check plate=%s не выполнена: %s", car_number, exc)
            return OneOffCheckResult(
                status="error", car_number=car_number, fines=[], error_message=str(exc),
                duration_ms=_elapsed_ms(started_at),
                provider_unavailable=isinstance(exc, PoliceGeUnavailableError),
            )

        translations = await asyncio.gather(*(
            self._resolve_translation(record, existing_place_ru=None, existing_violation_description_ru=None)
            for record in records
        ))
        fines = [
            NewFineEvent.from_parsed_record(
                record, detected_fine_id=0, task_id=0, label=None,
                place_ru=place_ru, violation_description_ru=violation_description_ru,
            )
            for record, (place_ru, violation_description_ru) in zip(records, translations)
        ]

        logger.info(
            "Georgia one-off check plate=%s result_count=%d total=%s zero_confirmed=%s",
            car_number, len(records), _format_amount(_records_total(records)), zero_confirmed,
        )
        return OneOffCheckResult(
            status="ok", car_number=car_number, fines=fines, error_message=None,
            duration_ms=_elapsed_ms(started_at), zero_confirmed=zero_confirmed,
        )

    async def _fetch(self, car_number: str, *, refresh_page: bool = False) -> ProviderSearchResult:
        return await search_detailed(self._provider, car_number, refresh_page=refresh_page)

    async def _fetch_trusted(
        self, car_number: str, tasks: list[FineMonitoringTask], *, refresh_page: bool = False,
    ) -> tuple[ProviderSearchResult, bool, bool]:
        """Единственная реализация false-zero guard для check_task() и
        check_plate_for_tasks(): запрос к provider и, если результат —
        подозрительный ноль (см. _zero_needs_confirmation), ОДИН
        подтверждающий запрос после паузы; итоговый набор records — тот,
        что вернул последний запрос. FineProviderError любого из запросов
        поднимается — вызывающий код записывает error, НЕ трогая
        last_successful_*. Возвращает (весь ответ последнего запроса —
        records + count/дата обновления базы, см. ProviderSearchResult;
        подтверждён ли пустой ответ повторным запросом; опроверг ли повторный
        запрос пустой ответ — тогда ответ недостоверен для отсутствия
        квитанций, см. _track_full_check). Квитанции номера,
        ещё не признанные исчезнувшими (статусы оплаты), — тоже
        свидетельство долга: снимок задачи может быть нулевым (feed не
        обновляет снимок, а первый принятый пустой ответ обнуляет его),
        и без этого второй пустой ответ проходил бы без повторного запроса."""
        search_result = await self._fetch(car_number, refresh_page=refresh_page)
        records = search_result.records
        first_count = len(records)
        total = _records_total(records)
        confirmation = False

        if total == 0 and (self._zero_needs_confirmation(tasks) or self._has_listed_receipts(car_number)):
            confirmation = True
            await self._sleep(self._zero_confirmation_delay_seconds)
            search_result = await self._fetch(car_number)
            records = search_result.records
            logger.info(
                "Georgia zero confirmation plate=%s first_count=%d second_count=%d second_total=%s",
                car_number, first_count, len(records), _format_amount(_records_total(records)),
            )
            total = _records_total(records)

        logger.info(
            "Georgia fine check plate=%s result_count=%d total=%s zero_confirmation=%s",
            car_number, len(records), _format_amount(total), confirmation,
        )
        # Опровергнут — пустой первый ответ, а повторный нашёл записи.
        return search_result, confirmation and not records, confirmation and first_count == 0 and bool(records)

    def _has_listed_receipts(self, car_number: str) -> bool:
        if self._status_tracker is None:
            return False
        try:
            return self._status_tracker.has_listed_receipts(car_number)
        except Exception:
            # Не знаем — подтверждаем пустой ответ повторным запросом.
            logger.exception("Georgia fine status: не удалось прочитать статусы номера")
            return True

    def _zero_needs_confirmation(self, tasks: list[FineMonitoringTask]) -> bool:
        """Нулевой результат НЕ принимается сразу, если есть положительное
        свидетельство долга — по СВЕЖЕМУ состоянию из БД, а не по объекту
        task в памяти (параллельная проверка того же номера могла только что
        сохранить положительный snapshot — production P099XO36):

        - есть сохранённый snapshot (last_successful_total_amount не NULL) —
          решает он, как и раньше: > 0 -> подтверждать; подтверждённый 0 —
          авторитетен (без повторного запроса на каждой проверке);
        - snapshot ещё не сохранён ни у одной задачи (новая задача, первая
          проверка ещё идёт) — подтверждать, если у задачи уже есть строки
          detected_fines. Только как "свидетельство", не как сумма долга.

        Для группы (check_plate_for_tasks) — snapshot самой свежей задачи
        (та же _pick_freshest_task-семантика), detected_fines — любой."""
        fresh = [self._task_repository.get(task.id) or task for task in tasks]
        with_snapshot = [task for task in fresh if task.last_successful_total_amount is not None]
        if with_snapshot:
            return _pick_freshest_task(with_snapshot).last_successful_total_amount > 0
        return any(self._detected_fine_repository.has_detected_fines(task.id) for task in fresh)

    def _persist_snapshot(self, task: FineMonitoringTask, records: list[ParsedFineRecord]) -> None:
        """"Что показала эта успешная проверка" — сумма ровно принятого
        набора records (после false-zero guard). Сохраняется СРАЗУ после
        получения результата, до перевода/detected_fines/уведомлений (см.
        _finalize): иначе всё время медленной обработки (минуты для
        машины с десятком штрафов) snapshot оставался старым/NULL, и
        параллельная проверка того же номера не могла распознать
        подозрительный ноль (production P099XO36). Сбой последующей
        обработки (перевод — fail-open, уведомления — отдельный пайплайн)
        этот snapshot не отменяет: он отражает ответ provider'а, а не
        результат уведомления."""
        self._task_repository.record_check_result(task.id, last_check_status="ok", last_error=None)
        self._task_repository.record_successful_check(task.id, total_amount=_records_total(records))

    @staticmethod
    def _suppressed_result() -> CheckResult:
        """Denylisted car_number (см. reader/fines/suppression.py,
        check_task()/check_plate_for_tasks() докстроки) — ни provider, ни
        repository здесь не вызываются вовсе (см. вызывающие методы выше),
        duration_ms=0 честно отражает "работа не выполнялась". Пустые
        current_fines/new_fines и total_fines_found=0 — снаружи такой
        результат показывается ровно как успешная проверка без штрафов (см.
        CheckResult.shows_as_ok): suppression остаётся невидимой, а реальные
        данные не выходят ни в один ответ."""
        return CheckResult(
            status="suppressed", new_fines=[], current_fines=[],
            error_message=None, total_fines_found=0, duration_ms=0,
        )

    def _record_error(self, task: FineMonitoringTask, exc: FineProviderError, started_at: float) -> CheckResult:
        error_message = str(exc)
        self._task_repository.record_check_result(
            task.id, last_check_status="error", last_error=error_message
        )
        # Существующие detected_fines не трогаем вообще — сбой источника
        # не означает "штрафов нет", ничего не удаляем и не помечаем.
        return CheckResult(
            status="error",
            new_fines=[],
            current_fines=[],
            error_message=error_message,
            total_fines_found=0,
            duration_ms=_elapsed_ms(started_at),
            # См. задачу "back off when police.ge is unavailable" —
            # PoliceGeUnavailableError (circuit breaker открыт) отличается
            # от обычного одноразового FineProviderError только ЭТИМ
            # флагом, чтобы UI-слой мог показать отдельное сообщение.
            provider_unavailable=isinstance(exc, PoliceGeUnavailableError),
            provider_blocked=isinstance(exc, PoliceGeBlockedError),
        )

    def _track_full_check(
        self, car_number: str, search_result: ProviderSearchResult, *, zero_confirmed: bool,
        contradicted: bool = False, answered_at: datetime | None = None,
    ) -> None:
        """Статусы оплаты после успешной полной проверки (см.
        reader/fines/payment_status.py). Это дополнительный слой поверх уже
        сохранённого результата: его сбой не превращает успешную проверку в
        ошибку. Номер в журнал не пишется."""
        if self._status_tracker is None:
            return
        if not search_result.complete:
            logger.warning(
                "Georgia fine check: police.ge reported %s records, received %d — "
                "absent receipts are not treated as gone",
                search_result.reported_count, len(search_result.records),
            )
        elif search_result.reported_count is None:
            # Без data.count полноту ответа не проверить, а отсутствие
            # штрафа в ответе теперь сразу значит «оплачен» — такой ответ
            # квитанций не закрывает (найденные отмечаются).
            logger.warning(
                "Georgia fine check: police.ge answer without count — absent receipts are not treated as paid",
            )
        elif contradicted:
            # Первый ответ был пустым, повторный нашёл штрафы: источник только
            # что противоречил сам себе — найденные отмечаются, отсутствующие
            # оплаченными по правилу отсутствия не считаются.
            logger.warning(
                "Georgia fine check: an empty answer was contradicted by the confirmation — "
                "absent receipts are not treated as paid",
            )
        try:
            self._status_tracker.record_full_check(
                car_number, search_result.records,
                complete=search_result.complete and search_result.reported_count is not None and not contradicted,
                empty_confirmed=zero_confirmed, answered_at=answered_at,
            )
            if search_result.source_updated_on is not None:
                self._status_tracker.record_source_updated_on(search_result.source_updated_on)
        except Exception:
            logger.exception("Georgia fine status: не удалось обновить статусы после проверки")

    def _is_paid_receipt(self, car_number: str, record: ParsedFineRecord) -> bool:
        """🟢 по статусам (только там, где они ведутся; ключ — номер задачи,
        как у record_full_check). Сбой чтения статуса — как раньше: штраф
        считается неоплаченным, уведомление не теряется."""
        if self._status_tracker is None or not record.external_fine_id:
            return False
        try:
            return self._status_tracker.is_paid(car_number, record.external_fine_id)
        except Exception:
            logger.exception("Georgia fine status: не удалось прочитать статус оплаты квитанции")
            return False

    def _track_listed(self, car_number: str, record: ParsedFineRecord) -> None:
        if self._status_tracker is None:
            return
        try:
            self._status_tracker.record_listed(car_number, record)
        except Exception:
            logger.exception("Georgia fine status: не удалось отметить квитанцию из feed'а")

    async def persist_feed_match(
        self, task: FineMonitoringTask, record: ParsedFineRecord,
    ) -> CheckResult:
        """Для GeorgiaPublicFineFeedJob (см. задачу "Georgia fines
        incremental public-feed monitoring") — persist ОДНОЙ записи, уже
        полученной из публичного feed'а, напрямую через _finalize() (ТОТ
        ЖЕ dedup/translation/notification-подготовка, что и check_task(),
        см. его докстрок) — "Do NOT create a separate parallel fine
        model" (см. задачу).

        Сознательно НЕ вызывает _persist_snapshot() (last_successful_
        checked_at/last_successful_total_amount, см. check_task()) — ОДНА
        feed-строка это публикация ОДНОГО конкретного штрафа, а НЕ полный
        снимок текущей задолженности машины (в отличие от searchByAuto,
        который возвращает СРАЗУ все текущие штрафы) — перезаписывать
        "итоговую сумму" по одной найденной строке было бы неверно
        (ложный частичный снимок). False-zero guard не применим здесь:
        это не полноценная проверка машины, а точечное обнаружение
        одного конкретного, уже опубликованного штрафа.

        Denylist (см. reader/fines/suppression.py) — ТА ЖЕ первая
        проверка, что и в check_task(): если car_number попал в denylist
        ПОСЛЕ того, как задача уже существовала (редкий, но возможный
        порядок событий), feed НЕ должен обойти suppression стороной."""
        if is_fine_output_suppressed(task.car_number):
            return self._suppressed_result()

        started_at = time.monotonic()
        result = await self._finalize(task, [record], started_at)
        self._track_listed(task.car_number, record)
        return result

    async def _finalize(
        self, task: FineMonitoringTask, records: list[ParsedFineRecord], started_at: float,
    ) -> CheckResult:
        """records — ФИНАЛЬНЫЙ, уже решённый набор (см. check_task()) — эта
        часть ВСЕГДА выполняется РОВНО ОДИН раз за вызов check_task(),
        независимо от того, потребовался ли false-zero confirmation запрос
        или нет: dedup/detected_fines/translation/notification-семантика
        (см. задачу п.4/п.8: "нельзя дважды создать detected_fines/
        notification") идентична предыдущему поведению, просто теперь
        применяется к уже подтверждённому results, а не к первому попавшемуся
        ответу provider'а.

        Каждый генуинно НОВЫЙ fingerprint (ветка create() ниже) рождается с
        notification_sent_at=NULL — единое поведение для всех вызывающих
        кодов (см. модульный докстрок). Уже известные штрафы (mark_seen())
        никогда не создают notification независимо от этого."""
        new_fines: list[NewFineEvent] = []
        # ВСЕ штрафы этой проверки (новые и уже известные) — для manual
        # "Проверить сейчас" (см. CheckResult.current_fines). Фоновый
        # пайплайн его не читает вовсе, поэтому существующий new_fines/
        # notification-flow этим не затрагивается.
        current_fines: list[NewFineEvent] = []

        for record in records:
            existing = self._detected_fine_repository.get_by_fingerprint(
                task.id, record.fingerprint
            )

            if existing is not None:
                # Backfill расширенных полей для legacy-строк, созданных до
                # появления violation_date/amount/place/violation_description
                # (см. DetectedFineRepository.mark_seen — COALESCE не
                # затирает уже сохранённое значение). Перевод — тот же
                # backfill-принцип: если place_ru/violation_description_ru
                # уже сохранены — повторно не переводим (см. задачу:
                # "repeated scheduled/manual check -> no repeated
                # translation"); если ещё NULL, а текст грузинский —
                # переводим и сохраняем один раз (self-heal legacy rows).
                place_ru, violation_description_ru = await self._resolve_translation(
                    record,
                    existing_place_ru=existing.place_ru,
                    existing_violation_description_ru=existing.violation_description_ru,
                )
                self._detected_fine_repository.mark_seen(
                    existing.id,
                    violation_date=record.violation_date,
                    amount=record.amount,
                    place=record.place,
                    violation_description=record.violation_description,
                    place_ru=place_ru,
                    violation_description_ru=violation_description_ru,
                )
                current_fines.append(
                    NewFineEvent.from_parsed_record(
                        record, detected_fine_id=existing.id, task_id=task.id, label=task.label,
                        place_ru=place_ru, violation_description_ru=violation_description_ru,
                    )
                )
                continue

            place_ru, violation_description_ru = await self._resolve_translation(
                record, existing_place_ru=None, existing_violation_description_ru=None,
            )
            # Об этой квитанции этого номера оператор уже уведомлён через
            # ДРУГУЮ задачу — строка этой задачи рождается "уведомлённой"
            # (см. задачу "не создавать повторные уведомления об уже
            # известных штрафах": иначе перепроверка задачи, которая раньше
            # этот штраф не видела, прислала бы его оператору ещё раз).
            # Новая для всех задач квитанция уведомляется как и раньше — по
            # строке на задачу. Клиентам — дедуп по квитанции в
            # ClientDeliveryService.
            # 🟢 (оплата подтверждена) — не новый штраф ни для кого: новая
            # строка той же квитанции (карточка на police.ge изменилась,
            # другая задача номера, feed, возврат после ⚪) рождается
            # "уведомлённой" и в new_fines не попадает.
            paid = self._is_paid_receipt(task.car_number, record)
            already_known = paid or (
                self._dedupe_known_receipts
                and bool(record.external_fine_id)
                and self._detected_fine_repository.has_notified_protocol_for_car(
                    record.car_number, record.external_fine_id, exclude_task_id=task.id,
                )
            )
            try:
                created = self._detected_fine_repository.create(
                    monitoring_task_id=task.id,
                    car_number=record.car_number,
                    external_fine_id=record.external_fine_id,
                    fingerprint=record.fingerprint,
                    penalty_date=record.penalty_date,
                    due_date=record.due_date,
                    delivered_status=record.delivered_status,
                    raw_data=json.dumps(record.raw_data, ensure_ascii=False),
                    violation_date=record.violation_date,
                    amount=record.amount,
                    place=record.place,
                    violation_description=record.violation_description,
                    place_ru=place_ru,
                    violation_description_ru=violation_description_ru,
                    notification_sent_at=(
                        datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) if already_known else None
                    ),
                )
            except sqlite3.IntegrityError:
                # Конкурентная вставка между get_by_fingerprint() и create() —
                # кто-то другой уже создал эту же запись (тот же
                # (monitoring_task_id, fingerprint)). UNIQUE constraint не
                # должен ронять всю проверку — считаем штраф уже известным,
                # а не новым.
                existing = self._detected_fine_repository.get_by_fingerprint(
                    task.id, record.fingerprint
                )
                if existing is not None:
                    race_place_ru, race_violation_description_ru = await self._resolve_translation(
                        record,
                        existing_place_ru=existing.place_ru,
                        existing_violation_description_ru=existing.violation_description_ru,
                    )
                    self._detected_fine_repository.mark_seen(
                        existing.id,
                        violation_date=record.violation_date,
                        amount=record.amount,
                        place=record.place,
                        violation_description=record.violation_description,
                        place_ru=race_place_ru,
                        violation_description_ru=race_violation_description_ru,
                    )
                    current_fines.append(
                        NewFineEvent.from_parsed_record(
                            record, detected_fine_id=existing.id, task_id=task.id, label=task.label,
                            place_ru=race_place_ru,
                            violation_description_ru=race_violation_description_ru,
                        )
                    )
                continue

            event = NewFineEvent.from_detected_fine(created, label=task.label)
            if not paid:
                new_fines.append(event)
            current_fines.append(event)

        # Snapshot (record_check_result/record_successful_check) уже сохранён
        # ДО этого цикла — см. _persist_snapshot.
        return CheckResult(
            status="ok",
            new_fines=new_fines,
            current_fines=current_fines,
            error_message=None,
            total_fines_found=len(records),
            duration_ms=_elapsed_ms(started_at),
        )
