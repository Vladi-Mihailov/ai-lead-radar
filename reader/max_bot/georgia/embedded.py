"""MAX-бот Грузии внутри процесса @GEShtrafbot (reader/public_bot/main.py):
сборка рантайма из ТЕХ ЖЕ объектов, что у Telegram-бота — задачи и штрафы,
FineCheckService (общий police.ge session и circuit breaker),
SubscriptionService (общий guard проверки задачи), ConversationController
(тексты проверки и сумм), PayableAmountService (те же лимиты Georgian Card),
FineStatusTracker, пауза и граница уведомлений Грузии, первичная проверка
номеров. Своих планировщиков запросов к police.ge и Georgian Card у MAX нет:
фоновая задача MAX — только доставка уведомлений из БД.

Запуск: main.py добавляет run_embedded_max_bot("ge", os.environ, build) в
общий список задач процесса; при MAX_GE_ENABLED != on он сразу завершается.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from reader.max_bot.api import MaxApi
from reader.max_bot.georgia import keyboards as kb
from reader.max_bot.georgia.conversation import ManagerAlert, MaxGeorgiaBot
from reader.max_bot.georgia.delivery import MaxGeorgiaDelivery
from reader.max_bot.georgia.hooks import MaxGeorgiaSubscriberHooks, max_recipient_available
from reader.max_bot.georgia.repository import MaxGeorgiaRepository
from reader.max_bot.georgia.service import MaxGeorgiaService
from reader.max_bot.runtime import MaxBotRuntime, MaxDispatcher, MaxNotificationSender, MaxResponder
from reader.max_bot.settings import MaxBotConfig
from reader.max_bot.storage import MaxBotStorage

logger = logging.getLogger(__name__)

DELIVERY_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class MaxGeorgiaDeps:
    """Объекты процесса @GEShtrafbot, которые MAX использует совместно."""

    db_path: Path | str
    task_repository: object
    detected_fine_repository: object
    check_service: object
    subscription_service: object
    controller: object
    status_tracker: object
    notification_control: object
    tz: ZoneInfo
    payment_help_url: str | None
    payable_amount_service: object | None = None
    plate_bootstrap_repository: object | None = None
    manager_alert: ManagerAlert | None = None
    # Те же хуки, что переданы в SubscriptionService/PayableAmountService:
    # доставка отмечает в них, что MAX жив (см. hooks.py).
    hooks: MaxGeorgiaSubscriberHooks | None = None


async def run_delivery_loop(
    delivery: MaxGeorgiaDelivery, *, on_tick: Callable[[], None] | None = None,
    interval: float = DELIVERY_INTERVAL_SECONDS, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Тик доставки раз в interval секунд; ошибка тика — только лог.
    on_tick — после успешного тика (отметка «доставка MAX жива»)."""
    while True:
        try:
            await delivery.run_once()
            if on_tick is not None:
                on_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MAX GE: тик доставки уведомлений завершился ошибкой")
        await sleep(interval)


def build_max_georgia_runtime(config: MaxBotConfig, api: MaxApi, deps: MaxGeorgiaDeps) -> MaxBotRuntime:
    storage = MaxBotStorage(deps.db_path, bot="ge")
    repository = MaxGeorgiaRepository(deps.db_path)
    try:
        service = MaxGeorgiaService(
            repository,
            task_repository=deps.task_repository, check_service=deps.check_service,
            subscription_service=deps.subscription_service, tz=deps.tz,
            payable_amount_service=deps.payable_amount_service, plate_bootstrap=deps.plate_bootstrap_repository,
        )
        responder = MaxResponder(api, error_keyboard=kb.back_to_menu())
        bot = MaxGeorgiaBot(
            service, storage, deps.controller, payment_help_url=deps.payment_help_url,
            manager_alert=deps.manager_alert,
        )
        dispatcher = MaxDispatcher(storage, bot, responder, public_access=config.public_access)
        payable_repository = (
            deps.payable_amount_service.repository if deps.payable_amount_service is not None else None
        )
        delivery = MaxGeorgiaDelivery(
            repository, deps.detected_fine_repository, MaxNotificationSender(responder, storage),
            tz=deps.tz, payment_help_url=deps.payment_help_url, status_tracker=deps.status_tracker,
            notification_control=deps.notification_control, payable_repository=payable_repository,
            plate_bootstrap=deps.plate_bootstrap_repository, max_paused=storage.is_paused,
            recipient_available=lambda max_user_id: max_recipient_available(
                storage, max_user_id, public_access=config.public_access,
            ),
        )
    except Exception:
        repository.close()
        storage.close()
        raise

    def close() -> None:
        repository.close()
        storage.close()

    on_tick = deps.hooks.mark_alive if deps.hooks is not None else None
    return MaxBotRuntime(
        config, api, dispatcher, background=(lambda: run_delivery_loop(delivery, on_tick=on_tick),), close=close,
    )


def telegram_manager_alert(client, *, chat_id: int | None, paused: Callable[[], bool]) -> ManagerAlert | None:
    """Отправка в группу менеджеров тем же Telegram-клиентом и тем же
    способом, что handlers.py::_notify_manager_alert_if_any (parse_mode md,
    пропуск на паузе уведомлений Грузии). Кнопки первичной проверки — те же
    «✅ Штрафов нет» / «➕ Добавить штраф»."""
    if chat_id is None:
        return None

    async def send(text: str, bootstrap_car_number: str | None) -> None:
        if paused():
            logger.info("MAX GE: уведомления Грузии на паузе — сообщение менеджерам не отправлено")
            return
        buttons = None
        if bootstrap_car_number is not None:
            from telethon import Button

            from reader.public_bot import keyboards as public_keyboards
            from reader.public_bot import texts as ge_texts

            buttons = [[
                Button.inline(
                    ge_texts.MANUAL_BOOTSTRAP_NO_FINES_LABEL,
                    public_keyboards.encode_manual_bootstrap_nofine_callback(bootstrap_car_number),
                ),
                Button.inline(
                    ge_texts.MANUAL_BOOTSTRAP_ADD_FINE_LABEL,
                    public_keyboards.encode_manual_bootstrap_addfine_start_callback(bootstrap_car_number),
                ),
            ]]
        await client.send_message(chat_id, text, parse_mode="md", buttons=buttons)

    return send
