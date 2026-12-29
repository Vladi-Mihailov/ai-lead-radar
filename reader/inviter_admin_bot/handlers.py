"""Telethon-адаптер reader/inviter_admin_bot/ — извлекает identity/текст/
callback из реальных Telethon-событий и делегирует всю логику
AdminBotController (см. conversation.py). Сам ничего не решает — тот же
принцип разделения, что и у reader/public_bot/handlers.py.

Identity — ВСЕГДА event.sender_id (numeric), никогда не username."""

import io
import logging
import re

from telethon import Button, TelegramClient, events

from reader.inviter_admin_bot.conversation import AdminBotController
from reader.inviter_admin_bot.dm_draft_callbacks import is_send_callback
from reader.inviter_admin_bot.keyboards import (
    ACCOUNTS_BACK,
    CAMPAIGNS_BACK,
    account_card_keyboard,
    accounts_page_keyboard,
    campaign_card_keyboard,
    campaigns_page_keyboard,
    cancel_keyboard,
    decode_account_dm_toggle_callback,
    decode_account_invite_confirm_callback,
    decode_account_invite_toggle_callback,
    decode_account_limit_callback,
    decode_account_limit_manual_callback,
    decode_account_limit_value_callback,
    decode_account_open_callback,
    decode_account_reauthorize_callback,
    decode_account_sync_callback,
    decode_account_toggle_callback,
    decode_campaign_disable_callback,
    decode_campaign_enable_callback,
    decode_campaign_open_callback,
    decode_campaign_refresh_callback,
    decode_campaign_stats_callback,
    decode_limits_manual_callback,
    decode_limits_open_callback,
    decode_limits_value_callback,
    invite_confirm_keyboard,
    limit_choice_keyboard,
    limits_value_choice_keyboard,
    main_menu_keyboard,
)
from reader.inviter_admin_bot.texts import ACCESS_DENIED_TEXT

logger = logging.getLogger(__name__)


QUEUE_CALLBACK_PREFIX = b"thq_"
QUEUE_DISABLED_TEXT = "Очередь обсуждений выключена."
DEMO_CARD_PREFIX = b"thd_"
DEMO_SCREEN_PREFIX = b"thr_d:"
DEMO_DISABLED_TEXT = "🧪 Демо-режим недоступен."
# «🔗 Открыть карточку» из уведомления (t.me/<бот>?start=thq_v_<id>; в демо thd_v_<id>).
_CARD_START_RE = re.compile(r"^/start\s+(th[qd]_v_\d{1,12})\s*$")


def card_start_payload(text: str | None) -> str | None:
    match = _CARD_START_RE.match((text or "").strip())
    return match.group(1) if match else None


