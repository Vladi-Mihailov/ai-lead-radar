"""PayableAmountService — сумма к оплате штрафов Грузии через платёжную
страницу Georgian Card (см. reader/fines/payable_amount.py — правила
периодов и лимиты, reader/fines/georgian_card_client.py — сама сессия,
docs/georgia-payable-amount.md).

Два входа:

- «🔄 Уточнить сумму» клиента (refresh_for_subscription): только получает и
  сохраняет сумму, без карты и оплаты. Своя частота: квитанцию, которую
  уточняли (или пытались) позже manual_min_interval, заново не открывают —
  показывается сохранённая сумма; не больше manual_max_sessions_per_user_per_day
  сессий на пользователя в сутки.
- Дневной автоматический проход (run_auto_once) — квитанции в окне
  контрольного периода, строго по одной, с паузой, с остановкой на дневном
  лимите, на HTTP 403/429 (сессии приостанавливаются на blocked_suspension)
  и после max_consecutive_errors ошибок подряд. Включается отдельным флагом.
  Первыми в том же проходе — уже просроченные штрафы без суммы Georgian
  Card вне окна периода (первоначальное уточнение, решение владельца
  2026-12-06, см. overdue_initial_candidates): по умолчанию не больше
  половины дневного лимита в сутки, чтобы проверки периодов не вытеснялись;
  ошибки подряд в этой части не останавливают проход — остальные
  первоначальные откладываются на завтра, проверки периодов идут сегодня.
- Немедленное уточнение (run_immediate_once, решение владельца 2026-12-06):
  вне дневного прохода просроченные штрафы без суммы уточняются сразу, как
  появились в базе (добавили номер, нашли новый штраф), если свободная квота
  позволяет; остаток дневного лимита, нужный проверкам периодов, которые
  сегодня ещё не прошли, не трогается. Очередь выводится из БД — переживает
  перезапуск.

Квитанции: только 🔴/🟡 в базе полиции (listed/missing) — без 🟢, ⏳ и ⚪ —
номера без скрытия вывода. Автоматически — номера с действующей клиентской
подпиской и (решение владельца 2026-12-06) все номера с действующим
мониторингом, в том числе менеджерские без клиента (auto_car_numbers).
Устаревшие суммы таких номеров, сохранённые до их включения, догоняются
молча, не больше max_stale_refresh_per_day в сутки (stale_backlog_candidates).

Ни уведомлений, ни Telegram здесь нет: подтверждённое увеличение
записывается событием (georgia_fine_amount_events), рассылает его
AmountIncreaseDeliveryService под общей паузой/границей уведомлений.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from reader.fines.georgian_card_client import GeorgianCardClientLike
from reader.fines.payable_amount import (
    OUTCOME_BLOCKED,
    OUTCOME_ERROR,
    OUTCOME_OK,
    OUTCOME_REFUSED,
    REFUSAL_BUSY,
    REFUSAL_AUTO_DAILY_LIMIT,
    REFUSAL_DAILY_LIMIT,
    REFUSAL_OVERDUE_INITIAL_DAILY_LIMIT,
    REFUSAL_OVERDUE_INITIAL_DONE,
    REFUSAL_STALE_REFRESH_DAILY_LIMIT,
    TRIGGER_AUTO,
    TRIGGER_INITIAL,
    TRIGGER_MANUAL,
    TRIGGER_OVERDUE_INITIAL,
    TRIGGER_STALE_REFRESH,
    ControlPeriod,
    PayableAmount,
    PayableAmountRepository,
    amount_is_current,
    control_periods,
    display_payable,
    is_increase,
    open_period,
)
from reader.fines.payment_status import PAYMENT_PAID, FineStatusTracker
from reader.fines.suppression import is_fine_output_suppressed
from reader.public_bot.models import FineMonitoringSubscription

logger = logging.getLogger(__name__)

# RefreshResult.status
STATUS_FETCHED = "fetched"  # сессия прошла, сумма получена и сохранена
STATUS_STALE = "stale"  # сумма получена, но более свежая уже была сохранена
STATUS_FAILED = "failed"  # сессия прошла, суммы нет (отказ МВД, ошибка, тайм-аут)
STATUS_CACHED = "cached"  # сессия не открывалась: уточняли недавно
STATUS_BUSY = "busy"  # эту квитанцию уже уточняют
STATUS_LIMITED = "limited"  # исчерпан лимит (дневной, пользователя, периода)
STATUS_SUSPENDED = "suspended"  # сессии приостановлены после 403/429
STATUS_NOT_CONFIGURED = "not_configured"  # merch_id/page_id не заданы

# Исходы, которые считаются ошибкой для остановки автоматического прохода
# (отказ МВД — обычный ответ, не ошибка).
_NON_ERROR_OUTCOMES = frozenset({OUTCOME_OK, OUTCOME_REFUSED})

# Дневной проход сегодня остановился на ошибках Georgian Card (или 403/429) —
# немедленное уточнение до завтра не пытается: каждая попытка расходует одну
# из трёх попыток квитанции.
_IMMEDIATE_STOPPING_RUN_REASONS = frozenset({"errors", "blocked"})


@dataclass(frozen=True)
class PayableAmountLimits:
    max_sessions_per_day: int = 40
    # Необязательный отдельный предел автоматических проверок в сутки (внутри
    # общего); None — отдельного предела нет (решение владельца 2026-11-21:
    # «10» — это 10 дней окна у квитанции, а не 10 проверок в сутки).
    max_auto_sessions_per_day: int | None = None
    # Первоначальные уточнения просроченных штрафов в сутки (внутри общего
    # лимита и max_auto_sessions_per_day — они тоже автоматические); None —
    # половина меньшего из этих двух лимитов.
    max_overdue_initial_per_day: int | None = None
    # Догоняющие уточнения устаревших сумм номеров без клиента в сутки (внутри
    # общего лимита, после всех остальных проверок прохода).
    max_stale_refresh_per_day: int = 5
    max_consecutive_errors: int = 2
    manual_min_interval: timedelta = timedelta(hours=12)
    manual_max_sessions_per_user_per_day: int = 5
    blocked_suspension: timedelta = timedelta(hours=24)
    auto_delay_seconds: float = 30.0

    @property
    def overdue_initial_per_day(self) -> int:
        if self.max_overdue_initial_per_day is not None:
            return self.max_overdue_initial_per_day
        cap = self.max_sessions_per_day
        if self.max_auto_sessions_per_day is not None:
            cap = min(cap, self.max_auto_sessions_per_day)
        return max(1, cap // 2)


@dataclass(frozen=True)
class ReceiptRef:
    car_number: str
    protocol_no: str
    base_amount: float | None


@dataclass(frozen=True)
class RefreshResult:
    ref: ReceiptRef
    status: str
    outcome: str | None = None
    # Сохранённая сумма после вызова (в том числе прежняя, если новой нет).
    amount: PayableAmount | None = None
    # Подтверждённое увеличение относительно прежней суммы Georgian Card.
    increased_from: float | None = None
    event_id: int | None = None
    refusal: str | None = None


@dataclass(frozen=True)
class InitialActualization:
    """Итог разовой первичной актуализации (initial_actualization)."""

    eligible: int = 0
    sessions: int = 0
    fetched: int = 0
    failed: int = 0
    skipped: int = 0
    stop_reason: str | None = None
    outcomes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ManualRefreshOutcome:
    car_number: str
    results: list[RefreshResult] = field(default_factory=list)


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class PayableAmountService:
    def __init__(
        self,
        repository: PayableAmountRepository,
        client: GeorgianCardClientLike,
        status_tracker: FineStatusTracker,
        subscription_repository,
        *,
        tz: ZoneInfo,
        limits: PayableAmountLimits = PayableAmountLimits(),
        trusted_user_ids: frozenset[int] = frozenset(),
        auto_enabled: bool = False,
        overdue_initial_enabled: bool = True,
        immediate_enabled: bool = True,
        all_monitored_enabled: bool = True,
        auto_start_time: time = time(13, 0),
        auto_cutoff_time: time = time(14, 0),
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        external_subscribers=None,
    ):
        self._repository = repository
        # Подписки клиентов в другом мессенджере (MAX, см.
        # reader/max_bot/georgia/hooks.py): client_car_numbers(car_numbers) —
        # номера с действующей подпиской клиента, которому сейчас можно
        # написать (как клиентская связь); stopped_only_car_numbers() —
        # номера без Telegram-подписок, ни одна MAX-подписка которых сейчас
        # не может получить уведомление. None — только Telegram (прежнее
        # поведение бит в бит).
        self._external = external_subscribers
        self._client = client
        self._statuses = status_tracker
        self._subscriptions = subscription_repository
        self._tz = tz
        self._limits = limits
        self._trusted_user_ids = frozenset(trusted_user_ids)
        self._auto_enabled = auto_enabled
        self._overdue_initial_enabled = overdue_initial_enabled
        self._immediate_enabled = immediate_enabled
        self._all_monitored_enabled = all_monitored_enabled
        self._immediate_last_postponed: tuple[date, str | None] | None = None
        self._auto_start_time = auto_start_time
        self._auto_cutoff_time = auto_cutoff_time
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep
        # Одна сессия квитанции за раз и внутри процесса (между процессами —
        # строка in_progress, см. PayableAmountRepository.begin_check).
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @property
    def repository(self) -> PayableAmountRepository:
        return self._repository

    @property
    def tz(self) -> ZoneInfo:
        return self._tz

    @property
    def auto_enabled(self) -> bool:
        return self._auto_enabled

    @property
    def limits(self) -> PayableAmountLimits:
        return self._limits

    def _now(self) -> datetime:
        now = self._clock()
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def _today(self, now: datetime) -> date:
        return now.astimezone(self._tz).date()

    # ---- Квитанции ----

    def debt_receipts(self, car_number: str) -> list[ReceiptRef]:
        """🔴 и 🟡 в базе полиции (listed/missing): без 🟢, ⏳ ('unverified',
        с любой отметкой) и ⚪. Номер со скрытым выводом — пусто."""
        if is_fine_output_suppressed(car_number):
            return []
        return [
            ReceiptRef(car_number=status.car_number, protocol_no=status.protocol_no, base_amount=status.amount)
            for status in self._statuses.statuses_for_car(car_number, include_gone=False)
            if status.counts_as_listed and status.payment_status != PAYMENT_PAID
        ]

    def client_linked_car_numbers(self, car_numbers: list[str], *, today: date) -> set[str]:
        """Номера с действующей клиентской подпиской: active, срок не истёк,
        клиент известен и это не менеджер (его собственные подписки клиентской
        связью не считаются)."""
        if not car_numbers:
            return set()
        linked = set()
        for subscription in self._subscriptions.list_by_car_numbers(car_numbers):
            if (
                subscription.is_effectively_active(today=today)
                and subscription.telegram_user_id is not None
                and subscription.telegram_user_id not in self._trusted_user_ids
            ):
                linked.add(subscription.car_number)
        if self._external is not None:
            try:
                linked |= set(self._external.client_car_numbers(car_numbers))
            except Exception:
                logger.exception("Georgia payable amount: external client subscriptions not read")
        return linked

    def auto_car_numbers(self, car_numbers: list[str], *, today: date) -> set[str]:
        """Номера, которые берут автоматические проверки: с действующей
        клиентской подпиской и (решение владельца 2026-12-06) все с действующим
        мониторингом — задача активна и не все её подписки остановлены вручную,
        в том числе номера менеджеров без клиента (см.
        FineSubscriptionRepository.monitored_car_numbers)."""
        cars = self.client_linked_car_numbers(car_numbers, today=today)
        if self._all_monitored_enabled and car_numbers:
            monitored = self._subscriptions.monitored_car_numbers()
            if self._external is not None:
                # Номер без Telegram-подписок, MAX-подписки которого сейчас
                # недоступны (выключены, получатель недоступен, MAX не
                # работает), — как номер, все подписки которого выключены.
                try:
                    monitored = monitored - set(self._external.stopped_only_car_numbers())
                except Exception:
                    logger.exception("Georgia payable amount: external stopped subscriptions not read")
            cars |= {car for car in car_numbers if car in monitored}
        return cars

    def _listed_cars(self) -> list[str]:
        return [car for car in self._statuses.listed_car_numbers() if not is_fine_output_suppressed(car)]

    def _stale_before(self) -> datetime | None:
        """Суммы номеров без клиента, сохранённые раньше этого момента (когда
        автоматические проверки взяли все номера с мониторингом), догоняются
        молча. До отметки (первый тик фонового цикла) — «сейчас»."""
        if not self._all_monitored_enabled:
            return None
        since = self._repository.all_monitored_since()
        return since if since is not None else _naive_utc(self._now())

    def _ensure_all_monitored_marked(self) -> None:
        if self._all_monitored_enabled and self._repository.all_monitored_since() is None:
            since = self._repository.mark_all_monitored(at=self._now())
            logger.info("Georgia payable amount: automatic checks cover all monitored cars since %s UTC", since)

    def _silent_catch_up(self, ref: ReceiptRef, client_cars: set[str], stale_before: datetime | None) -> bool:
        """Увеличение относительно суммы номера без клиента, сохранённой до
        включения таких номеров в автоматические проверки, — догоняющее, не
        рассылается (историческая рассылка запрещена)."""
        if stale_before is None or ref.car_number in client_cars:
            return False
        amount = self._repository.get_amount(ref.car_number, ref.protocol_no)
        return amount is not None and amount.observed_at < stale_before

    # ---- Одна сессия ----

    def suspended(self, *, now: datetime | None = None) -> bool:
        now = now or self._now()
        state = self._repository.suspended_until()
        return state is not None and state[0] > _naive_utc(now)

    async def refresh(
        self, ref: ReceiptRef, *, trigger: str, period_index: int | None = None,
        requested_by: int | None = None, notify: bool = True, on_event: Callable[[int], None] | None = None,
        reserved: int = 0,
    ) -> RefreshResult:
        """Одна сессия Georgian Card для одной квитанции — если лимиты
        позволяют. notify=False — увеличение не создаёт события (пилот,
        догоняющее уточнение). reserved — сколько сессий дневного лимита
        оставить проверкам периодов (немедленное уточнение).
        on_event(event_id) вызывается сразу после записи события, без
        переключения задач — до того, как поллер доставки может его увидеть."""
        key = (ref.car_number, ref.protocol_no)
        lock = self._locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            return RefreshResult(ref, STATUS_BUSY, amount=self._repository.get_amount(*key), refusal=REFUSAL_BUSY)
        async with lock:
            return await self._refresh_locked(
                ref, trigger=trigger, period_index=period_index, requested_by=requested_by, notify=notify,
                on_event=on_event, reserved=reserved,
            )

    async def _refresh_locked(
        self, ref: ReceiptRef, *, trigger: str, period_index: int | None, requested_by: int | None, notify: bool,
        on_event: Callable[[int], None] | None, reserved: int = 0,
    ) -> RefreshResult:
        key = (ref.car_number, ref.protocol_no)
        if not self._client.configured:
            return RefreshResult(ref, STATUS_NOT_CONFIGURED, amount=self._repository.get_amount(*key))
        started_at = self._now()
        if self.suspended(now=started_at):
            return RefreshResult(ref, STATUS_SUSPENDED, amount=self._repository.get_amount(*key))
        begun = self._repository.begin_check(
            car_number=ref.car_number, protocol_no=ref.protocol_no, trigger=trigger, period_index=period_index,
            requested_by=requested_by, check_date=self._today(started_at), started_at=started_at,
            max_sessions_per_day=self._limits.max_sessions_per_day,
            max_manual_per_user=(
                self._limits.manual_max_sessions_per_user_per_day if trigger == TRIGGER_MANUAL else None
            ),
            max_auto_per_day=(
                self._limits.max_auto_sessions_per_day
                if trigger in (TRIGGER_AUTO, TRIGGER_OVERDUE_INITIAL, TRIGGER_STALE_REFRESH) else None
            ),
            max_overdue_initial_per_day=(
                self._limits.overdue_initial_per_day if trigger == TRIGGER_OVERDUE_INITIAL else None
            ),
            reserved=reserved,
            max_stale_refresh_per_day=(
                self._limits.max_stale_refresh_per_day if trigger == TRIGGER_STALE_REFRESH else None
            ),
            stale_before=self._stale_before() if trigger == TRIGGER_STALE_REFRESH else None,
        )
        if isinstance(begun, str):
            status = STATUS_BUSY if begun == REFUSAL_BUSY else STATUS_LIMITED
            return RefreshResult(ref, status, amount=self._repository.get_amount(*key), refusal=begun)
        check_id = begun

        try:
            quote = await self._client.fetch_amount(
                car_number=ref.car_number, protocol_no=ref.protocol_no, base_amount=ref.base_amount,
            )
        except Exception:
            logger.exception("Georgia payable amount: check id=%d failed unexpectedly", check_id)
            self._repository.finish_check(check_id, outcome=OUTCOME_ERROR, finished_at=self._now(), detail="exception")
            return RefreshResult(ref, STATUS_FAILED, outcome=OUTCOME_ERROR, amount=self._repository.get_amount(*key))
        finished_at = self._now()

        if quote.outcome != OUTCOME_OK or quote.amount is None:
            if quote.outcome == OUTCOME_BLOCKED:
                self._repository.suspend(until=finished_at + self._limits.blocked_suspension, reason=quote.detail or "")
                logger.warning(
                    "Georgia payable amount: Georgian Card refused requests (%s) — sessions suspended for %s",
                    quote.detail, self._limits.blocked_suspension,
                )
            self._repository.finish_check(check_id, outcome=quote.outcome, finished_at=finished_at, detail=quote.detail)
            logger.info("Georgia payable amount: check id=%d trigger=%s outcome=%s", check_id, trigger, quote.outcome)
            return RefreshResult(ref, STATUS_FAILED, outcome=quote.outcome, amount=self._repository.get_amount(*key))

        stored = self._repository.store_amount(
            car_number=ref.car_number, protocol_no=ref.protocol_no, amount=quote.amount,
            currency=quote.currency or "GEL", observed_at=started_at, source=trigger, check_id=check_id,
        )
        if not stored.stored:
            # Запоздавший ответ: пока шла эта сессия, сохранили более свежую сумму.
            self._repository.finish_check(
                check_id, outcome=OUTCOME_OK, finished_at=finished_at, amount=quote.amount,
                previous_amount=stored.previous_amount, detail="stale_response",
            )
            return RefreshResult(ref, STATUS_STALE, outcome=OUTCOME_OK, amount=self._repository.get_amount(*key))

        increased_from = None
        event_id = None
        if stored.first:
            # Первое значение — молча; увеличение относительно исходной суммы
            # только закрывает текущий контрольный период.
            increased = ref.base_amount is not None and is_increase(quote.amount, ref.base_amount)
        else:
            # Сравниваются показанные суммы (не меньше исходной): ответ ниже
            # исходной клиент видел как исходную, и её «рост» до исходной —
            # не увеличение.
            shown_before = display_payable(stored.previous_amount, ref.base_amount)
            shown_now = display_payable(quote.amount, ref.base_amount)
            increased = is_increase(shown_now, shown_before)
            if increased:
                increased_from = shown_before
                if notify:
                    event_id = self._repository.add_increase_event(
                        car_number=ref.car_number, protocol_no=ref.protocol_no, old_amount=shown_before,
                        new_amount=shown_now, observed_at=started_at, check_id=check_id,
                    )
                    if event_id is not None and on_event is not None:
                        try:
                            on_event(event_id)
                        except Exception:
                            logger.exception("Georgia payable amount: on_event failed for event=%s", event_id)
        self._repository.finish_check(
            check_id, outcome=OUTCOME_OK, finished_at=finished_at, amount=quote.amount,
            previous_amount=stored.previous_amount, increased=increased,
        )
        logger.info(
            "Georgia payable amount: check id=%d trigger=%s outcome=ok first=%s increased=%s event=%s",
            check_id, trigger, stored.first, increased, event_id,
        )
        return RefreshResult(
            ref, STATUS_FETCHED, outcome=OUTCOME_OK, amount=self._repository.get_amount(*key),
            increased_from=increased_from, event_id=event_id,
        )

    # ---- «🔄 Уточнить сумму» ----

    async def refresh_for_subscription(
        self, subscription: FineMonitoringSubscription, *, telegram_user_id: int,
        on_event: Callable[[int], None] | None = None,
    ) -> ManualRefreshOutcome:
        """Все 🔴/🟡 квитанции номера подписки (авторизацию проверяет
        вызывающий код). Квитанция, которую уточняли не раньше
        manual_min_interval назад, заново не открывается; после 403/429
        оставшиеся не открываются."""
        now = self._now()
        today = self._today(now)
        results: list[RefreshResult] = []
        stop_status: str | None = None
        for ref in self.debt_receipts(subscription.car_number):
            key = (ref.car_number, ref.protocol_no)
            if stop_status is not None:
                results.append(RefreshResult(ref, stop_status, amount=self._repository.get_amount(*key)))
                continue
            last_started = self._repository.last_check_started_at(*key)
            if last_started is not None and _naive_utc(now) - last_started < self._limits.manual_min_interval:
                results.append(RefreshResult(ref, STATUS_CACHED, amount=self._repository.get_amount(*key)))
                continue
            if (
                self._repository.manual_sessions_by_user_on(telegram_user_id, today)
                >= self._limits.manual_max_sessions_per_user_per_day
            ):
                results.append(RefreshResult(ref, STATUS_LIMITED, amount=self._repository.get_amount(*key)))
                continue
            result = await self.refresh(
                ref, trigger=TRIGGER_MANUAL, requested_by=telegram_user_id, on_event=on_event,
            )
            results.append(result)
            if result.status in (STATUS_SUSPENDED, STATUS_NOT_CONFIGURED) or result.outcome == OUTCOME_BLOCKED:
                stop_status = STATUS_NOT_CONFIGURED if result.status == STATUS_NOT_CONFIGURED else STATUS_SUSPENDED
            elif result.refusal == REFUSAL_DAILY_LIMIT:
                stop_status = STATUS_LIMITED
        return ManualRefreshOutcome(car_number=subscription.car_number, results=results)

    # ---- Разовая первичная актуализация ----

    def initial_actualization_receipts(self) -> list[ReceiptRef]:
        """Все 🔴/🟡 квитанции в базе полиции (без 🟢, ⏳, ⚪ и скрытых номеров),
        по которым ещё нет сохранённой суммы Georgian Card и не было попытки
        первичной актуализации (повторных сессий нет)."""
        refs = []
        for car_number in self._statuses.listed_car_numbers():
            for ref in self.debt_receipts(car_number):
                if self._repository.get_amount(ref.car_number, ref.protocol_no) is not None:
                    continue
                if self._repository.had_check(ref.car_number, ref.protocol_no, trigger=TRIGGER_INITIAL):
                    continue
                refs.append(ref)
        return refs

    async def initial_actualization(self, *, limit: int, delay_seconds: float) -> InitialActualization:
        """Одна сессия на квитанцию, строго по очереди, с паузой. Полученные
        суммы — первичные снимки: событий и уведомлений нет. Останавливается
        на 403/429/WAF (сессии приостанавливаются на сутки), после
        max_consecutive_errors ошибок подряд и на limit сессий. Отказ МВД —
        обычный ответ, не ошибка; оплатой не считается."""
        refs = self.initial_actualization_receipts()
        sessions = fetched = failed = skipped = 0
        consecutive_errors = 0
        outcomes: dict[str, int] = {}
        stop_reason = None
        for index, ref in enumerate(refs):
            if sessions >= limit:
                stop_reason = "limit"
                break
            if index and sessions:
                await self._sleep(delay_seconds)
            # Пока шла пауза, сумму могли получить (клиент нажал «Уточнить»)
            # или квитанцию — взять другой запуск: тогда сессии нет.
            if (
                self._repository.get_amount(ref.car_number, ref.protocol_no) is not None
                or self._repository.had_check(ref.car_number, ref.protocol_no, trigger=TRIGGER_INITIAL)
            ):
                skipped += 1
                continue
            result = await self.refresh(ref, trigger=TRIGGER_INITIAL, notify=False)
            if result.status in (STATUS_SUSPENDED, STATUS_NOT_CONFIGURED):
                stop_reason = result.status
                break
            if result.status in (STATUS_BUSY, STATUS_LIMITED):
                skipped += 1
                continue
            sessions += 1
            outcomes[result.outcome or "-"] = outcomes.get(result.outcome or "-", 0) + 1
            if result.status in (STATUS_FETCHED, STATUS_STALE):
                fetched += 1
            else:
                failed += 1
            if result.outcome == OUTCOME_BLOCKED:
                stop_reason = "blocked"
                break
            is_error = result.outcome not in _NON_ERROR_OUTCOMES
            consecutive_errors = consecutive_errors + 1 if is_error else 0
            if consecutive_errors >= self._limits.max_consecutive_errors:
                stop_reason = "errors"
                break
        logger.info(
            "Georgia payable amount: initial actualization — eligible %d, sessions %d, fetched %d, failed %d, stop %s",
            len(refs), sessions, fetched, failed, stop_reason,
        )
        return InitialActualization(
            eligible=len(refs), sessions=sessions, fetched=fetched, failed=failed, skipped=skipped,
            stop_reason=stop_reason, outcomes=outcomes,
        )

    # ---- Дневной автоматический проход ----

    def auto_candidates(self, today: date) -> list[tuple[ReceiptRef, ControlPeriod]]:
        """Квитанции, которым сегодня положена автоматическая проверка: окно
        контрольного периода открыто, период не закрыт (увеличение, отказ
        МВД, лимит проверок), сегодня по квитанции ещё ничего не открывали,
        номер берут автоматические проверки. Порядок — по очереди:
        сначала ни разу не проверявшиеся, затем дольше всех не проверявшиеся
        (при дневном лимите меньше числа квитанций одни и те же не
        выигрывают каждый день), при равенстве — более ранние периоды.
        Номера — auto_car_numbers (с 2026-12-06 и менеджерские без клиента);
        квитанции догоняющего уточнения (stale_backlog_candidates) — не здесь,
        пока оно не закончено: их не больше max_stale_refresh_per_day в сутки."""
        car_numbers = self._listed_cars()
        eligible = self.auto_car_numbers(car_numbers, today=today)
        cars = [car for car in car_numbers if car in eligible]
        term_ends = self._repository.term_ends_for_cars(cars)
        backlog = {(ref.car_number, ref.protocol_no) for ref in self.stale_backlog_candidates(today)}
        candidates: list[tuple[ReceiptRef, ControlPeriod]] = []
        for car_number in cars:
            for ref in self.debt_receipts(car_number):
                term_end = term_ends.get((ref.car_number, ref.protocol_no))
                if term_end is None:
                    continue
                period = open_period(term_end, today)
                if period is None:
                    continue
                if self._repository.checked_on(ref.car_number, ref.protocol_no, today):
                    continue
                if (ref.car_number, ref.protocol_no) in backlog:
                    continue
                if self._repository.period_closed_reason(ref.car_number, ref.protocol_no, period, tz=self._tz):
                    continue
                candidates.append((ref, period))
        last_checked = {
            (ref.car_number, ref.protocol_no): self._repository.last_check_started_at(ref.car_number, ref.protocol_no)
            for ref, _ in candidates
        }
        # Квитанции без суммы Georgian Card (первоначальное уточнение) — раньше
        # повторных проверок увеличения (приоритет владельца 2026-12-06).
        has_amount = {
            key: self._repository.get_amount(*key) is not None for key in last_checked
        }
        candidates.sort(key=lambda item: (
            has_amount[(item[0].car_number, item[0].protocol_no)],
            last_checked[(item[0].car_number, item[0].protocol_no)] or datetime.min,
            item[1].start, item[0].car_number, item[0].protocol_no,
        ))
        return candidates

    def overdue_initial_candidates(self, today: date, *, include_open_windows: bool = False) -> list[ReceiptRef]:
        """Первоначальное уточнение (решения владельца 2026-12-06): 🔴/🟡
        квитанции номеров auto_car_numbers (клиентские и менеджерские), у
        которых окончательный срок оплаты уже истёк, а суммы Georgian Card нет.
        В дневном проходе — только те, что сегодня не возьмёт обычная проверка
        периода (вне окна или период закрыт); немедленное уточнение
        (include_open_windows) берёт и квитанции в окне: проверка периода в тот
        же день по ним уже не откроется (auto_candidates — «сегодня ничего не
        открывали»). Не берутся: предварительный срок (term_end_of -> None),
        отказ МВД, исчерпанные попытки, сессия сегодня (см.
        PayableAmountRepository.overdue_initial_pending). Порядок — сначала
        клиентские номера, затем менеджерские; внутри — сначала ни разу не
        проверявшиеся, затем дольше всех не проверявшиеся."""
        if not self._overdue_initial_enabled:
            return []
        car_numbers = self._listed_cars()
        eligible = self.auto_car_numbers(car_numbers, today=today)
        client = self.client_linked_car_numbers(car_numbers, today=today)
        cars = [car for car in car_numbers if car in eligible]
        term_ends = self._repository.term_ends_for_cars(cars)
        refs: list[ReceiptRef] = []
        for car_number in cars:
            for ref in self.debt_receipts(car_number):
                key = (ref.car_number, ref.protocol_no)
                term_end = term_ends.get(key)
                if term_end is None or today <= term_end:
                    continue
                if not include_open_windows:
                    period = open_period(term_end, today)
                    if period is not None and not self._repository.period_closed_reason(*key, period, tz=self._tz):
                        continue  # её проверит обычная проверка периода в этом же проходе
                if not self._repository.overdue_initial_pending(*key, today):
                    continue
                refs.append(ref)
        last_checked = {
            (ref.car_number, ref.protocol_no): self._repository.last_check_started_at(ref.car_number, ref.protocol_no)
            for ref in refs
        }
        refs.sort(key=lambda ref: (
            ref.car_number not in client,
            last_checked[(ref.car_number, ref.protocol_no)] or datetime.min, ref.car_number, ref.protocol_no,
        ))
        return refs

    def stale_backlog_candidates(self, today: date) -> list[ReceiptRef]:
        """Догоняющее уточнение (решение владельца 2026-12-06): квитанции
        номеров без клиентской подписки, взятых в автоматические проверки, у
        которых сохранённая сумма получена раньше all_monitored_since и уже
        устарела (начался новый контрольный период, amount_is_current — нет),
        окончательный срок истёк, МВД такой проверке не отказывало, попытки не
        исчерпаны, сегодня сессий не было. Молча, не больше
        max_stale_refresh_per_day в сутки. Порядок — дольше всех не
        проверявшиеся."""
        stale_before = self._stale_before()
        if stale_before is None or self._limits.max_stale_refresh_per_day == 0:
            # 0 — догоняющее уточнение выключено: такие квитанции остаются в
            # обычных проверках периодов (их увеличения — молча, _silent_catch_up).
            return []
        car_numbers = self._listed_cars()
        eligible = self.auto_car_numbers(car_numbers, today=today)
        client = self.client_linked_car_numbers(car_numbers, today=today)
        cars = [car for car in car_numbers if car in eligible and car not in client]
        term_ends = self._repository.term_ends_for_cars(cars)
        refs: list[ReceiptRef] = []
        for car_number in cars:
            for ref in self.debt_receipts(car_number):
                key = (ref.car_number, ref.protocol_no)
                term_end = term_ends.get(key)
                if term_end is None or today <= term_end:
                    continue
                amount = self._repository.get_amount(*key)
                if amount is None or amount_is_current(amount, term_end, today=today, tz=self._tz):
                    continue
                if not self._repository.stale_refresh_pending(*key, today, stale_before=stale_before):
                    continue
                refs.append(ref)
        last_checked = {
            (ref.car_number, ref.protocol_no): self._repository.last_check_started_at(ref.car_number, ref.protocol_no)
            for ref in refs
        }
        refs.sort(key=lambda ref: (
            last_checked[(ref.car_number, ref.protocol_no)] or datetime.min, ref.car_number, ref.protocol_no,
        ))
        return refs

    def refinement_planned_cars(self, car_numbers: list[str], *, today: date) -> set[str]:
        """Номера, по просроченным штрафам которых сумму уточнит фоновый цикл
        сам (строка «🔄 Уточнение суммы запланировано.»). Только чтение."""
        if not self._auto_enabled or not self._client.configured:
            return set()
        visible = [car for car in car_numbers if not is_fine_output_suppressed(car)]
        return self.auto_car_numbers(visible, today=today)

    def refinement_planned(
        self, car_number: str, protocol_no: str, term_end: date | None, *, today: date, planned_cars: set[str],
    ) -> bool:
        """Сумму просроченной квитанции без актуального значения уточнит
        фоновый цикл: номер в planned_cars, окончательный срок истёк, и впереди
        есть окно контрольного периода или первоначальное уточнение (сегодня
        или завтра)."""
        if car_number not in planned_cars or term_end is None or today <= term_end:
            return False
        if any(period.window_end >= today for period in control_periods(term_end)):
            return True
        if self._repository.get_amount(car_number, protocol_no) is not None or not self._overdue_initial_enabled:
            return False
        return self._repository.overdue_initial_pending(car_number, protocol_no, today) or (
            self._repository.overdue_initial_pending(car_number, protocol_no, today + timedelta(days=1))
        )

    def _in_window(self, now: datetime) -> bool:
        local = now.astimezone(self._tz).time()
        return self._auto_start_time <= local < self._auto_cutoff_time

    def _before_cutoff(self, now: datetime) -> bool:
        return now.astimezone(self._tz).time() < self._auto_cutoff_time

    async def run_auto_once(self) -> str | None:
        """Один тик фонового цикла. None — сегодня делать нечего (выключено,
        вне окна, проход уже завершён); иначе — итог прохода."""
        if not self._auto_enabled:
            return None
        now = self._now()
        if not self._in_window(now):
            return None
        today = self._today(now)
        run = self._repository.get_run(today)
        if run is not None and run.status != "running":
            return None
        if run is None:
            self._repository.start_run(today, at=now)
        if self.suspended(now=now):
            return self._finish(today, "stopped", "suspended")
        if not self._client.configured:
            return self._finish(today, "stopped", "not_configured")

        self._ensure_all_monitored_marked()
        stale_before = self._stale_before()
        # Порядок (приоритеты владельца 2026-12-06): проверки периодов
        # клиентских номеров; первоначальные уточнения клиентских, затем
        # менеджерских; проверки периодов менеджерских; догоняющие уточнения
        # устаревших сумм менеджерских (не больше max_stale_refresh_per_day).
        # Доли первоначальных и догоняющих ограничены (begin_check), их ошибки
        # подряд закрывают только их часть прохода.
        client = self.client_linked_car_numbers(self._listed_cars(), today=today)
        periods = self.auto_candidates(today)
        initial = self.overdue_initial_candidates(today)
        initial_keys = {(ref.car_number, ref.protocol_no) for ref in initial}
        periods = [(ref, period) for ref, period in periods if (ref.car_number, ref.protocol_no) not in initial_keys]
        backlog = self.stale_backlog_candidates(today)
        plan = (
            [(ref, TRIGGER_AUTO, period.index) for ref, period in periods if ref.car_number in client]
            + [(ref, TRIGGER_OVERDUE_INITIAL, None) for ref in initial if ref.car_number in client]
            + [(ref, TRIGGER_OVERDUE_INITIAL, None) for ref in initial if ref.car_number not in client]
            + [(ref, TRIGGER_AUTO, period.index) for ref, period in periods if ref.car_number not in client]
            + [(ref, TRIGGER_STALE_REFRESH, None) for ref in backlog]
        )
        logger.info(
            "Georgia payable amount: auto run %s — %d control-period checks (%d without a client), "
            "%d overdue fines without an amount, %d stale amounts to catch up",
            today.isoformat(), len(periods), sum(1 for ref, _ in periods if ref.car_number not in client),
            len(initial), len(backlog),
        )
        closed_phases: set[str] = set()
        consecutive_errors = 0
        previous_trigger = None
        for ref, trigger, period_index in plan:
            if trigger in closed_phases:
                continue
            if trigger != previous_trigger:
                consecutive_errors = 0
                previous_trigger = trigger
            now = self._now()
            if not self._in_window(now) or self._today(now) != today:
                return self._finish(today, "postponed", "cutoff")
            notify = trigger != TRIGGER_STALE_REFRESH and not (
                trigger == TRIGGER_AUTO and self._silent_catch_up(ref, client, stale_before)
            )
            result = await self.refresh(ref, trigger=trigger, period_index=period_index, notify=notify)
            if result.status == STATUS_SUSPENDED or result.outcome == OUTCOME_BLOCKED:
                if result.outcome is not None:
                    self._repository.add_run_progress(today, sessions=1, errors=1)
                return self._finish(today, "stopped", "blocked")
            if result.status == STATUS_NOT_CONFIGURED:
                return self._finish(today, "stopped", "not_configured")
            if result.status == STATUS_LIMITED and result.refusal == REFUSAL_DAILY_LIMIT:
                return self._finish(today, "stopped", "daily_limit")
            if result.status == STATUS_LIMITED and result.refusal == REFUSAL_AUTO_DAILY_LIMIT:
                # Остальные квитанции — в следующие дни окна; очереди повторов нет.
                return self._finish(today, "stopped", "auto_daily_limit")
            if result.status == STATUS_LIMITED and result.refusal in (
                REFUSAL_OVERDUE_INITIAL_DAILY_LIMIT, REFUSAL_STALE_REFRESH_DAILY_LIMIT,
            ):
                closed_phases.add(trigger)  # остальные этой доли — завтра; следующие части прохода — сейчас
                continue
            if result.status in (STATUS_BUSY, STATUS_LIMITED):
                continue
            is_error = result.outcome not in _NON_ERROR_OUTCOMES
            self._repository.add_run_progress(today, sessions=1, errors=1 if is_error else 0)
            consecutive_errors = consecutive_errors + 1 if is_error else 0
            if consecutive_errors >= self._limits.max_consecutive_errors:
                if trigger == TRIGGER_AUTO:
                    return self._finish(today, "stopped", "errors")
                # Остальные этой части — завтра; следующие части — сейчас, со
                # своим счётчиком ошибок (403/429 по-прежнему останавливает всё).
                closed_phases.add(trigger)
                consecutive_errors = 0
            await self._sleep(self._limits.auto_delay_seconds)
        return self._finish(today, "completed", None)

    async def run_immediate_once(self) -> int:
        """Немедленное уточнение (решение владельца 2026-12-06): вне дневного
        прохода просроченные штрафы без суммы Georgian Card
        (overdue_initial_candidates, в том числе в окне периода) уточняются
        сразу, как появились в базе (добавили номер — клиент или менеджер,
        нашли новый штраф), строго по одной, с паузой, если свободная квота
        позволяет. Пока дневной проход сегодня ещё впереди (до конца его окна),
        остаток дневного лимита, нужный его проверкам периодов, не трогается
        (reserved). Номера без клиента берут не больше половины суточной доли
        первоначальных уточнений — вторая половина ждёт клиентские. Ошибки
        Georgian Card подряд (здесь или в сегодняшнем проходе) приостанавливают
        немедленное уточнение до завтра. Что не получилось сейчас, остаётся в
        очереди — она выводится из БД, переживает перезапуск — и берётся в
        следующий тик или в дневной проход. Возвращает число открытых сессий."""
        if not (self._auto_enabled and self._immediate_enabled and self._overdue_initial_enabled):
            return 0
        if not self._client.configured:
            return 0
        now = self._now()
        today = self._today(now)
        run = self._repository.get_run(today)
        # После конца окна сегодняшний проход уже не начнётся (процесс лежал
        # всё окно или упал посреди прохода) — резерв ему не нужен.
        pass_pending = (run is None or run.status == "running") and self._before_cutoff(now)
        if pass_pending and self._in_window(now):
            return 0  # сейчас дневной проход
        if run is not None and run.status == "stopped" and run.stop_reason in _IMMEDIATE_STOPPING_RUN_REASONS:
            return 0
        if self._repository.immediate_paused_on() == today:
            return 0
        if self.suspended(now=now):
            return 0
        self._ensure_all_monitored_marked()
        queue = self.overdue_initial_candidates(today, include_open_windows=True)
        client = self.client_linked_car_numbers(self._listed_cars(), today=today)
        share = self._limits.overdue_initial_per_day
        manager_cap = share - share // 2  # вторая половина доли — клиентским номерам
        sessions = 0
        consecutive_errors = 0
        for ref in queue:
            now = self._now()
            if self._today(now) != today or (pass_pending and self._in_window(now)):
                break
            if not self._repository.overdue_initial_pending(ref.car_number, ref.protocol_no, today):
                continue  # сегодня уже была сессия (например, ручное «🔄 Уточнить сумму»)
            if ref.car_number not in client and (
                self._repository.sessions_on(today, trigger=TRIGGER_OVERDUE_INITIAL) >= manager_cap
            ):
                self._log_immediate_postponed(today, "client_share", len(queue) - sessions)
                continue  # номера без клиента — в дневной проход, после клиентских
            reserved = len(self.auto_candidates(today)) if pass_pending else 0
            result = await self.refresh(ref, trigger=TRIGGER_OVERDUE_INITIAL, reserved=reserved)
            if result.outcome == OUTCOME_BLOCKED:
                sessions += 1  # сессия была; приостановку записал refresh
                break
            if result.status in (STATUS_SUSPENDED, STATUS_NOT_CONFIGURED):
                break
            if result.status == STATUS_BUSY or (
                result.status == STATUS_LIMITED and result.refusal == REFUSAL_OVERDUE_INITIAL_DONE
            ):
                continue
            if result.status == STATUS_LIMITED:
                # Квота сейчас не позволяет — квитанции остаются в очереди.
                self._log_immediate_postponed(today, result.refusal, len(queue) - sessions)
                break
            sessions += 1
            is_error = result.outcome not in _NON_ERROR_OUTCOMES
            consecutive_errors = consecutive_errors + 1 if is_error else 0
            if consecutive_errors >= self._limits.max_consecutive_errors:
                self._repository.pause_immediate(today)
                logger.warning(
                    "Georgia payable amount: immediate refinement paused until tomorrow after %d errors in a row",
                    consecutive_errors,
                )
                break
            await self._sleep(self._limits.auto_delay_seconds)
        return sessions

    def _log_immediate_postponed(self, today: date, reason: str | None, queued: int) -> None:
        if self._immediate_last_postponed != (today, reason):
            self._immediate_last_postponed = (today, reason)
            logger.info("Georgia payable amount: immediate refinement postponed (%s), %d in the queue", reason, queued)

    def _finish(self, today: date, status: str, reason: str | None) -> str:
        self._repository.finish_run(today, status=status, stop_reason=reason, at=self._now())
        run = self._repository.get_run(today)
        logger.info(
            "Georgia payable amount: auto run %s — %s%s, sessions %d, errors %d",
            today.isoformat(), status, f" ({reason})" if reason else "", run.sessions if run else 0,
            run.errors if run else 0,
        )
        return status


async def run_payable_amount_loop(service: PayableAmountService, *, poll_interval_seconds: float = 60.0) -> None:
    """Фоновый цикл процесса бота — ошибка одного тика не останавливает цикл."""
    while True:
        try:
            if await service.run_auto_once() is None:
                # Не время дневного прохода (или он сегодня закончен) —
                # немедленные уточнения новых просроченных штрафов.
                await service.run_immediate_once()
        except Exception:
            logger.exception("Georgia payable amount: auto tick failed")
        await asyncio.sleep(poll_interval_seconds)
