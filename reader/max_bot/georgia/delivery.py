"""Уведомления MAX-клиентам Грузии: новые штрафы, подтверждённые увеличения
суммы к оплате и одноразовое сообщение о первой полной проверке. Источник
событий — ОБЩИЙ (detected_fines, georgia_fine_amount_events, статусы оплаты),
доставка и её статусы — свои (max_ge_*): сбой MAX не влияет на Telegram и
наоборот. Отдельных проверок police.ge или Georgian Card здесь нет — только
чтение БД.

Точка отсчёта подписки (см. repository.py) определяется ТОЛЬКО живой полной
проверкой номера после создания подписки:
- проверка при добавлении / «🔎 Проверить штрафы» в MAX (service.py);
- любая другая полная проверка номера в процессе бота — Telegram add/«🔎»,
  ежедневная перепроверка, «🔄 Проверить авто» (georgia_fine_plate_checks.
  last_full_check_at, его пишет FineStatusTracker после сохранения штрафов);
- первичная проверка номера (REDNET или менеджер «✅ Штрафов нет»).
Чтение из кэша при недоступном police.ge точкой отсчёта не становится (кроме
добавления уже отслеживаемого номера с завершённой первичной проверкой —
cached_add, service.py), по времени она тоже не назначается. Если точка отсчёта определена не в ответ
клиенту, ему один раз приходит итог: «штрафов не найдено» (общий текст
Telegram) или число неоплаченных штрафов с кнопкой «🔎 Проверить штрафы».

Правила доставки — те же, что у Telegram-доставки, плюс точка отсчёта:
- пауза уведомлений Грузии — ничего не отправляется; граница рассылки —
  квитанции, увиденные раньше неё, исключаются;
- квитанция, которую система впервые увидела (любой строкой, любой задачей)
  не позже точки отсчёта подписки, — история, исключается навсегда;
- одна доставка на квитанцию (каноническая — самая ранняя строка), без ⏳, ⚪
  и 🟢 (FineStatusTracker.undeliverable_protocols);
- увеличение суммы — те же условия события (_event_exclusion), плюс событие
  позже точки отсчёта и последнего включения подписки;
- пауза MAX-бота (max_bot_admin.py ge pause): ничего не отправляется, а то,
  что пришлось бы на паузу, исключается (max_paused) — после resume
  накопленное не рассылается разом; сообщение о первой проверке ждёт;
- получатель недоступен (заблокировал бота, исключён из списка допуска при
  закрытом тестировании) — ему ничего не отправляется и не повторяется,
  штрафы и увеличения исключаются (max_recipient_unavailable);
- без всплеска истории после простоя MAX (MAX-часть перезапускалась, была
  выключена): штраф, впервые увиденный раньше max_event_age (3 дня, как срок
  давности увеличений), исключается (max_stale); из нескольких
  недоставленных увеличений одной квитанции уходит только последнее
  (остальные — superseded);
- повтор неудачной отправки — тот же backoff (6 попыток); заблокировавший
  бота пользователь помечается blocked_at.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from reader.fines.detected_fine_repository import DetectedFineRepository
from reader.fines.models import DetectedFine
from reader.fines.notification_control import EXCLUSION_KNOWN_BEFORE_BOUNDARY
from reader.fines.payment_status import PAYMENT_PAID
from reader.fines.suppression import is_fine_output_suppressed
from reader.max_bot.api import MaxApiError
from reader.max_bot.georgia import keyboards as ge_keyboards
from reader.max_bot.georgia import texts as max_texts
from reader.max_bot.georgia.repository import (
    NOTICE_DROPPED,
    NOTICE_SENT,
    MaxDelivery,
    MaxGeorgiaRepository,
    MaxGeSubscription,
)
from reader.max_bot.georgia.service import BASELINE_BOOTSTRAP, BASELINE_FULL_CHECK
from reader.public_bot.amount_delivery_service import DEFAULT_MAX_EVENT_AGE, _event_exclusion
from reader.public_bot.delivery_service import MAX_DELIVERY_ATTEMPTS, DeliveryTickResult, _is_due_for_attempt
from reader.public_bot.delivery_texts import format_owner_amount_increase_message, format_owner_fine_message

logger = logging.getLogger(__name__)

EXCLUSION_HISTORY = "max_history_before_baseline"
EXCLUSION_MAX_PAUSED = "max_paused"
EXCLUSION_BEFORE_BASELINE = "before_baseline"
EXCLUSION_SUBSCRIPTION_CHANGED = "subscription_changed_after_event"
EXCLUSION_RECIPIENT_UNAVAILABLE = "max_recipient_unavailable"
EXCLUSION_STALE = "max_stale"
EXCLUSION_SUPERSEDED = "superseded_by_newer_increase"
_EVENT_LOOKBACK = timedelta(days=30)


class MaxSenderLike(Protocol):
    async def send_notification(self, max_user_id: int, text: str, keyboard) -> None: ...

    def mark_blocked(self, max_user_id: int) -> None: ...


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)


class MaxGeorgiaDelivery:
    def __init__(
        self,
        repository: MaxGeorgiaRepository,
        detected_fine_repository: DetectedFineRepository,
        sender: MaxSenderLike,
        *,
        tz: ZoneInfo,
        payment_help_url: str | None,
        status_tracker,
        notification_control=None,
        payable_repository=None,
        plate_bootstrap=None,
        max_paused: Callable[[], bool] = lambda: False,
        recipient_available: Callable[[int], bool] = lambda _max_user_id: True,
        max_event_age: timedelta = DEFAULT_MAX_EVENT_AGE,
    ):
        self._repository = repository
        self._fines = detected_fine_repository
        self._sender = sender
        self._tz = tz
        self._payment_help_url = payment_help_url
        self._statuses = status_tracker
        self._control = notification_control
        self._amounts = payable_repository
        self._bootstrap = plate_bootstrap
        self._max_paused = max_paused
        self._recipient_available = recipient_available
        self._available: dict[int, bool] = {}
        self._max_event_age = max_event_age

    async def run_once(self, *, now: datetime | None = None) -> DeliveryTickResult:
        now = now or datetime.now(timezone.utc)
        self.finalize_baselines()
        control = self._control.state() if self._control is not None else None
        if control is not None and control.paused:
            return DeliveryTickResult(delivered=0, failed=0, flood_wait_hit=False)
        boundary_at = control.boundary_at if control is not None else None
        paused = self._max_paused()
        subscriptions = [
            subscription for subscription in self._repository.list_active()
            if not subscription.baseline_pending and not is_fine_output_suppressed(subscription.car_number)
        ]
        available: dict[int, bool] = {}
        for subscription in subscriptions:
            if subscription.max_user_id not in available:
                available[subscription.max_user_id] = self._recipient_available(subscription.max_user_id)
        self._available = available
        delivered, failed = await self._deliver_fines(subscriptions, boundary_at=boundary_at, paused=paused, now=now)
        if self._amounts is not None:
            more_delivered, more_failed = await self._deliver_increases(
                subscriptions, boundary_at=boundary_at, paused=paused, now=now,
            )
            delivered += more_delivered
            failed += more_failed
        if not paused:
            more_delivered, more_failed = await self._deliver_notices(now=now)
            delivered += more_delivered
            failed += more_failed
        return DeliveryTickResult(delivered=delivered, failed=failed, flood_wait_hit=False)

    # ---- точка отсчёта ----

    def finalize_baselines(self) -> int:
        """Подпискам без точки отсчёта — момент ЖИВОЙ полной проверки номера
        строго позже создания подписки (см. модуль). Только чтение общих
        таблиц, без запросов к police.ge."""
        pending = self._repository.list_baseline_pending()
        if not pending:
            return 0
        cars = sorted({subscription.car_number for subscription in pending})
        full_checks = self._statuses.last_full_check_by_car(cars) if self._statuses is not None else {}
        finalized = 0
        for subscription in pending:
            created_at = _naive_utc(subscription.created_at)
            candidates: list[tuple[datetime, str]] = []
            full_check_at = _naive_utc(full_checks.get(subscription.car_number))
            if full_check_at is not None and full_check_at > created_at:
                candidates.append((full_check_at, BASELINE_FULL_CHECK))
            if self._bootstrap is not None:
                state = self._bootstrap.get(subscription.car_number)
                completed_at = _naive_utc(state.bootstrap_completed_at) if state is not None else None
                if state is not None and state.is_completed and completed_at is not None and completed_at > created_at:
                    candidates.append((completed_at, BASELINE_BOOTSTRAP))
            if not candidates:
                continue
            at, source = min(candidates)
            if self._repository.set_baseline(subscription.id, at=at, source=source, notice=True):
                finalized += 1
                logger.info("MAX GE: точка отсчёта подписки id=%s определена (%s)", subscription.id, source)
        return finalized

    # ---- новые штрафы ----

    def _fines_for_car(self, car_number: str) -> tuple[list[DetectedFine], dict[str, datetime]]:
        """Каноническая строка на квитанцию без ⏳, ⚪ и 🟢 (как у Telegram) и
        когда система впервые увидела каждую квитанцию (любой строкой)."""
        rows = sorted(self._fines.list_by_car_number(car_number), key=lambda fine: fine.id)
        first_seen: dict[str, datetime] = {}
        for fine in rows:
            if fine.external_fine_id:
                seen = _naive_utc(fine.first_detected_at)
                current = first_seen.get(fine.external_fine_id)
                if seen is not None and (current is None or seen < current):
                    first_seen[fine.external_fine_id] = seen
        undeliverable = (
            self._statuses.undeliverable_protocols(car_number) if self._statuses is not None and rows else set()
        )
        result, seen_protocols = [], set()
        for fine in rows:
            protocol_no = fine.external_fine_id
            if protocol_no:
                if protocol_no in seen_protocols or protocol_no in undeliverable:
                    continue
                seen_protocols.add(protocol_no)
            result.append(fine)
        return result, first_seen

    async def _deliver_fines(
        self, subscriptions: list[MaxGeSubscription], *, boundary_at: datetime | None, paused: bool, now: datetime,
    ) -> tuple[int, int]:
        delivered = failed = 0
        stale_before = _naive_utc(now) - self._max_event_age
        by_car: dict[str, tuple[list[DetectedFine], dict[str, datetime]]] = {}
        for subscription in subscriptions:
            if subscription.car_number not in by_car:
                by_car[subscription.car_number] = self._fines_for_car(subscription.car_number)
            fines, first_seen = by_car[subscription.car_number]
            if not fines:
                continue
            baseline = _naive_utc(subscription.baseline_at)
            handled = self._repository.handled_protocols(subscription.id)
            for fine in fines:
                protocol_no = fine.external_fine_id
                if protocol_no and protocol_no in handled:
                    continue
                existing = self._repository.get_fine_delivery(fine.id, subscription.id)
                if existing is not None and (existing.delivered_at is not None or existing.excluded_at is not None):
                    continue
                seen = first_seen.get(protocol_no) if protocol_no else _naive_utc(fine.first_detected_at)
                reason = None
                if seen is None or seen <= baseline:
                    reason = EXCLUSION_HISTORY
                elif boundary_at is not None and self._control.known_before(
                    boundary_at, car_number=subscription.car_number, protocol_no=protocol_no,
                    row_first_detected_at=seen,
                ):
                    reason = EXCLUSION_KNOWN_BEFORE_BOUNDARY
                elif seen < stale_before:
                    reason = EXCLUSION_STALE
                elif paused:
                    reason = EXCLUSION_MAX_PAUSED
                elif not self._available.get(subscription.max_user_id, True):
                    reason = EXCLUSION_RECIPIENT_UNAVAILABLE
                if reason is not None:
                    self._repository.exclude_fine(fine.id, subscription.id, protocol_no, reason=reason)
                    if protocol_no:
                        handled.add(protocol_no)
                    continue
                if not _is_due_for_attempt(existing, now=now):
                    continue
                self._repository.record_fine_attempt(fine.id, subscription.id, protocol_no)
                text = format_owner_fine_message(car_number=subscription.car_number, fine=fine)
                if await self._send(subscription, text, ge_keyboards.payment_cta(self._payment_help_url)):
                    self._repository.mark_fine_delivered(fine.id, subscription.id)
                    if protocol_no:
                        handled.add(protocol_no)
                    delivered += 1
                else:
                    failed += 1
        return delivered, failed

    # ---- увеличения суммы к оплате ----

    async def _deliver_increases(
        self, subscriptions: list[MaxGeSubscription], *, boundary_at: datetime | None, paused: bool, now: datetime,
    ) -> tuple[int, int]:
        enabled_since = self._amounts.increase_notifications_since()
        if enabled_since is None or not subscriptions:
            return 0, 0
        naive_now = _naive_utc(now)
        events = self._amounts.events_since(naive_now - _EVENT_LOOKBACK)
        # Последнее событие каждой квитанции: более ранние недоставленные
        # после простоя не рассылаются цепочкой.
        latest: dict[tuple[str, str], int] = {}
        for event in events:
            key = (event.car_number, event.protocol_no)
            if key not in latest or event.id > latest[key]:
                latest[key] = event.id
        by_car: dict[str, list[MaxGeSubscription]] = {}
        for subscription in subscriptions:
            by_car.setdefault(subscription.car_number, []).append(subscription)
        delivered = failed = 0
        for event in events:
            targets = by_car.get(event.car_number)
            if not targets:
                continue
            status = self._statuses.statuses_by_protocol(event.car_number).get(event.protocol_no)
            exclusion = _event_exclusion(
                event, status, boundary_at=boundary_at, enabled_since=enabled_since,
                too_old_before=naive_now - self._max_event_age,
            )
            for subscription in targets:
                existing = self._repository.get_amount_delivery(event.id, subscription.id)
                if not _is_due_for_attempt(existing, now=now):
                    continue
                reason = exclusion
                if reason is None and latest[(event.car_number, event.protocol_no)] != event.id:
                    reason = EXCLUSION_SUPERSEDED
                if reason is None and event.created_at <= _naive_utc(subscription.baseline_at):
                    reason = EXCLUSION_BEFORE_BASELINE
                if reason is None and _naive_utc(subscription.activated_at) >= event.created_at:
                    reason = EXCLUSION_SUBSCRIPTION_CHANGED
                if reason is None and paused:
                    reason = EXCLUSION_MAX_PAUSED
                if reason is None and not self._available.get(subscription.max_user_id, True):
                    reason = EXCLUSION_RECIPIENT_UNAVAILABLE
                if reason is not None:
                    self._repository.exclude_amount(event.id, subscription.id, reason=reason)
                    continue
                self._repository.record_amount_attempt(event.id, subscription.id)
                text = format_owner_amount_increase_message(
                    car_number=event.car_number, protocol_no=event.protocol_no, base_amount=status.amount,
                    old_amount=event.old_amount, new_amount=event.new_amount, observed_at=event.observed_at,
                    tz=self._tz,
                )
                keyboard = ge_keyboards.amount_card(subscription.id, self._payment_help_url)
                if await self._send(subscription, text, keyboard):
                    self._repository.mark_amount_delivered(event.id, subscription.id)
                    delivered += 1
                else:
                    failed += 1
        return delivered, failed

    # ---- итог первой полной проверки ----

    def unpaid_count(self, car_number: str) -> int:
        """🔴/🟡 квитанции в базе полиции (как PayableAmountService.
        debt_receipts): без 🟢, ⏳ и ⚪; скрытый номер — 0."""
        if self._statuses is None or is_fine_output_suppressed(car_number):
            return 0
        return sum(
            1 for status in self._statuses.statuses_for_car(car_number, include_gone=False)
            if status.counts_as_listed and status.payment_status != PAYMENT_PAID
        )

    async def _deliver_notices(self, *, now: datetime) -> tuple[int, int]:
        delivered = failed = 0
        for subscription in self._repository.list_notice_pending():
            if not self._recipient_available(subscription.max_user_id):
                continue  # ждёт, пока пользователь снова доступен — без попыток
            attempt = MaxDelivery(
                attempt_count=subscription.notice_attempts, last_attempt_at=subscription.notice_last_attempt_at,
                delivered_at=None, excluded_at=None, exclusion_reason=None,
            )
            if subscription.notice_attempts >= MAX_DELIVERY_ATTEMPTS:
                self._repository.set_notice_state(subscription.id, NOTICE_DROPPED)
                continue
            if not _is_due_for_attempt(attempt, now=now):
                continue
            self._repository.record_notice_attempt(subscription.id)
            count = self.unpaid_count(subscription.car_number)
            text = max_texts.format_first_check_notice(subscription.car_number, unpaid_count=count)
            keyboard = ge_keyboards.first_check_notice(subscription.id, has_fines=count > 0)
            if await self._send(subscription, text, keyboard):
                self._repository.set_notice_state(subscription.id, NOTICE_SENT)
                delivered += 1
            else:
                failed += 1
        return delivered, failed

    async def _send(self, subscription: MaxGeSubscription, text: str, keyboard) -> bool:
        try:
            await self._sender.send_notification(subscription.max_user_id, text, keyboard)
        except MaxApiError as exc:
            if exc.recipient_unavailable:
                self._sender.mark_blocked(subscription.max_user_id)
            logger.warning("MAX GE: уведомление подписке id=%s не доставлено: %s", subscription.id, exc.code)
            return False
        except Exception:
            logger.exception("MAX GE: уведомление подписке id=%s не доставлено", subscription.id)
            return False
        return True
