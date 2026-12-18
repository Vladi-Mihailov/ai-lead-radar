"""Клиентские действия MAX-бота Грузии поверх ОБЩИХ объектов процесса
@GEShtrafbot: задачи мониторинга (одна активная задача на номер для обоих
мессенджеров), FineCheckService (тот же police.ge session и circuit breaker:
пока police.ge недоступен, проверка читает последнее известное состояние из
БД без запроса к police.ge), guard «одна проверка задачи за раз»
SubscriptionService (общий с «🔎 Проверить сейчас» Telegram) и
PayableAmountService (те же лимиты Georgian Card).

Идентификаторы MAX и Telegram не смешиваются: задача, созданная из MAX, —
telegram_chat_id = created_by_user_id = 0 (MAX_TASK_OWNER); ручное уточнение
суммы из MAX учитывается в дневном лимите под requester_id = -max_user_id
(никогда не совпадает с Telegram ID).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from reader.fines.models import UNLIMITED_END_DATE
from reader.fines.suppression import is_fine_output_suppressed
from reader.max_bot.georgia.repository import MaxGeorgiaRepository, MaxGeSubscription
from reader.public_bot.amount_delivery_service import EXCLUSION_SHOWN_IN_REPLY
from reader.public_bot.subscription_service import CHECK_ALREADY_IN_PROGRESS, CheckNowOutcome

logger = logging.getLogger(__name__)

MAX_TASK_OWNER = 0

BASELINE_ADD_CHECK = "add_check"
BASELINE_CHECK_NOW = "check_now"
BASELINE_FULL_CHECK = "full_check"
BASELINE_BOOTSTRAP = "bootstrap"
# Добавление, пока police.ge не отвечает, номера, который уже был под
# мониторингом с завершённой первичной проверкой: клиент видит то, что
# система знает о номере сейчас (последняя проверка + новые протоколы
# feed'а), — дальше новое приходит уведомлениями.
BASELINE_CACHED_ADD = "cached_add"

# Сколько MAX-добавление ждёт, пока закончится чужая проверка той же задачи
# (например, «🔎» в Telegram), прежде чем проверить сам — последовательно, не
# параллельно.
_GUARD_WAIT_SECONDS = 120.0
_GUARD_POLL_SECONDS = 0.5


# Задача всё время ожидания проверялась другим запросом — своя проверка не
# выполнена (клиенту нейтрально: «не удалось, попробуйте через минуту»; чужая
# проверка номера не раскрывается).
CHECK_SKIPPED = object()


def _naive_utc(value: datetime) -> datetime:
    return value if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)


def requester_id(max_user_id: int) -> int:
    """Ключ дневного лимита ручных уточнений суммы для MAX-пользователя."""
    return -abs(max_user_id)


@dataclass(frozen=True)
class MaxAddOutcome:
    subscription: MaxGeSubscription
    # None — проверка не выполнялась: задача всё это время проверялась
    # другим запросом (см. _GUARD_WAIT_SECONDS).
    check: CheckNowOutcome | None
    already_added: bool
    is_first_car: bool
    bootstrap_pending: bool


@dataclass(frozen=True)
class _MaxSubscriptionRef:
    """То, что PayableAmountService.refresh_for_subscription читает из
    подписки (только номер)."""

    id: int
    car_number: str


class MaxGeorgiaService:
    def __init__(
        self,
        repository: MaxGeorgiaRepository,
        *,
        task_repository,
        check_service,
        subscription_service,
        tz: ZoneInfo,
        payable_amount_service=None,
        plate_bootstrap=None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        guard_wait_seconds: float = _GUARD_WAIT_SECONDS,
    ):
        self._repository = repository
        self._tasks = task_repository
        self._checks = check_service
        self._guard = subscription_service
        self._tz = tz
        self._payable = payable_amount_service
        self._bootstrap = plate_bootstrap
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep
        self._guard_wait_seconds = guard_wait_seconds
        self._refresh_in_progress: set[int] = set()
        self._own_checks: set[tuple[int, str]] = set()

    @property
    def repository(self) -> MaxGeorgiaRepository:
        return self._repository

    @property
    def payable_enabled(self) -> bool:
        return self._payable is not None

    def _today(self) -> date:
        return self._clock().astimezone(self._tz).date()

    # ---- чтение ----

    def list_cars(self, max_user_id: int) -> list[MaxGeSubscription]:
        return self._repository.list_by_user(max_user_id)

    def get_owned(self, subscription_id: int, *, max_user_id: int) -> MaxGeSubscription | None:
        return self._repository.get_owned(subscription_id, max_user_id=max_user_id)

    def bootstrap_pending(self, car_number: str) -> bool:
        if self._bootstrap is None:
            return False
        state = self._bootstrap.get(car_number)
        return state is not None and not state.is_completed

    # ---- задача номера (одна активная на номер для Telegram и MAX) ----

    def _ensure_task(self, car_number: str):
        """Та же модель, что у SubscriptionService._create_or_extend_task:
        уже активная задача номера (чья угодно) — она же, период только
        продлевается; иначе новая client_bot-задача без Telegram-владельца."""
        existing = self._tasks.get_active_by_car_number(car_number)
        if existing:
            return self._tasks.extend_period_if_shorter(existing[0].id, UNLIMITED_END_DATE)
        return self._tasks.create(
            car_number=car_number, label=None, start_date=self._today(), end_date=UNLIMITED_END_DATE,
            telegram_chat_id=MAX_TASK_OWNER, created_by_user_id=MAX_TASK_OWNER, monitoring_scope="client_bot",
        )

    def _task_to_monitor(self, subscription: MaxGeSubscription):
        """Как SubscriptionService._task_id_to_monitor + _ensure_task_active_
        for_period: своя задача, если активна; иначе уже активная задача
        номера; иначе своя поднимается обратно (её остановил менеджер или
        она завершена) — две активные задачи на номер не появляются."""
        task = self._tasks.get(subscription.monitoring_task_id)
        if task is not None and task.status == "active":
            return self._tasks.extend_period_if_shorter(task.id, UNLIMITED_END_DATE)
        active = self._tasks.get_active_by_car_number(subscription.car_number)
        if active:
            return self._tasks.extend_period_if_shorter(active[0].id, UNLIMITED_END_DATE)
        if task is None:
            return self._ensure_task(subscription.car_number)
        self._tasks.return_to_active_monitoring(task.id, start_date=self._today(), end_date=UNLIMITED_END_DATE)
        return self._tasks.get(task.id)

    # ---- добавление ----

    async def add_car(self, *, max_user_id: int, car_number: str) -> MaxAddOutcome:
        """Подписка создаётся сразу (без точки отсчёта), затем — та же
        проверка, что у Telegram add_car (check_task_or_read_cached), под
        общим guard'ом задачи. Повторное добавление уже сохранённого номера
        включает его и проверяет так же — тоже под guard'ом."""
        is_first_car = not self._repository.has_any_for_user(max_user_id)
        # Номер уже под мониторингом (до этого добавления) — см. BASELINE_CACHED_ADD.
        task_was_active = bool(self._tasks.get_active_by_car_number(car_number))
        if self._bootstrap is not None:
            self._bootstrap.ensure_pending(car_number)
        existing = self._repository.get_for_user_and_car(max_user_id, car_number)
        if existing is not None:
            task = self._task_to_monitor(existing)
            if not existing.is_active:
                self._repository.activate(existing.id, task_id=task.id)
            subscription = self._repository.get(existing.id)
            already_added = True
        else:
            task = self._ensure_task(car_number)
            subscription, created = self._repository.create(
                max_user_id=max_user_id, car_number=car_number, monitoring_task_id=task.id,
            )
            already_added = not created
        check = await self._guarded_check(
            subscription, task, max_user_id=max_user_id, mark_bootstrap=True, task_was_active=task_was_active,
        )
        if check is CHECK_ALREADY_IN_PROGRESS or check is CHECK_SKIPPED:
            check = None
        return MaxAddOutcome(
            subscription=self._repository.get(subscription.id),
            check=check,
            already_added=already_added,
            is_first_car=is_first_car and not already_added,
            bootstrap_pending=self.bootstrap_pending(car_number),
        )

    # ---- «🔎 Проверить штрафы» ----

    async def check_now(
        self, subscription_id: int, *, max_user_id: int,
    ) -> CheckNowOutcome | object | None:
        """None — подписка не найдена/чужая; CHECK_SKIPPED — проверка не
        дождалась своей очереди; CHECK_ALREADY_IN_PROGRESS — этот же
        MAX-пользователь уже проверяет этот номер. Чужая проверка той же задачи (Telegram или
        другой MAX-пользователь) не раскрывается: MAX ждёт её конца и
        проверяет сам — последовательно, без параллельного запроса."""
        subscription = self._repository.get_owned(subscription_id, max_user_id=max_user_id)
        if subscription is None:
            return None
        task = self._tasks.get(subscription.monitoring_task_id)
        if task is None:
            return None
        return await self._guarded_check(subscription, task, max_user_id=max_user_id, mark_bootstrap=False)

    async def _guarded_check(
        self, subscription: MaxGeSubscription, task, *, max_user_id: int, mark_bootstrap: bool,
        task_was_active: bool = False,
    ) -> CheckNowOutcome | object | None:
        # «Уже проверяется» — только про собственную проверку пользователя
        # (ключ — MAX-пользователь и номер), чужие проверки номера ему не видны.
        own_key = (max_user_id, subscription.car_number)
        if own_key in self._own_checks:
            return CHECK_ALREADY_IN_PROGRESS
        self._own_checks.add(own_key)
        try:
            # Общий guard задачи (Telegram «🔎» и MAX): police.ge по одному
            # номеру — не параллельно.
            # Проверка, которую MAX застал (если задача занята): её начало —
            # нижняя граница «свежего» результата.
            finished_before, holder_started = self._guard.task_check_state(task.id)
            wait_started = self._clock()
            acquired, waited = await self._acquire(task.id)
            if not acquired:
                return CHECK_SKIPPED
            try:
                finished_after, _ = self._guard.task_check_state(task.id)
                if waited and finished_after != finished_before:
                    # Пока MAX ждал, закончилась проверка задачи под guard'ом
                    # (Telegram «🔎» или другой MAX-пользователь) — её результат
                    # и показывается, без второго запроса к police.ge (в том
                    # числе когда та проверка не удалась).
                    reused = self._reuse_finished_check(
                        subscription, task, since=holder_started or wait_started,
                        task_was_active=task_was_active, mark_bootstrap=mark_bootstrap,
                    )
                    if reused is not None:
                        return reused
                return await self._check(
                    subscription, task, mark_bootstrap=mark_bootstrap, task_was_active=task_was_active,
                )
            finally:
                self._guard.end_task_check(task.id)
        finally:
            self._own_checks.discard(own_key)

    async def _check(
        self, subscription: MaxGeSubscription, task, *, mark_bootstrap: bool, task_was_active: bool = False,
    ) -> CheckNowOutcome | object:
        result = await self._checks.check_task_or_read_cached(self._tasks.get(task.id) or task)
        live_ok = result.status == "ok" and not result.from_cache
        if live_ok and mark_bootstrap and self._bootstrap is not None:
            # Как Telegram add_car: только генуинно живой ответ.
            self._bootstrap.mark_completed(subscription.car_number, completed_at=self._clock())
        return self._outcome(
            subscription, task, result, live=live_ok, mark_bootstrap=mark_bootstrap, task_was_active=task_was_active,
        )

    def _reuse_finished_check(
        self, subscription: MaxGeSubscription, task, *, since: datetime, task_was_active: bool,
        mark_bootstrap: bool,
    ) -> CheckNowOutcome | object | None:
        """Результат проверки задачи под guard'ом, закончившейся, пока MAX
        ждал, — из БД (она уже полностью записана: guard освобождается после
        сохранения), без запроса к police.ge. since — начало проверки, которую
        MAX застал. None — с тех пор police.ge по задаче не спрашивали
        (например, guard держали без проверки): MAX проверяет сам."""
        fresh = self._tasks.get(task.id)
        floor = _naive_utc(since).replace(microsecond=0)
        if fresh is None or fresh.last_checked_at is None or _naive_utc(fresh.last_checked_at) < floor:
            return None
        succeeded = (
            fresh.last_successful_checked_at is not None and _naive_utc(fresh.last_successful_checked_at) >= floor
        )
        result = self._checks.read_last_known_state(fresh)
        if succeeded and result.status == "ok" and mark_bootstrap and self._bootstrap is not None:
            # Как в _check: живой ответ police.ge — первичная проверка номера
            # выполнена, чья бы проверка это ни была.
            self._bootstrap.mark_completed(subscription.car_number, completed_at=self._clock())
        return self._outcome(
            subscription, fresh, result, live=succeeded, mark_bootstrap=mark_bootstrap,
            task_was_active=task_was_active,
        )

    def _outcome(
        self, subscription: MaxGeSubscription, task, result, *, live: bool, mark_bootstrap: bool,
        task_was_active: bool,
    ) -> CheckNowOutcome | object:
        """Ответ клиенту и точка отсчёта подписки по результату проверки.
        live — результат живого ответа police.ge (своего или только что
        законченного чужого)."""
        fresh = self._tasks.get(task.id) or task
        if (
            result.from_cache and not live and fresh.last_successful_checked_at is None
            and not is_fine_output_suppressed(subscription.car_number)
        ):
            # Номер ещё ни разу не проверен, а police.ge сейчас не отвечает:
            # «штрафов нет» было бы неправдой — нейтральное «не удалось».
            return CHECK_SKIPPED
        if live and result.status == "ok":
            # Всё, что известно по этой проверке, клиент видит в ответе — это
            # история, а не новые штрафы.
            self._settle_baseline(subscription, source=BASELINE_ADD_CHECK if mark_bootstrap else BASELINE_CHECK_NOW)
        elif (
            result.status == "ok" and mark_bootstrap and task_was_active
            and not self.bootstrap_pending(subscription.car_number)
        ):
            self._settle_baseline(subscription, source=BASELINE_CACHED_ADD)
        return CheckNowOutcome(
            car_number=subscription.car_number,
            check_ok=result.shows_as_ok,
            fines=result.current_fines if result.shows_as_ok else [],
            is_owner=True,
            provider_unavailable=result.provider_unavailable,
            subscription_id=subscription.id,
        )

    def _settle_baseline(self, subscription: MaxGeSubscription, *, source: str) -> None:
        current = self._repository.get(subscription.id) or subscription
        if current.baseline_pending:
            self._repository.set_baseline(subscription.id, at=self._clock(), source=source, notice=False)
        else:
            # Точку отсчёта уже определила доставка по другой проверке, а
            # результат клиент видит в этом ответе — отдельное сообщение
            # «первичная проверка выполнена» не нужно.
            self._repository.drop_pending_notice(subscription.id)

    async def _acquire(self, task_id: int) -> tuple[bool, bool]:
        """(guard захвачен, пришлось ждать чужую проверку)."""
        if self._guard.try_begin_task_check(task_id):
            return True, False
        waited = 0.0
        while waited < self._guard_wait_seconds:
            await self._sleep(_GUARD_POLL_SECONDS)
            waited += _GUARD_POLL_SECONDS
            if self._guard.try_begin_task_check(task_id):
                return True, True
        logger.info("MAX GE: проверка задачи id=%s всё ещё идёт — MAX-проверка не выполнена", task_id)
        return False, True

    # ---- уведомления вкл/выкл, удаление ----

    def turn_off(self, subscription_id: int, *, max_user_id: int) -> MaxGeSubscription | None:
        subscription = self._repository.get_owned(subscription_id, max_user_id=max_user_id)
        if subscription is None:
            return None
        self._repository.stop_by_client(subscription.id)
        return self._repository.get(subscription.id)

    def turn_on(self, subscription_id: int, *, max_user_id: int) -> MaxGeSubscription | None:
        subscription = self._repository.get_owned(subscription_id, max_user_id=max_user_id)
        if subscription is None:
            return None
        if not subscription.is_active:
            task = self._task_to_monitor(subscription)
            self._repository.activate(subscription.id, task_id=task.id)
        return self._repository.get(subscription.id)

    def delete(self, subscription_id: int, *, max_user_id: int) -> bool:
        """Только подписка MAX: задача номера остаётся (её могут проверять
        для других клиентов), как у Telegram «🗑 Удалить»."""
        subscription = self._repository.get_owned(subscription_id, max_user_id=max_user_id)
        if subscription is None:
            return False
        return self._repository.archive(subscription.id)

    # ---- «🔄 Уточнить сумму» ----

    async def refresh_amount(self, subscription_id: int, *, max_user_id: int):
        """(подписка, ManualRefreshOutcome) | None (недоступно/чужая) |
        CHECK_ALREADY_IN_PROGRESS. Те же сессии и лимиты Georgian Card, что у
        Telegram (PayableAmountService.refresh_for_subscription)."""
        if self._payable is None:
            return None
        subscription = self._repository.get_owned(subscription_id, max_user_id=max_user_id)
        if subscription is None:
            return None
        if subscription.id in self._refresh_in_progress:
            return CHECK_ALREADY_IN_PROGRESS

        def on_event(event_id: int) -> None:
            # Увеличение покажет ответ на это нажатие — поллер MAX не
            # присылает его этой подписке ещё раз (как exclude_for_chat у
            # Telegram). Другим подписчикам оно приходит как обычно.
            self._repository.exclude_amount(event_id, subscription.id, reason=EXCLUSION_SHOWN_IN_REPLY)

        self._refresh_in_progress.add(subscription.id)
        try:
            outcome = await self._payable.refresh_for_subscription(
                _MaxSubscriptionRef(id=subscription.id, car_number=subscription.car_number),
                telegram_user_id=requester_id(max_user_id), on_event=on_event,
            )
        finally:
            self._refresh_in_progress.discard(subscription.id)
        return subscription, outcome
