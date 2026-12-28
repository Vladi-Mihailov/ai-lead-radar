"""Операции MAX-бота Турции поверх ОБЩИХ компонентов Telegram-бота в том же
процессе (turkeybot): UnifiedTurkeyCheckService (тот же объект: ограничитель
и суточный лимит GİB, выключатель Avrasya, маршрут KGM через relay, общая
блокировка проверок) и TurkeyCheckRunRepository (общая история проверок).
Отдельно — только MAX-машины, подписки, снимки и доступ к проверкам
(reader/max_bot/turkey/repository.py).

«🔎 Проверить сейчас» — как у Telegram-бота: GİB НЕ запрашивается (только
плановая очередь), Avrasya — по выключателю (сейчас «⏸ приостановлена»), KGM —
живая проверка. GİB показывается по последнему сохранённому результату,
который пользователь вправе видеть, с датой; Avrasya/KGM, которые не
ответили, — последние известные данные с датой (не входят в итог).

Проверки из MAX сохраняются в turkey_check_runs под владельцем 0
(MAX_RUN_OWNER): Telegram-код фильтрует проверки по telegram_user_id и такие
строки никому не показывает; MAX-пользователь видит только проверки,
выданные ему (max_tr_run_access): свои ручные и проверки мониторинга своих
подписок. Совпадение номера доступа к чужим проверкам не даёт.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from reader.max_bot.turkey.repository import MaxTrCar, MaxTrMonitoring, MaxTurkeyRepository
from reader.turkey_bot import texts as tr_texts
from reader.turkey_bot.monitoring.scheduler_job import next_monitoring_slot
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService
from reader.turkey_bot.unified.models import (
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    is_switched_off,
    unchecked_sections,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt, TurkeyCheckRunRepository

logger = logging.getLogger(__name__)

MAX_RUN_OWNER = 0
INITIATOR_MANUAL = "max_manual"
PROVIDERS = ("gib", "avrasya", "kgm")
# Ручная проверка — без GİB (как у Telegram-бота с суточной очередью GİB).
MANUAL_PROVIDERS = ("avrasya", "kgm")
# Только KGM: выключенная прямая проверка Avrasya клиенту не показывается
# (тоннель — раздел KGM), её давний результат — тоже.
LAST_KNOWN_PROVIDERS = ("kgm",)
# Тот же лимит попыток на провайдера, что у ручной проверки Telegram-бота
# (reader/turkey_bot/conversation.py::_MANUAL_MAX_ATTEMPTS).
_MANUAL_MAX_ATTEMPTS = 35
_HISTORY_LIMIT = 10
# Не больше автомобилей на одного MAX-пользователя: машины MAX делят с
# Telegram суточный лимит GİB (100 попыток) и очередь.
MAX_CARS_PER_USER = 10


class _InProgress:
    def __repr__(self) -> str:
        return "CHECK_IN_PROGRESS"


CHECK_IN_PROGRESS = _InProgress()


class CarLimitReached(Exception):
    pass


class MonitoredPlatesLimitReached(Exception):
    """Закрытый тест: под мониторингом MAX уже предельное число разных
    номеров (MAX_TR_MONITORED_PLATES_LIMIT). Каждый новый номер — новые
    попытки GİB из общего суточного лимита."""


@dataclass(frozen=True)
class ManualCheckView:
    """Всё для экрана результата «🔎 Проверить сейчас»."""

    result: UnifiedCheckResult
    saved_gib: ProviderResultAt | None
    last_known: dict[str, ProviderResultAt]
    gib_state: str
    next_pass: datetime
    has_debt: bool
    offer_monitoring: bool


def _parse_finished(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


class MaxTurkeyService:
    def __init__(
        self,
        repository: MaxTurkeyRepository,
        run_repository: TurkeyCheckRunRepository,
        check_service: UnifiedTurkeyCheckService,
        *,
        clock=lambda: datetime.now(timezone.utc),
        monitored_plates_limit: int | None = None,
    ):
        self.repository = repository
        # None — без ограничения; число — сколько разных номеров может быть
        # под MAX-мониторингом (номер, который уже мониторится в MAX, места
        # не занимает повторно).
        self._monitored_plates_limit = monitored_plates_limit
        self._runs = run_repository
        self._check_service = check_service
        self._clock = clock
        # (max_user_id, номер): у другого пользователя своя проверка — без
        # подсказки, что номер сейчас проверяет кто-то ещё.
        self._checks_in_progress: set[tuple[int, str]] = set()

    # ---- «Мои авто» ----

    def add_car(self, *, max_user_id: int, plate: str) -> tuple[MaxTrCar, bool]:
        existing = self.repository.get_car_by_plate(max_user_id, plate)
        if existing is not None:
            return existing, False
        if self.repository.count_cars_for_user(max_user_id) >= MAX_CARS_PER_USER:
            raise CarLimitReached
        return self.repository.add_car(max_user_id=max_user_id, plate=plate)

    def list_cars(self, max_user_id: int) -> list[MaxTrCar]:
        return self.repository.list_cars(max_user_id)

    def get_owned_car(self, car_id: int, *, max_user_id: int) -> MaxTrCar | None:
        return self.repository.get_owned_car(car_id, max_user_id=max_user_id)

    def monitoring_active(self, max_user_id: int, plate: str) -> bool:
        monitoring = self.repository.get_monitoring(max_user_id, plate)
        return monitoring is not None and monitoring.active

    def delete_car(self, car: MaxTrCar) -> bool:
        return self.repository.delete_car(car.id, max_user_id=car.max_user_id)

    # ---- мониторинг ----

    def enable_monitoring(self, car: MaxTrCar) -> MaxTrMonitoring:
        """Базовая точка — то, что пользователь уже видел: последние успешные
        результаты провайдеров среди ЕГО проверок. Провайдер без такой точки
        получит её при первой проверке мониторинга — сообщением «на момент
        подключения», а не «новая задолженность» (см. monitoring.py).
        Повторное включение начинает сравнение заново с того, что он видел.

        MonitoredPlatesLimitReached — номер новый для MAX-мониторинга, а
        лимит закрытого теста исчерпан; подписка не создаётся."""
        if self._monitored_plates_limit is not None:
            plates = self.repository.monitored_plates()
            if car.plate not in plates and len(plates) >= self._monitored_plates_limit:
                raise MonitoredPlatesLimitReached
        monitoring = self.repository.enable(max_user_id=car.max_user_id, plate=car.plate)
        self.repository.clear_seen(monitoring.id)
        for provider in PROVIDERS:
            saved = self.saved_result(car.max_user_id, car.plate, provider)
            if saved is not None:
                self.repository.set_seen(monitoring.id, saved.result)
        return monitoring

    def disable_monitoring(self, car: MaxTrCar) -> None:
        self.repository.disable(max_user_id=car.max_user_id, plate=car.plate)

    # ---- сохранённые проверки пользователя ----

    def saved_result(self, max_user_id: int, plate: str, provider: str) -> ProviderResultAt | None:
        found = self.repository.latest_granted_success(max_user_id, plate, provider)
        if found is None:
            return None
        result_id, finished_at = found
        result = self._runs.get_provider_result(result_id)
        if result is None:
            return None
        return ProviderResultAt(result=result, finished_at=_parse_finished(finished_at))

    def history(self, max_user_id: int, plate: str) -> list[UnifiedCheckResult]:
        """Только проверки, выданные этому пользователю (не все проверки номера)."""
        runs = [self._runs.get_run(run_id) for run_id in
                self.repository.granted_run_ids(max_user_id, plate, limit=_HISTORY_LIMIT)]
        return [run for run in runs if run is not None]

    # ---- «🔎 Проверить сейчас» ----

    async def check_now(self, car: MaxTrCar):
        """ManualCheckView | CHECK_IN_PROGRESS (этот пользователь уже проверяет этот номер)."""
        key = (car.max_user_id, car.plate)
        if key in self._checks_in_progress:
            return CHECK_IN_PROGRESS
        self._checks_in_progress.add(key)
        try:
            result = await self._check_service.check(
                car.plate, max_attempts=_MANUAL_MAX_ATTEMPTS, mode="manual", providers=MANUAL_PROVIDERS,
            )
        finally:
            self._checks_in_progress.discard(key)
        run_id = self._runs.save(
            result, telegram_user_id=MAX_RUN_OWNER, telegram_chat_id=MAX_RUN_OWNER, initiator=INITIATOR_MANUAL,
        )
        self.repository.grant_run(car.max_user_id, run_id, car.plate)
        self.repository.update_last_result(
            max_user_id=car.max_user_id, plate=car.plate,
            overall_status=result.overall_status.value, total_amount=result.total_amount,
        )
        saved_gib = self.saved_result(car.max_user_id, car.plate, "gib")
        last_known = self._last_known_for_failed(car, result)
        monitoring_on = self.monitoring_active(car.max_user_id, car.plate)
        self._mark_seen_by_owner(car, result, saved_gib, last_known)
        # Как у Telegram-бота: по тому, что на экране (выключенный Avrasya не в счёт).
        has_debt = tr_texts.unified_result_has_debt(
            result, gib_not_requested=True, saved_gib=saved_gib, last_known=last_known,
        )
        return ManualCheckView(
            result=result, saved_gib=saved_gib, last_known=last_known,
            gib_state="on" if monitoring_on else "off", next_pass=next_monitoring_slot(self._clock()),
            has_debt=has_debt, offer_monitoring=not monitoring_on,
        )

    def _last_known_for_failed(self, car: MaxTrCar, result: UnifiedCheckResult) -> dict[str, ProviderResultAt]:
        """Avrasya/KGM, которые в ЭТОЙ проверке не ответили (ERROR; частичный
        ответ KGM не в счёт — он показывает проверенные разделы): последний
        успешный результат среди проверок пользователя, с датой. В итог не
        входит никогда (см. texts.format_unified_check_result)."""
        last_known: dict[str, ProviderResultAt] = {}
        for provider in LAST_KNOWN_PROVIDERS:
            current = result.provider_result(provider)
            if (
                current is None or current.status != ProviderStatus.ERROR or unchecked_sections(current)
                or is_switched_off(current)
            ):
                continue
            saved = self.saved_result(car.max_user_id, car.plate, provider)
            if saved is not None:
                last_known[provider] = saved
        return last_known

    def _mark_seen_by_owner(
        self, car: MaxTrCar, result: UnifiedCheckResult, saved_gib: ProviderResultAt | None,
        last_known: dict[str, ProviderResultAt],
    ) -> None:
        """Показанное на экране входит в базу сравнения мониторинга: плановый
        проход не повторит его уведомлением (как у Telegram-бота)."""
        monitoring = self.repository.get_monitoring(car.max_user_id, car.plate)
        if monitoring is None or not monitoring.active:
            return
        shown: list[ProviderCheckResult] = [p for p in result.providers if p.status != ProviderStatus.ERROR]
        if saved_gib is not None:
            shown.append(saved_gib.result)
        shown.extend(known.result for known in last_known.values())
        for provider_result in shown:
            try:
                self.repository.set_seen(monitoring.id, provider_result)
            except Exception:
                logger.exception("MAX TR: не удалось отметить показанный результат %s", provider_result.provider)
