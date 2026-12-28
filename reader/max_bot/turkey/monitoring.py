"""Мониторинг MAX-подписчиков Турции — ЧАСТЬ планового прохода Telegram-бота
(reader/turkey_bot/monitoring/monitoring_service.py, 21:00 Europe/Istanbul),
без своего расписания и без своих запросов к GİB/Avrasya/KGM.

MaxTurkeyMonitoringHook передаётся в TurkeyMonitoringService (max_hook):
  - active_plates() — номера с обслуживаемыми MAX-подписками (не на паузе,
    пользователь не заблокировал бота, в закрытом тесте — в списке допуска).
    Номер, на который подписаны и в Telegram, проходом проверяется как раньше
    — один раз; номер только MAX-подписчиков проходом проверяется один раз по
    тем же правилам (очередь и суточный лимит GİB, выключатель Avrasya, KGM);
  - on_plate_result() — результат этой проверки номера. Номер с
    Telegram-подпиской: MAX-подписчикам выдаётся уже сохранённая проверка
    (run_id) — второй записи в истории нет; номер только MAX-подписчиков:
    проверка сохраняется под владельцем 0 (initiator max_monitoring_<slot>).
    Выдача — max_tr_run_access, затем очередь уведомлений. Быстро и без сети:
    проход Telegram не ждёт MAX API.

MAX-часть не работает (не запустилась — в том числе потому, что MAX API
недоступен при старте, — или перезапускается после сбоя) — run_notifier() не
отмечается дольше _NOTIFIER_ALIVE_SECONDS: тогда active_plates() пуст и
on_plate_result() ничего не делает — номера только MAX-подписчиков не
проверяются (нет запросов к источникам «впустую»), результаты не копятся.
Проход решает это для каждого такого номера непосредственно перед его
проверкой. Если MAX API перестал отвечать уже ПОСЛЕ старта, MAX-часть
продолжает работать: отправки не проходят, снимки не обновляются — серии
сообщений после восстановления нет. Очередь уведомлений хранит по номеру только последний
результат (повтор провайдеров дополняет его), устаревший результат
(_STALE_RESULT_SECONDS) не рассылается: после простоя нет серии
исторических сообщений — изменения найдёт следующая проверка номера (снимки
не обновлялись).

run_notifier() — фоновая задача MAX-бота (работает, пока работает MAX-часть):
по подписчику сравнивает результат с тем, что он уже видел (max_tr_seen),
теми же правилами и текстами, что у Telegram-мониторинга (ERROR и неполный
ответ KGM не сравниваются; GİB/Avrasya/KGM — отдельными сообщениями).
Снимок провайдера обновляется только после успешной отправки — недоставленное
изменение будет найдено при следующей проверке номера.

Первый успешный результат провайдера у подписчика (снимка ещё нет): без долга
— молча становится базовой точкой; с долгом — ОДНО сообщение «задолженность на
момент подключения мониторинга» (не «новая задолженность»), затем базовая
точка. Исторических уведомлений по отдельным начислениям нет.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from reader.max_bot.api import MaxApiError
from reader.max_bot.storage import MaxBotStorage
from reader.max_bot.turkey.repository import MaxTrMonitoring, MaxTurkeyRepository
from reader.max_bot.turkey.service import MAX_RUN_OWNER
from reader.max_bot.turkey.texts import format_initial_state_notification
from reader.turkey_bot.monitoring.change_detector import detect_changes
from reader.turkey_bot.monitoring.notification_texts import format_change_notification
from reader.turkey_bot.unified.models import (
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository

logger = logging.getLogger(__name__)

_QUEUE_SIZE = 2000
# Фоновая рассылка отмечается не реже раза в _NOTIFIER_TICK_SECONDS; нет
# отметки дольше _NOTIFIER_ALIVE_SECONDS — MAX-часть считается неработающей.
_NOTIFIER_TICK_SECONDS = 60.0
_NOTIFIER_ALIVE_SECONDS = 300.0
_STALE_RESULT_SECONDS = 6 * 3600.0


@dataclass(frozen=True)
class _PlateResult:
    plate: str
    result: UnifiedCheckResult
    queued_at: float


def _utc_naive(value: datetime) -> datetime:
    """Снимок хранит время как naive UTC (storage.fmt_ts), результаты — aware."""
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


def _merge(older: UnifiedCheckResult, newer: UnifiedCheckResult) -> UnifiedCheckResult:
    """Повтор проверяет только часть провайдеров: остальные — из прохода.
    Ошибка провайдера не заменяет его успешный результат."""
    by_provider = {provider.provider: provider for provider in older.providers}
    for provider in newer.providers:
        earlier = by_provider.get(provider.provider)
        if provider.status == ProviderStatus.ERROR and earlier is not None and earlier.status != ProviderStatus.ERROR:
            continue
        by_provider[provider.provider] = provider
    providers = tuple(by_provider.values())
    return UnifiedCheckResult(
        plate=newer.plate, started_at=older.started_at, finished_at=newer.finished_at,
        overall_status=derive_overall_status(providers), total_amount=total_amount_for(providers),
        providers=providers,
    )


@dataclass(frozen=True)
class NotifyOutcome:
    sent: int
    failed: int


class MaxTurkeyMonitoringHook:
    def __init__(
        self,
        repository: MaxTurkeyRepository,
        run_repository: TurkeyCheckRunRepository,
        storage: MaxBotStorage,
        *,
        public_access: bool = False,
        queue_size: int = _QUEUE_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._repository = repository
        self._runs = run_repository
        self._storage = storage
        self._public_access = public_access
        self._queue_size = queue_size
        self._clock = clock
        # Номер -> последний результат (порядок — порядок поступления).
        self._pending: dict[str, _PlateResult] = {}
        self._wakeup = asyncio.Event()
        self._alive_at: float | None = None

    # ---- работает ли MAX-часть ----

    def mark_alive(self) -> None:
        self._alive_at = self._clock()

    def notifier_alive(self) -> bool:
        return self._alive_at is not None and self._clock() - self._alive_at <= _NOTIFIER_ALIVE_SECONDS

    def _serving(self) -> bool:
        return self.notifier_alive() and not self._storage.is_paused()

    # ---- вызывается проходом Telegram-бота ----

    def active_plates(self) -> set[str]:
        if not self._serving():
            return set()
        return set(self._repository.active_plates(public_access=self._public_access))

    async def on_plate_result(
        self, plate: str, result: UnifiedCheckResult, *, initiator: str, run_id: int | None = None,
    ) -> None:
        if not self._serving():
            return
        subscriptions = self._repository.active_for_plate(plate, public_access=self._public_access)
        if not subscriptions:
            return
        if run_id is None:
            run_id = self._runs.save(
                result, telegram_user_id=MAX_RUN_OWNER, telegram_chat_id=MAX_RUN_OWNER, initiator=initiator,
            )
        for subscription in subscriptions:
            self._repository.grant_run(subscription.max_user_id, run_id, plate)
        earlier = self._pending.get(plate)
        if earlier is None and len(self._pending) >= self._queue_size:
            # Снимки не обновлены — изменения найдутся при следующей проверке.
            logger.warning("MAX TR monitoring: очередь уведомлений переполнена — результат номера отложен")
            return
        merged = _merge(earlier.result, result) if earlier is not None else result
        self._pending[plate] = _PlateResult(plate=plate, result=merged, queued_at=self._clock())
        self._wakeup.set()

    # ---- фоновая задача MAX-бота ----

    def pending(self) -> int:
        return len(self._pending)

    async def run_notifier(self, sender) -> None:
        while True:
            self.mark_alive()
            if not self._pending:
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), _NOTIFIER_TICK_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.notify_pending(sender)
            except Exception:
                logger.exception("MAX TR monitoring: рассылка не выполнена — продолжаю")

    async def notify_pending(self, sender) -> NotifyOutcome:
        """Рассылка накопленного: по номеру — последний результат; на паузе и
        устаревшее — не рассылается (снимки не меняются)."""
        sent = failed = 0
        while self._pending:
            item = self._pending.pop(next(iter(self._pending)))
            self.mark_alive()
            if self._clock() - item.queued_at > _STALE_RESULT_SECONDS:
                logger.info("MAX TR monitoring: результат номера устарел — не рассылается")
                continue
            try:
                if self._storage.is_paused():
                    continue
                outcome = await self.notify_plate(item.plate, item.result, sender)
            except Exception:
                logger.exception("MAX TR monitoring: ошибка рассылки по номеру (остальные продолжаются)")
                continue
            sent += outcome.sent
            failed += outcome.failed
        if sent or failed:
            logger.info("MAX TR monitoring: уведомлений %d, не доставлено %d", sent, failed)
        return NotifyOutcome(sent=sent, failed=failed)

    async def notify_plate(self, plate: str, result: UnifiedCheckResult, sender) -> NotifyOutcome:
        sent = failed = 0
        for subscription in self._repository.active_for_plate(plate, public_access=self._public_access):
            ok, not_ok = await self._notify_subscriber(subscription, result, sender)
            sent += ok
            failed += not_ok
        return NotifyOutcome(sent=sent, failed=failed)

    async def _notify_subscriber(
        self, subscription: MaxTrMonitoring, current: UnifiedCheckResult, sender,
    ) -> tuple[int, int]:
        seen = self._repository.get_seen(subscription.id)
        comparable: list[ProviderCheckResult] = []
        first_time: list[ProviderCheckResult] = []
        for provider_result in current.providers:
            if provider_result.status == ProviderStatus.ERROR:
                continue
            known = seen.get(provider_result.provider)
            if (known is not None and known.checked_at is not None and provider_result.checked_at is not None
                    and _utc_naive(provider_result.checked_at) < _utc_naive(known.checked_at)):
                # Пользователь уже видел более новый результат (ручная проверка
                # после этого прохода) — старый не сравнивается и не рассылается.
                continue
            (comparable if known is not None else first_time).append(provider_result)

        messages: list[tuple[str, ProviderCheckResult]] = []
        for provider_result in first_time:
            if provider_result.status == ProviderStatus.HAS_DEBT:
                messages.append((format_initial_state_notification(current.plate, provider_result), provider_result))
            else:
                self._repository.set_seen(subscription.id, provider_result)

        if comparable:
            providers = tuple(comparable)
            changes = detect_changes(seen, UnifiedCheckResult(
                plate=current.plate, started_at=current.started_at, finished_at=current.finished_at,
                overall_status=derive_overall_status(providers), total_amount=total_amount_for(providers),
                providers=providers,
            ))
            changed = {change.provider for change in changes}
            by_provider = {provider_result.provider: provider_result for provider_result in comparable}
            for provider_result in comparable:
                if provider_result.provider not in changed:
                    self._repository.set_seen(subscription.id, provider_result)
            messages.extend(
                (
                    format_change_notification(current.plate, change, current=by_provider[change.provider]),
                    by_provider[change.provider],
                )
                for change in changes
            )

        sent = failed = 0
        for index, (text, provider_result) in enumerate(messages):
            try:
                await sender.send_notification(subscription.max_user_id, text, None)
            except MaxApiError as exc:
                logger.warning("MAX TR monitoring: уведомление подписке id=%s не доставлено: %s",
                               subscription.id, exc.code)
                if exc.recipient_unavailable:
                    # Пользователь заблокировал бота — остальное ему тоже не уйдёт.
                    sender.mark_blocked(subscription.max_user_id)
                    return sent, len(messages) - index
                failed += 1
                continue
            except Exception:
                logger.exception("MAX TR monitoring: уведомление подписке id=%s не доставлено", subscription.id)
                failed += 1
                continue
            self._repository.set_seen(subscription.id, provider_result)
            sent += 1
        return sent, failed
