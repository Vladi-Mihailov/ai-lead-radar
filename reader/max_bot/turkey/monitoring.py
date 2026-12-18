"""Мониторинг MAX-подписчиков Турции — ЧАСТЬ планового прохода Telegram-бота
(reader/turkey_bot/monitoring/monitoring_service.py, 21:00 Europe/Istanbul),
без своего расписания и без своих запросов к GİB/Avrasya/KGM.

MaxTurkeyMonitoringHook передаётся в TurkeyMonitoringService (max_hook):
  - active_plates() — номера с обслуживаемыми MAX-подписками (не на паузе,
    пользователь не заблокировал бота, в закрытом тесте — в списке допуска).
    Номер, на который подписаны и в Telegram, проходом проверяется как раньше
    — один раз; номер только MAX-подписчиков проходом проверяется один раз по
    тем же правилам (очередь и суточный лимит GİB, выключатель Avrasya, KGM);
  - on_plate_result() — результат этой проверки номера: сохраняется в общую
    историю под владельцем 0 (initiator max_monitoring_<slot>), выдаётся
    каждому MAX-подписчику номера (max_tr_run_access) и ставится в очередь
    уведомлений. Быстро и без сети: проход Telegram не ждёт MAX API.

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
from dataclasses import dataclass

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


@dataclass(frozen=True)
class _PlateResult:
    plate: str
    result: UnifiedCheckResult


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
    ):
        self._repository = repository
        self._runs = run_repository
        self._storage = storage
        self._public_access = public_access
        self._queue: asyncio.Queue[_PlateResult] = asyncio.Queue(maxsize=queue_size)

    # ---- вызывается проходом Telegram-бота ----

    def active_plates(self) -> set[str]:
        if self._storage.is_paused():
            return set()
        return set(self._repository.active_plates(public_access=self._public_access))

    async def on_plate_result(self, plate: str, result: UnifiedCheckResult, *, initiator: str) -> None:
        if self._storage.is_paused():
            return
        subscriptions = self._repository.active_for_plate(plate, public_access=self._public_access)
        if not subscriptions:
            return
        run_id = self._runs.save(
            result, telegram_user_id=MAX_RUN_OWNER, telegram_chat_id=MAX_RUN_OWNER, initiator=initiator,
        )
        for subscription in subscriptions:
            self._repository.grant_run(subscription.max_user_id, run_id, plate)
        try:
            self._queue.put_nowait(_PlateResult(plate=plate, result=result))
        except asyncio.QueueFull:
            # Снимки не обновлены — изменения найдутся при следующей проверке.
            logger.warning("MAX TR monitoring: очередь уведомлений переполнена — результат номера отложен")

    # ---- фоновая задача MAX-бота ----

    def pending(self) -> int:
        return self._queue.qsize()

    async def run_notifier(self, sender) -> None:
        while True:
            item = await self._queue.get()
            try:
                if self._storage.is_paused():
                    continue
                outcome = await self.notify_plate(item.plate, item.result, sender)
                if outcome.sent or outcome.failed:
                    logger.info("MAX TR monitoring: уведомлений %d, не доставлено %d", outcome.sent, outcome.failed)
            except Exception:
                logger.exception("MAX TR monitoring: ошибка рассылки по номеру (остальные продолжаются)")
            finally:
                self._queue.task_done()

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
            (comparable if provider_result.provider in seen else first_time).append(provider_result)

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
                (format_change_notification(current.plate, change), by_provider[change.provider]) for change in changes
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
