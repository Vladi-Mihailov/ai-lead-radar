"""TurkeyMonitoringService — плановый (21:00 Europe/Istanbul, раньше было
два слота — 13:00 и 21:00 — см. задачу "Change ONLY the scheduled Turkey
fines monitoring frequency") цикл
проверки всех активных подписок (см. design report п.8/п.12 задачи
"Перестроить UX Turkey test bot"): использует ТОТ ЖЕ
UnifiedTurkeyCheckService, что и ручная "🔎 Проверить сейчас"
(reader/turkey_bot/conversation.py) — разница только в инициаторе
(initiator="monitoring_<slot>") и notification policy (см. ChangeDetector
ниже — ручная проверка её не запускает вообще, всегда просто показывает
live-результат).

RETRY ORCHESTRATION (см. задачу "Retry orchestration Unified Turkey
checks" п.2/п.3/п.5) — ДВА уровня:
  1. Внутри ОДНОГО check() — до 25 попыток НА ПРОВАЙДЕРА при
     captcha_unavailable/captcha_rejected (см. reader/turkey_bot/unified/
     check_service.py — вся эта логика живёт там, здесь только
     max_attempts=_SCHEDULED_MAX_ATTEMPTS).
  2. Если ПОСЛЕ этих 25 попыток провайдер всё ещё ERROR именно из-за
     captcha (не transport_error/rate_limited/unexpected — см.
     _CAPTCHA_RETRY_ERROR_TYPES), планируется ОДИН retry ЧЕРЕЗ 5 минут
     (см. _maybe_enqueue_retry/_PendingRetry/run_due_retries) — ТОЛЬКО
     для этих конкретных провайдеров этой конкретной подписки (provider-
     specific state, см. задачу п.5), успешные providers первого прохода
     НЕ трогаются вообще (ни HTTP-запрос, ни новая строка в
     UnifiedCheckResult.providers, см. check_service.py::check(providers=...)).
     После этого retry — НИКАКОГО третьего прохода, независимо от
     результата (см. _run_retry — никогда не вызывает
     _maybe_enqueue_retry повторно).

ОЧЕРЕДЬ GİB (см. reader/turkey_bot/gib/daily_queue.py — решение владельца
"100 запросов GİB в сутки"; включается, когда переданы gib_queue и
gib_budget, как в reader/turkey_bot/main.py):
  - подписки одного номера проверяются подряд, GİB — один раз на номер:
    результат первой подписки (успех или ошибка) подставляется в проверки
    остальных подписок этого номера, у каждой — своя база сравнения и свои
    уведомления, как раньше;
  - номера идут в порядке очереди; GİB запрашивается, пока не исчерпан
    суточный лимит, не больше SCHEDULED_MAX_ATTEMPTS_PER_CAR попыток на
    номер; остальным номерам этого прохода GİB не запрашивается вовсе
    (строки GİB в их проверке нет — сохранённые суммы и база сравнения не
    меняются, уведомлений нет), Avrasya и KGM проверяются у всех;
  - GİB не входит в +5-минутный повтор: номер с ошибкой GİB завтра идёт в
    начале очереди;
  - проход, затянувшийся за полночь по Стамбулу, после полуночи GİB больше
    не запрашивает (никакого продолжения на бюджет следующих суток);
  - исход GİB записывается в очередь сразу после проверки первой подписки
    номера — до сохранения и уведомлений, — поэтому сбой сохранения не
    теряет его для остальных подписок номера;
  - сбой планирования очереди не отменяет проход: тогда в этом проходе GİB
    не запрашивается, Avrasya и KGM проверяются у всех;
  - итог прохода — одна строка лога "Turkey GİB queue" (только числа).

MAX-ПОДПИСЧИКИ (см. reader/max_bot/turkey/monitoring.py; max_hook передаётся
только при включённом MAX TR):
  - номер с Telegram-подписками проверяется как раньше; результат проверки
    его ПЕРВОЙ подписки (той, что запрашивала GİB) передаётся MAX-части
    вместе с id её сохранённой проверки — второй проверки номера и второй
    записи в истории ради MAX нет;
  - номер, на который подписаны только в MAX, проверяется ОДИН раз за проход
    по тем же правилам (Avrasya по выключателю, KGM, лимит GİB) и с тем же
    однократным +5-минутным повтором провайдеров, упавших на CAPTCHA (повтор
    — только если номер всё ещё обслуживается MAX);
  - очередь GİB (решение владельца 18.12.2026): в начале прохода — номера
    только MAX-подписчиков в порядке общей очереди GİB (давно не проверенные
    первыми, каждый проверенный уходит в конец — ротация без голодания), не
    больше MAX_GIB_RESERVE попыток из того же суточного лимита; затем номера
    Telegram-подписок в своём обычном порядке со всем остатком лимита
    (неизрасходованный резерв — им); в конце — номера MAX, которым резерва не
    хватило или чья MAX-часть заработала позже, из того, что осталось;
  - сбой MAX-части (БД MAX, отправка) логируется и не влияет на проверки и
    уведомления Telegram-подписчиков."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Protocol

from reader.turkey_bot.gib.daily_queue import (
    MAX_GIB_RESERVE,
    SCHEDULED_MAX_ATTEMPTS_PER_CAR,
    GibCheckQueue,
    GibDailyBudget,
    quota_day,
)
from reader.turkey_bot.monitoring.change_detector import detect_changes
from reader.turkey_bot.monitoring.notification_texts import (
    format_change_notification,
)
from reader.turkey_bot.monitoring.scheduler_job import next_monitoring_slot
from reader.turkey_bot.monitoring.subscription_repository import (
    TurkeyMonitoringSubscription,
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService
from reader.turkey_bot.unified.models import (
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository

logger = logging.getLogger(__name__)

_PROVIDERS = ("gib", "avrasya", "kgm")

# См. задачу п.2 — 25 попыток на провайдера для планового мониторинга (35
# для ручной проверки, см. reader/turkey_bot/conversation.py::
# _MANUAL_MAX_ATTEMPTS — сознательно РАЗНЫЙ лимит для другого режима).
_SCHEDULED_MAX_ATTEMPTS = 25

# См. задачу п.3 — РОВНО один retry, РОВНО через 5 минут, только для
# providers, упавших именно на CAPTCHA (не на transport_error/
# rate_limited/unexpected — см. _CAPTCHA_RETRY_ERROR_TYPES ниже, тот же
# принцип, что и retry-цикл внутри check_service.py).
_RETRY_DELAY = timedelta(minutes=5)
_CAPTCHA_RETRY_ERROR_TYPES = frozenset({"captcha_unavailable", "captcha_rejected"})

_PROVIDERS_WITHOUT_GIB = ("avrasya", "kgm")
# Ошибки GİB, которые не говорят ничего о самой машине: пауза после HTTP 429
# и исчерпанный суточный лимит. Номер сохраняет место в очереди.
_GIB_DEFERRED_ERROR_TYPES = frozenset({"rate_limited", "daily_quota"})


class NotifierLike(Protocol):
    async def send(self, *, telegram_chat_id: int, text: str) -> None: ...


class MaxMonitoringHookLike(Protocol):
    """MAX-подписчики (reader/max_bot/turkey/monitoring.py::MaxTurkeyMonitoringHook)."""

    def active_plates(self) -> set[str]: ...

    async def on_plate_result(
        self, plate: str, result: UnifiedCheckResult, *, initiator: str, run_id: int | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class _PendingRetry:
    """Provider-specific retry state (см. задачу п.5) — ОДНА запись на
    (subscription, набор упавших providers) одного планового цикла.
    Полностью in-memory (см. reader/jobs/scheduler.py — тот же приём, что
    и у TurkeyMonitoringJob._last_run_slot: сбрасывается при рестарте
    процесса, без персистентного состояния — 5-минутное окно короче
    любого разумного интервала обслуживания)."""

    subscription_id: int
    telegram_user_id: int
    telegram_chat_id: int
    plate: str
    providers: tuple[str, ...]
    slot_label: str
    retry_at: datetime
    # Результат повтора передаётся и MAX-части (повтор первой подписки номера).
    max_notify: bool = False
    # Номер только MAX-подписчиков: Telegram-сохранения и уведомлений нет.
    max_only: bool = False


@dataclass
class _GibBatchStats:
    """Итог очереди GİB одного прохода — только числа (без номеров)."""

    plates: int = 0
    requested: int = 0
    succeeded: int = 0
    failed: int = 0
    deferred: int = 0
    no_budget: int = 0
    already_today: int = 0


class TurkeyMonitoringService:
    def __init__(
        self,
        check_service: UnifiedTurkeyCheckService,
        run_repository: TurkeyCheckRunRepository,
        subscription_repository: TurkeyMonitoringSubscriptionRepository,
        notifier: NotifierLike,
        *,
        linked_clients=None,
        gib_queue: GibCheckQueue | None = None,
        gib_budget: GibDailyBudget | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_hook: MaxMonitoringHookLike | None = None,
        max_gib_reserve: int = MAX_GIB_RESERVE,
    ):
        self._check_service = check_service
        self._runs = run_repository
        self._subscriptions = subscription_repository
        self._notifier = notifier
        self._pending_retries: list[_PendingRetry] = []
        # Привязанные клиенты (см. reader/turkey_bot/client_links.py::
        # TurkeyLinkedClientNotifier) — получают изменения из ЭТОЙ ЖЕ
        # проверки подписки якоря, без второй проверки номера. None — фичи нет.
        self._linked_clients = linked_clients
        # Очередь и суточный бюджет GİB (см. модуль docstring) — только вместе;
        # None — прежний проход (GİB у каждой подписки, тесты).
        if (gib_queue is None) != (gib_budget is None):
            raise ValueError("gib_queue и gib_budget передаются только вместе")
        self._gib_queue = gib_queue
        self._gib_budget = gib_budget
        self._clock = clock
        # MAX-подписчики (см. модуль docstring); None — MAX TR выключен.
        self._max_hook = max_hook
        # Резерв попыток GİB для номеров только MAX-подписчиков (см. модуль docstring).
        self._max_gib_reserve = max_gib_reserve

    async def run_scheduled_batch(self, slot_label: str) -> None:
        now = self._clock()
        subscriptions = self._subscriptions.list_due(now=now)
        logger.info(
            "Turkey monitoring batch (slot=%s): %d активных подписок к проверке",
            slot_label, len(subscriptions),
        )
        if self._gib_queue is not None:
            await self._run_queue_batch(subscriptions, slot_label=slot_label, now=now)
            return
        max_notified: set[str] = set()
        for subscription in subscriptions:
            try:
                await self._check_one(
                    subscription, slot_label=slot_label, now=now,
                    max_notify=subscription.plate not in max_notified,
                )
                max_notified.add(subscription.plate)
            except Exception:
                # Одна упавшая подписка не должна останавливать батч (см.
                # design report п.4: провайдеры/подписки независимы).
                logger.exception(
                    "Turkey monitoring: ошибка при проверке plate=%s (subscription_id=%s)",
                    subscription.plate, subscription.id,
                )
        # Номера только MAX-подписчиков — после Telegram-подписок; список и
        # «обслуживается ли ещё» — на момент их проверки (см. модуль docstring).
        for plate in self._max_only_plates(subscriptions):
            if not self._max_still_serves(plate):
                continue
            try:
                await self._check_max_only_plate(plate, request_gib=True, slot_label=slot_label, now=now, stats=None)
            except Exception:
                logger.exception("Turkey monitoring: ошибка при проверке номера MAX-подписчиков")

    # ---- MAX-подписчики (см. модуль docstring) ----

    def _max_only_plates(self, subscriptions) -> list[str]:
        """Номера, на которые подписаны только в MAX (их Telegram-подписок в
        этом проходе нет). Сбой MAX-части — пустой список и запись в журнал."""
        if self._max_hook is None:
            return []
        try:
            max_plates = self._max_hook.active_plates()
        except Exception:
            logger.exception("Turkey monitoring: не удалось получить номера MAX-подписчиков — MAX в проходе пропущен")
            return []
        telegram_plates = {subscription.plate for subscription in subscriptions}
        return sorted(plate for plate in max_plates if plate not in telegram_plates)

    async def _max_on_result(
        self, plate: str, result: UnifiedCheckResult, *, initiator: str, run_id: int | None = None,
    ) -> None:
        """run_id — уже сохранённая проверка Telegram-подписки этого номера
        (MAX-подписчикам выдаётся она же); None — проверка только для MAX."""
        if self._max_hook is None:
            return
        try:
            await self._max_hook.on_plate_result(plate, result, initiator=initiator, run_id=run_id)
        except Exception:
            logger.exception("Turkey monitoring: MAX-часть не обработала результат номера — проход продолжается")

    def _max_still_serves(self, plate: str) -> bool:
        if self._max_hook is None:
            return False
        try:
            return plate in self._max_hook.active_plates()
        except Exception:
            logger.exception("Turkey monitoring: не удалось получить номера MAX-подписчиков — повтор пропущен")
            return False

    async def _check_max_only_plate(
        self, plate: str, *, request_gib: bool, slot_label: str, now: datetime, stats: _GibBatchStats | None,
    ) -> UnifiedCheckResult:
        """Одна проверка номера только MAX-подписчиков: те же провайдеры,
        лимиты и правила очереди GİB, что и у номера Telegram-подписки."""
        if stats is not None:
            result = await self._check_service.check(
                plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled",
                providers=None if request_gib else _PROVIDERS_WITHOUT_GIB,
                gib_max_attempts=SCHEDULED_MAX_ATTEMPTS_PER_CAR,
            )
            if request_gib:
                self._record_gib_outcome(
                    plate, result.provider_result("gib"), at=self._clock(), day=quota_day(now), stats=stats,
                )
        else:
            result = await self._check_service.check(plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled")
        await self._max_on_result(plate, result, initiator=f"max_monitoring_{slot_label}")
        self._maybe_enqueue_max_retry(plate, result, slot_label=slot_label, now=now)
        return result

    def _maybe_enqueue_max_retry(self, plate: str, result: UnifiedCheckResult, *, slot_label: str, now: datetime) -> None:
        failed_providers = tuple(
            p.provider for p in result.providers
            if p.status == ProviderStatus.ERROR and p.error_type in _CAPTCHA_RETRY_ERROR_TYPES
            and not (self._gib_queue is not None and p.provider == "gib")
        )
        if not failed_providers:
            return
        self._pending_retries.append(_PendingRetry(
            subscription_id=0, telegram_user_id=0, telegram_chat_id=0, plate=plate,
            providers=failed_providers, slot_label=slot_label, retry_at=now + _RETRY_DELAY,
            max_notify=True, max_only=True,
        ))
        logger.info(
            "Turkey monitoring: запланирован retry через 5 минут (номер MAX-подписчиков) providers=%s slot=%s",
            failed_providers, slot_label,
        )

    async def check_now_and_notify_if_changed(
        self, subscription: TurkeyMonitoringSubscription, *, initiator: str,
    ) -> UnifiedCheckResult:
        """Публичный вход, переиспользуемый run_scheduled_batch — оставлен
        отдельным методом, чтобы его можно было вызвать и вне планового
        батча (например, из ручного теста), не дублируя save/detect/notify
        логику."""
        now = self._clock()
        if self._gib_queue is not None:
            # Те же правила очереди GİB, что и у планового прохода.
            stats = _GibBatchStats(plates=1)
            queued = {entry.plate for entry in self._plan_gib([subscription.plate], now=now)}
            return await self._check_plate(
                subscription.plate, [subscription],
                request_gib=self._may_request_gib(subscription.plate, queued, stats, pass_day=quota_day(now)),
                slot_label=initiator, now=now, stats=stats,
            )
        return await self._check_one(subscription, slot_label=initiator, now=now)

    # ---- Очередь GİB (см. модуль docstring) ----

    def _last_gib_success_at(self, plate: str) -> datetime | None:
        """Последняя успешная проверка GİB номера по уже сохранённой истории —
        начальное место номера, впервые попавшего в очередь."""
        _last_attempt, last_success = self._runs.get_latest_provider_results_for_plate(plate, "gib")
        return last_success.finished_at if last_success is not None else None

    def _plan_gib(self, plates, *, now: datetime):
        return self._gib_queue.plan(plates, now=now, seed_last_success=self._last_gib_success_at)

    def _may_request_gib(self, plate: str, queued: set[str], stats: _GibBatchStats, *, pass_day: str) -> bool:
        if plate not in queued:
            stats.already_today += 1
            return False
        try:
            # После полуночи по Стамбулу этот проход GİB больше не запрашивает.
            exhausted = quota_day(self._clock()) != pass_day or self._gib_budget.remaining_today() <= 0
        except Exception:
            logger.exception("Turkey GİB queue: не удалось прочитать суточный лимит — GİB для номера пропущен")
            exhausted = True
        if exhausted:
            stats.no_budget += 1
            return False
        stats.requested += 1
        return True

    async def _run_queue_batch(self, subscriptions, *, slot_label: str, now: datetime) -> None:
        by_plate: dict[str, list[TurkeyMonitoringSubscription]] = {}
        for subscription in subscriptions:
            by_plate.setdefault(subscription.plate, []).append(subscription)
        try:
            queue = [entry.plate for entry in self._plan_gib(by_plate, now=now)]
            queue_ok = True
        except Exception:
            # Без очереди GİB в этом проходе не запрашивается; Avrasya и KGM —
            # у всех, как обычно.
            logger.exception("Turkey GİB queue: не удалось построить очередь — GİB в этом проходе пропущен")
            queue, queue_ok = [], False
        queued = set(queue)
        # Сначала номера в порядке очереди GİB, затем уже пробованные сегодня
        # (им — только Avrasya и KGM).
        ordered = queue + [plate for plate in by_plate if plate not in queued]
        stats = _GibBatchStats(plates=len(by_plate))
        pass_day = quota_day(now)
        reserved: set[str] = set()
        reserve_used = 0
        if queue_ok:
            reserved, reserve_used = await self._run_max_reserve(
                subscriptions, slot_label=slot_label, now=now, stats=stats, pass_day=pass_day,
            )
        for plate in ordered:
            try:
                await self._check_plate(
                    plate, by_plate[plate],
                    request_gib=self._may_request_gib(plate, queued, stats, pass_day=pass_day),
                    slot_label=slot_label, now=now, stats=stats,
                )
            except Exception:
                logger.exception("Turkey monitoring: ошибка при проверке номера в очереди GİB")
        max_checked = len(reserved) + await self._run_max_only_queue(
            subscriptions, slot_label=slot_label, now=now, stats=stats, pass_day=pass_day, queue_ok=queue_ok,
            skip=reserved,
        )
        try:
            used = self._gib_budget.used_today()
        except Exception:
            used = -1
        logger.info(
            "Turkey GİB queue (slot=%s): номеров=%d, запрошено=%d, успешно=%d, ошибка=%d, отложено=%d, "
            "без запроса (лимит/полночь)=%d, уже пробовали сегодня=%d, запросов за сутки=%d/%d%s",
            slot_label, stats.plates, stats.requested, stats.succeeded, stats.failed, stats.deferred,
            stats.no_budget, stats.already_today, used, self._gib_budget.daily_limit,
            # Строка без MAX — прежняя; с MAX — сколько номеров только MAX-подписчиков.
            (f", из них только MAX={max_checked} (резерв MAX: {reserve_used}/{self._max_gib_reserve} попыток)"
             if max_checked else ""),
        )

    async def _run_max_reserve(
        self, subscriptions, *, slot_label: str, now: datetime, stats: _GibBatchStats, pass_day: str,
    ) -> tuple[set[str], int]:
        """Резерв GİB номеров только MAX-подписчиков — в начале прохода (см.
        модуль docstring): по очереди GİB, пока в резерве есть попытки, и только
        номера, которые MAX всё ещё обслуживает. Возвращает проверенные номера
        (в конце прохода их больше не проверяют) и израсходованные попытки."""
        if self._max_gib_reserve <= 0:
            return set(), 0
        max_plates = self._max_only_plates(subscriptions)
        if not max_plates:
            return set(), 0
        try:
            queue = [entry.plate for entry in self._plan_gib(max_plates, now=now)]
            used_before = self._gib_budget.used_today()
        except Exception:
            logger.exception("Turkey GİB queue: резерв MAX не построен — номера MAX проверяются в конце прохода")
            return set(), 0
        queued = set(queue)
        checked: set[str] = set()
        try:
            # Сбой резерва (чтение БД при входе) не прерывает проход: номера
            # MAX, до которых он не дошёл, проверяются в конце прохода.
            with self._gib_budget.reserve_for(self._max_gib_reserve):
                for plate in queue:
                    try:
                        if self._gib_budget.remaining_today() <= 0:
                            break
                    except Exception:
                        logger.exception("Turkey GİB queue: не удалось прочитать резерв MAX")
                        break
                    if not self._max_still_serves(plate):
                        continue
                    checked.add(plate)
                    try:
                        stats.plates += 1
                        await self._check_max_only_plate(
                            plate, request_gib=self._may_request_gib(plate, queued, stats, pass_day=pass_day),
                            slot_label=slot_label, now=now, stats=stats,
                        )
                    except Exception:
                        logger.exception("Turkey monitoring: ошибка при проверке номера MAX-подписчиков в резерве GİB")
        except Exception:
            logger.exception("Turkey GİB queue: резерв MAX прерван — остальные номера MAX проверяются в конце прохода")
        try:
            spent = self._gib_budget.used_today() - used_before
        except Exception:
            spent = -1
        return checked, spent

    async def _run_max_only_queue(
        self, subscriptions, *, slot_label: str, now: datetime, stats: _GibBatchStats, pass_day: str, queue_ok: bool,
        skip: set[str] = frozenset(),
    ) -> int:
        """Номера только MAX-подписчиков — ПОСЛЕ всех номеров Telegram-подписок,
        в остатке того же суточного лимита GİB. Список берётся сейчас (к концу
        прохода MAX-часть успевает запуститься после рестарта процесса), и
        перед каждым номером — снова: MAX поставлен на паузу / перестал
        работать / подписку сняли — номер не проверяется (ни GİB, ни KGM).
        Возвращает, сколько таких номеров проверено. skip — уже проверенные в
        резерве MAX в начале прохода."""
        max_plates = [plate for plate in self._max_only_plates(subscriptions) if plate not in skip]
        if not max_plates:
            return 0
        queue: list[str] = []
        planned = False
        if queue_ok:
            try:
                queue = [entry.plate for entry in self._plan_gib(max_plates, now=now)]
                planned = True
            except Exception:
                logger.exception("Turkey GİB queue: очередь номеров MAX-подписчиков не построена — им без GİB")
        queued = set(queue)
        checked = 0
        for plate in queue + [plate for plate in max_plates if plate not in queued]:
            if not self._max_still_serves(plate):
                continue
            try:
                request_gib = planned and self._may_request_gib(plate, queued, stats, pass_day=pass_day)
                stats.plates += 1
                checked += 1
                await self._check_max_only_plate(
                    plate, request_gib=request_gib, slot_label=slot_label, now=now, stats=stats,
                )
            except Exception:
                logger.exception("Turkey monitoring: ошибка при проверке номера MAX-подписчиков в очереди GİB")
        return checked

    async def _check_plate(
        self, plate: str, subscriptions: list[TurkeyMonitoringSubscription], *, request_gib: bool,
        slot_label: str, now: datetime, stats: _GibBatchStats,
    ) -> UnifiedCheckResult | None:
        """Подписки одного номера подряд; GİB — один раз на номер (см. модуль
        docstring). Возвращает результат первой подписки."""
        first_result = None
        gib_result: ProviderCheckResult | None = None

        def take_gib(result: UnifiedCheckResult) -> None:
            # Сразу после проверки, до сохранения и уведомлений (см. модуль docstring).
            nonlocal gib_result
            gib_result = result.provider_result("gib")
            self._record_gib_outcome(plate, gib_result, at=self._clock(), day=quota_day(now), stats=stats)

        for index, subscription in enumerate(subscriptions):
            try:
                if index == 0:
                    result = await self._check_one(
                        subscription, slot_label=slot_label, now=now,
                        providers=None if request_gib else _PROVIDERS_WITHOUT_GIB,
                        gib_max_attempts=SCHEDULED_MAX_ATTEMPTS_PER_CAR,
                        on_checked=take_gib if request_gib else None,
                        max_notify=True,
                    )
                    first_result = result
                else:
                    await self._check_one(
                        subscription, slot_label=slot_label, now=now,
                        providers=_PROVIDERS_WITHOUT_GIB, reuse_gib=gib_result,
                    )
            except Exception:
                logger.exception(
                    "Turkey monitoring: ошибка при проверке подписки (subscription_id=%s)", subscription.id,
                )
        return first_result

    def _record_gib_outcome(
        self, plate: str, gib_result: ProviderCheckResult | None, *, at: datetime, day: str,
        stats: _GibBatchStats,
    ) -> None:
        if gib_result is None:
            return
        try:
            self._apply_gib_outcome(plate, gib_result, at=at, day=day, stats=stats)
        except Exception:
            # Сбой записи очереди не должен ломать проверку подписки: номер
            # просто сохранит прежнее место в очереди.
            logger.exception("Turkey GİB queue: не удалось записать исход проверки GİB")

    def _apply_gib_outcome(
        self, plate: str, gib_result: ProviderCheckResult, *, at: datetime, day: str, stats: _GibBatchStats,
    ) -> None:
        if gib_result.status != ProviderStatus.ERROR:
            self._gib_queue.record_success(plate, at=at, day=day)
            stats.succeeded += 1
        elif gib_result.error_type in _GIB_DEFERRED_ERROR_TYPES:
            # Не ошибка машины: место в очереди сохраняется.
            stats.deferred += 1
        else:
            self._gib_queue.record_failure(plate, at=at, day=day)
            stats.failed += 1

    def has_due_retries(self, now: datetime) -> bool:
        """См. reader/turkey_bot/monitoring/scheduler_job.py::
        TurkeyMonitoringRetryJob.should_run — True, если хотя бы один
        запланированный retry уже наступил."""
        return any(retry.retry_at <= now for retry in self._pending_retries)

    async def run_due_retries(self, now: datetime) -> None:
        """См. задачу п.3 — обрабатывает ВСЕ наступившие retry (обычно
        один, но батч мог поставить несколько подписок в очередь на один
        и тот же +5 минут слот). Каждый retry удаляется из очереди СРАЗУ
        (до запуска), чтобы упавший retry не застрял и не повторялся
        бесконечно (см. задачу: "Никаких бесконечных retries")."""
        due = [retry for retry in self._pending_retries if retry.retry_at <= now]
        if not due:
            return
        self._pending_retries = [retry for retry in self._pending_retries if retry.retry_at > now]
        for retry in due:
            try:
                await self._run_retry(retry)
            except Exception:
                logger.exception(
                    "Turkey monitoring retry: ошибка при повторной проверке plate=%s providers=%s",
                    retry.plate, retry.providers,
                )

    async def _check_one(
        self, subscription: TurkeyMonitoringSubscription, *, slot_label: str, now: datetime,
        providers: tuple[str, ...] | None = None, gib_max_attempts: int | None = None,
        reuse_gib: ProviderCheckResult | None = None,
        on_checked: Callable[[UnifiedCheckResult], None] | None = None,
        max_notify: bool = False,
    ) -> UnifiedCheckResult:
        # Baseline — ПО ПОДПИСЧИКУ, а не по всему номеру (см.
        # TurkeyCheckRunRepository.get_last_successful_provider_result_for_
        # subscriber): чужая ручная проверка, manager_refresh или run
        # другого подписчика того же номера (в том числе раньше в ЭТОМ
        # батче) больше не "съедают" изменение, о котором этот подписчик
        # ещё не уведомлён.
        previous_by_provider = {
            provider: self._runs.get_last_successful_provider_result_for_subscriber(
                subscription.plate, provider, telegram_user_id=subscription.telegram_user_id,
            )
            for provider in _PROVIDERS
        }

        if providers is None and gib_max_attempts is None:
            result = await self._check_service.check(
                subscription.plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled",
            )
        else:
            result = await self._check_service.check(
                subscription.plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled",
                providers=providers, gib_max_attempts=gib_max_attempts,
            )
        if reuse_gib is not None:
            # Результат GİB этого номера из этого же прохода (см. _check_plate).
            result = _with_provider_result(result, reuse_gib)
        if on_checked is not None:
            on_checked(result)

        run_id = self._runs.save(
            result, telegram_user_id=subscription.telegram_user_id,
            telegram_chat_id=subscription.telegram_chat_id, initiator=f"monitoring_{slot_label}",
        )

        next_check_at = next_monitoring_slot(now)
        self._subscriptions.mark_checked(subscription.id, checked_at=now, next_check_at=next_check_at)

        try:
            await self._notify_changes(
                plate=subscription.plate, telegram_chat_id=subscription.telegram_chat_id,
                previous_by_provider=previous_by_provider, result=result,
            )
        except Exception:
            # Отправка владельцу подписки не удалась (например, бывший менеджер
            # заблокировал бота) — привязанный клиент получает своё, а повтор
            # провайдеров с CAPTCHA всё равно ставится в очередь.
            logger.exception(
                "Turkey monitoring: не удалось отправить уведомление подписчику (plate=%s)", subscription.plate,
            )
        await self._notify_linked_clients(subscription.telegram_user_id, subscription.plate, result, run_id)
        if max_notify:
            # Тот же результат — MAX-подписчикам номера (без второй проверки и
            # без второй записи в истории).
            await self._max_on_result(
                subscription.plate, result, initiator=f"max_monitoring_{slot_label}", run_id=run_id,
            )
        self._maybe_enqueue_retry(subscription, result, slot_label=slot_label, now=now, max_notify=max_notify)

        return result

    async def _run_retry(self, retry: _PendingRetry) -> None:
        """См. задачу п.3/п.5 — проверяет ТОЛЬКО retry.providers (успешные
        providers первого прохода НЕ повторяются вообще, ни HTTP-запросом,
        ни отдельной строкой в UnifiedCheckResult, см.
        reader/turkey_bot/unified/check_service.py::check(providers=...)).
        Отдельная строка в turkey_check_runs/turkey_provider_results (
        initiator="monitoring_<slot>_retry") — НЕ обновление/слияние с
        первым проходом: это делает сравнение change-detection чистым
        (previous_by_provider здесь строится ТОЛЬКО для повторяемых
        providers, поэтому providers, уже сравненные и, если нужно,
        уведомлённые в первом проходе, здесь вообще не участвуют — см.
        задачу: "не создавать duplicate user notifications")."""
        if retry.max_only:
            if not self._max_still_serves(retry.plate):
                # MAX на паузе / выключен / подписчик снят после прохода —
                # проверять номер не для кого.
                logger.info("Turkey monitoring retry пропущен: номер больше не обслуживается MAX")
                return
            result = await self._check_service.check(
                retry.plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled_retry", providers=retry.providers,
            )
            await self._max_on_result(retry.plate, result, initiator=f"max_monitoring_{retry.slot_label}_retry")
            logger.info(
                "Turkey monitoring retry finished (номер MAX-подписчиков): providers=%s slot=%s",
                retry.providers, retry.slot_label,
            )
            return
        # Тот же baseline по подписчику, что и в _check_one.
        previous_by_provider = {
            provider: self._runs.get_last_successful_provider_result_for_subscriber(
                retry.plate, provider, telegram_user_id=retry.telegram_user_id,
            )
            for provider in retry.providers
        }

        result = await self._check_service.check(
            retry.plate, max_attempts=_SCHEDULED_MAX_ATTEMPTS, mode="scheduled_retry",
            providers=retry.providers,
        )

        run_id = self._runs.save(
            result, telegram_user_id=retry.telegram_user_id,
            telegram_chat_id=retry.telegram_chat_id, initiator=f"monitoring_{retry.slot_label}_retry",
        )

        try:
            await self._notify_changes(
                plate=retry.plate, telegram_chat_id=retry.telegram_chat_id,
                previous_by_provider=previous_by_provider, result=result,
            )
        except Exception:
            logger.exception("Turkey monitoring retry: не удалось отправить уведомление подписчику (plate=%s)", retry.plate)
        await self._notify_linked_clients(retry.telegram_user_id, retry.plate, result, run_id)
        if retry.max_notify:
            await self._max_on_result(
                retry.plate, result, initiator=f"max_monitoring_{retry.slot_label}_retry", run_id=run_id,
            )
        logger.info(
            "Turkey monitoring retry finished: plate=%s providers=%s slot=%s",
            retry.plate, retry.providers, retry.slot_label,
        )
        # НИКОГДА не вызывает _maybe_enqueue_retry снова здесь (см. задачу:
        # "После +5 минут третьего retry нет" / "Никаких бесконечных
        # retries") — если провайдер всё ещё ERROR, он остаётся ERROR до
        # следующего обычного слота (21:00), next_check_at на это
        # никак не влияет (уже выставлен в первом проходе).

    async def _notify_changes(
        self, *, plate: str, telegram_chat_id: int, previous_by_provider, result: UnifiedCheckResult,
    ) -> None:
        """Общий хвост для первого прохода И retry — ERROR-провайдеры
        НИКОГДА не сравниваются (см. reader/turkey_bot/monitoring/
        change_detector.py::detect_changes — не меняется этой задачей,
        безопасная семантика уже гарантирована там)."""
        changes = detect_changes(previous_by_provider, result)
        if not changes:
            logger.info("Turkey monitoring: без изменений (plate=%s)", plate)
            return
        for change in changes:
            text = format_change_notification(plate, change, current=result.provider_result(change.provider))
            await self._notifier.send(telegram_chat_id=telegram_chat_id, text=text)

    async def _notify_linked_clients(
        self, owner_telegram_user_id: int, plate: str, result: UnifiedCheckResult, run_id: int,
    ) -> None:
        """Сбой рассылки привязанным клиентам не должен ломать проверку
        подписки и батч."""
        if self._linked_clients is None:
            return
        try:
            await self._linked_clients.notify(
                owner_telegram_user_id=owner_telegram_user_id, plate=plate, result=result, run_id=run_id,
                notifier=self._notifier,
            )
        except Exception:
            logger.exception("Turkey monitoring: ошибка рассылки привязанному клиенту (plate=%s)", plate)

    def _maybe_enqueue_retry(
        self, subscription: TurkeyMonitoringSubscription, result: UnifiedCheckResult,
        *, slot_label: str, now: datetime, max_notify: bool = False,
    ) -> None:
        """См. задачу п.3 — retry через 5 минут ТОЛЬКО для providers,
        упавших именно на CAPTCHA (captcha_unavailable/captcha_rejected).
        transport_error/rate_limited/unexpected НЕ считаются "неполными
        из-за CAPTCHA" — retry для них не создаётся (тот же принцип, что
        и внутри check_service.py — retry существует ИСКЛЮЧИТЕЛЬНО для
        captcha-специфичных исходов, не общий "повторить при любой
        ошибке")."""
        failed_providers = tuple(
            p.provider for p in result.providers
            if p.status == ProviderStatus.ERROR and p.error_type in _CAPTCHA_RETRY_ERROR_TYPES
            # С очередью GİB не повторяется: номер завтра в начале очереди.
            and not (self._gib_queue is not None and p.provider == "gib")
        )
        if not failed_providers:
            return
        self._pending_retries.append(_PendingRetry(
            subscription_id=subscription.id,
            telegram_user_id=subscription.telegram_user_id,
            telegram_chat_id=subscription.telegram_chat_id,
            plate=subscription.plate,
            providers=failed_providers,
            slot_label=slot_label,
            retry_at=now + _RETRY_DELAY,
            max_notify=max_notify,
        ))
        logger.info(
            "Turkey monitoring: запланирован retry через 5 минут plate=%s providers=%s slot=%s",
            subscription.plate, failed_providers, slot_label,
        )


def _with_provider_result(result: UnifiedCheckResult, provider_result: ProviderCheckResult) -> UnifiedCheckResult:
    """result с подставленным результатом провайдера (тот же расчёт статуса
    и суммы, что и в check_service.py)."""
    providers = tuple(sorted(
        (*(p for p in result.providers if p.provider != provider_result.provider), provider_result),
        key=lambda p: _PROVIDERS.index(p.provider),
    ))
    return replace(
        result, providers=providers, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers),
    )