def register(client: TelegramClient, controller: AdminBotController, *, operator_queue=None,
             threads_demo=None) -> None:
    """operator_queue — OperatorQueueDispatcher (reader/threads_monitor/
    operator_queue.py) или None, если режим выключен; threads_demo —
    ThreadsDemoUI (демо-режим раздела, только администраторам) или None."""
    global _MAIN_MENU_EXTRA
    # Кнопки разделов Threads-аналитики в главном меню (пусто, если раздел
    # не подключён — меню прежнее).
    _MAIN_MENU_EXTRA = tuple(controller.main_menu_extra_labels())

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def _on_message(event: events.NewMessage.Event) -> None:
        text = event.raw_text
        if not text or not text.strip():
            return

        # Переход по ссылке на карточку — до проверки доверенных
        # администраторов: операторы раздела ими не являются. Telegram id
        # берётся из события, роль и состояние карточки проверяет диспетчер.
        # Без доступа (или при выключенной очереди) — обычный ответ
        # контроллера, как на любой /start: о разделе ничего не сообщается.
        payload = card_start_payload(text)
        if payload is not None and _may_open(payload, event.sender_id, operator_queue, threads_demo):
            await _open_card(event, payload, operator_queue, threads_demo)
            return
        if payload is not None:
            text = "/start"

        reply = await controller.handle_text(text, chat_id=event.chat_id, telegram_user_id=event.sender_id)
        await _send_reply(event, reply)

    @client.on(events.CallbackQuery(func=lambda e: e.is_private))
    async def _on_callback(event: events.CallbackQuery.Event) -> None:
        data = event.data

        # Демо-режим раздела Threads: экран (thr_d:) и тестовые карточки (thd_).
        if data and data.startswith(DEMO_SCREEN_PREFIX):
            if threads_demo is not None:
                demo_reply = await threads_demo.handle_screen(data, event.sender_id)
                if demo_reply is not None:
                    await _answer_and_send(event, demo_reply)
                    return
        is_demo_card = bool(data) and data.startswith(DEMO_CARD_PREFIX)
        # Очередь обсуждений для операторов — namespace thq_: доступ
        # (список операторов) и атомарное взятие проверяет диспетчер.
        if data and (data.startswith(QUEUE_CALLBACK_PREFIX) or is_demo_card):
            if is_demo_card:
                if threads_demo is None:
                    await event.answer(DEMO_DISABLED_TEXT)
                    return
                result = await threads_demo.handle_card(
                    data, event.sender_id, message_id=getattr(event, "message_id", None),
                )
            elif operator_queue is None:
                await event.answer(QUEUE_DISABLED_TEXT)
                return
            else:
                result = await operator_queue.handle_callback(
                    data, event.sender_id, message_id=getattr(event, "message_id", None),
                )
            await event.answer(result.toast or None, alert=not result.ok)
            if result.text is not None:
                # Карточка, открытая из списка, или предупреждение: само
                # нажатое сообщение показывает актуальный вид карточки.
                try:
                    await event.edit(result.text, buttons=inline_buttons(result.rows or []), link_preview=False)
                except Exception:  # noqa: BLE001 — «сообщение не изменилось» и т. п.
                    logger.info("очередь операторов: нажатое сообщение не обновлено")
            return

        # "✅ Да, отправить" — реальная отправка ЛС (Telegram RPC, может
        # занять несколько секунд): сначала answer, потом результат.
        if is_send_callback(data):
            await event.answer("⏳ Отправляем...")
            send_reply = await controller.handle_dm_send(data, telegram_user_id=event.sender_id)
            if send_reply is not None:
                await _send_reply(event, send_reply, prefer_edit=True)
            return

        # "✉️ ЛС-кампании" — собственный namespace dmc_ (см.
        # dm_campaign_callbacks.py); None — не наш callback.
        dm_reply = controller.handle_dm_callback(data, chat_id=event.chat_id, telegram_user_id=event.sender_id)
        if dm_reply is not None:
            await _answer_and_send(event, dm_reply)
            return

        # Раздел «ФармМост» — namespace pbr_ (pharmbridge_callbacks.py).
        pharmbridge_reply = controller.handle_pharmbridge_callback(
            data, chat_id=event.chat_id, telegram_user_id=event.sender_id,
        )
        if pharmbridge_reply is not None:
            await _answer_and_send(event, pharmbridge_reply)
            return

        # Раздел Threads-аналитики — namespace thr_ (threads_callbacks.py).
        threads_reply = controller.handle_threads_callback(
            data, chat_id=event.chat_id, telegram_user_id=event.sender_id,
        )
        if threads_reply is not None:
            await _answer_and_send(event, threads_reply)
            return

        if data == ACCOUNTS_BACK:
            reply = controller.handle_accounts_back(telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        if data == CAMPAIGNS_BACK:
            reply = controller.handle_campaigns_back(telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        campaign_id = decode_campaign_open_callback(data)
        if campaign_id is not None:
            reply = controller.handle_campaign_open(campaign_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        campaign_id = decode_campaign_enable_callback(data)
        if campaign_id is not None:
            reply = controller.handle_campaign_set_enabled(campaign_id, True, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        campaign_id = decode_campaign_disable_callback(data)
        if campaign_id is not None:
            reply = controller.handle_campaign_set_enabled(campaign_id, False, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        campaign_id = decode_campaign_stats_callback(data)
        if campaign_id is not None:
            reply = controller.handle_campaign_stats(campaign_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        campaign_id = decode_campaign_refresh_callback(data)
        if campaign_id is not None:
            await event.answer("🔄 Обновляем лиды...")
            reply = await controller.handle_campaign_refresh(campaign_id, telegram_user_id=event.sender_id)
            await _send_reply(event, reply, prefer_edit=True)
            return

        account_id = decode_account_open_callback(data)
        if account_id is not None:
            reply = controller.handle_account_open(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        # Phase 3A: права аккаунта (📩 ЛС / 👥 Инвайты; включение инвайтов —
        # через подтверждение). Авторизация — в controller на каждом вызове.
        account_id = decode_account_dm_toggle_callback(data)
        if account_id is not None:
            reply = controller.handle_account_dm_toggle(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_invite_confirm_callback(data)
        if account_id is not None:
            reply = controller.handle_account_invite_confirm(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_invite_toggle_callback(data)
        if account_id is not None:
            reply = controller.handle_account_invite_toggle(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_toggle_callback(data)
        if account_id is not None:
            reply = controller.handle_account_toggle(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_limit_callback(data)
        if account_id is not None:
            reply = controller.handle_account_limit_open(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        limit_value = decode_account_limit_value_callback(data)
        if limit_value is not None:
            account_id, value = limit_value
            reply = controller.handle_account_limit_value(account_id, value, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_limit_manual_callback(data)
        if account_id is not None:
            reply = controller.handle_account_limit_manual_prompt(
                account_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            await _answer_and_send(event, reply)
            return

        account_id = decode_limits_open_callback(data)
        if account_id is not None:
            reply = controller.handle_limits_open(account_id, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        limit_value = decode_limits_value_callback(data)
        if limit_value is not None:
            account_id, value = limit_value
            reply = controller.handle_limits_value(account_id, value, telegram_user_id=event.sender_id)
            await _answer_and_send(event, reply)
            return

        account_id = decode_limits_manual_callback(data)
        if account_id is not None:
            reply = controller.handle_limits_manual_prompt(
                account_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            await _answer_and_send(event, reply)
            return

        account_id = decode_account_sync_callback(data)
        if account_id is not None:
            await event.answer("🔄 Проверяем...")
            reply = await controller.handle_account_sync(account_id, telegram_user_id=event.sender_id)
            await _send_reply(event, reply, prefer_edit=True)
            return

        account_id = decode_account_reauthorize_callback(data)
        if account_id is not None:
            reply = await controller.handle_account_reauthorize(
                account_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            await _answer_and_send(event, reply)
            return

        await event.answer("Неизвестная или устаревшая кнопка", alert=True)

    logger.info("✔ Inviter admin bot handlers зарегистрированы")


_MAIN_MENU_EXTRA: tuple[str, ...] = ()


def _may_open(payload: str, user_id: int, operator_queue, threads_demo) -> bool:
    if payload.startswith("thd_"):
        return threads_demo is not None and threads_demo.allowed(user_id)
    return operator_queue is not None and operator_queue.is_operator(user_id)


async def _open_card(event, payload: str, operator_queue, threads_demo) -> None:
    """Карточку присылает диспетчер (и запоминает для обновлений); здесь —
    только «не найдена» / «устарела» / «демо выключено»."""
    if payload.startswith("thd_"):
        result = await threads_demo.open_card(payload, event.sender_id)
    else:
        result = await operator_queue.open_card(payload, event.sender_id)
    if not result.ok:
        await event.respond(result.toast)


def inline_buttons(rows):
    """[(подпись, bytes callback | str https-ссылка)] → кнопки Telethon
    (ссылка — только https: открыть публикацию Threads)."""
    out = [
        [Button.url(label, data) if isinstance(data, str) else Button.inline(label, data) for label, data in row]
        for row in rows
    ]
    return out or None


async def _answer_and_send(event, reply) -> None:
    await event.answer()
    await _send_reply(event, reply, prefer_edit=True)


async def _send_reply(event, reply, *, prefer_edit: bool = False) -> None:
    buttons = None
    inline_rows = getattr(reply, "inline_rows", None)
    member_menu = getattr(reply, "member_menu", None)
    if reply.show_main_menu:
        buttons = main_menu_keyboard(_MAIN_MENU_EXTRA)
    elif member_menu is not None:
        buttons = [[Button.text(label, resize=True)] for label in member_menu] or None
    elif inline_rows is not None:
        buttons = inline_buttons(inline_rows)
    elif reply.show_cancel_button:
        buttons = cancel_keyboard()
    elif reply.accounts_page_options is not None:
        buttons = accounts_page_keyboard(reply.accounts_page_options)
    elif reply.invite_confirm_account_id is not None:
        buttons = invite_confirm_keyboard(reply.invite_confirm_account_id)
    elif reply.account_card_id is not None:
        buttons = account_card_keyboard(
            reply.account_card_id, enabled=bool(reply.account_card_enabled),
            can_send_dm=reply.account_card_dm, can_invite=reply.account_card_invite,
        )
    elif reply.limit_choice_account_id is not None:
        buttons = limit_choice_keyboard(reply.limit_choice_account_id)
    elif reply.limits_choice_account_id is not None:
        buttons = limits_value_choice_keyboard(reply.limits_choice_account_id)
    elif getattr(reply, "campaigns_page_options", None) is not None:
        buttons = campaigns_page_keyboard(reply.campaigns_page_options)
    elif getattr(reply, "campaign_card_id", None) is not None:
        buttons = campaign_card_keyboard(
            reply.campaign_card_id, enabled=bool(reply.campaign_card_enabled),
            has_pool=bool(getattr(reply, "campaign_card_has_pool", False)),
        )

    if reply.text == ACCESS_DENIED_TEXT:
        buttons = None

    document = getattr(reply, "document", None)
    if document is not None:
        # Файл нельзя «отредактировать» в текстовое сообщение — всегда новое.
        filename, content = document
        stream = io.BytesIO(content)
        stream.name = filename
        await event.respond(reply.text, file=stream, buttons=buttons, force_document=True)
        return

    if prefer_edit:
        try:
            await event.edit(reply.text, buttons=buttons)
            return
        except Exception:
            logger.warning(
                "Не удалось отредактировать сообщение inviter_admin_bot, отправляю новое", exc_info=True,
            )

    await event.respond(reply.text, buttons=buttons)
