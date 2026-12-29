"""Telethon-адаптер клиентского бота «ФармМост | Тбилиси».

Сам ничего не решает: достаёт chat id, текст, признак вложения и @username
отправителя (только в память сеанса — для кнопки «Использовать @…») и
передаёт в PharmBridgeSurvey; ответ рисует кнопками и правит сообщение.

Только личные чаты. В лог не пишутся ни тексты, ни контакты, ни chat id —
только тип события.
"""

import logging

from telethon import Button, TelegramClient, events

from reader.pharmbridge.survey import PharmBridgeSurvey, Reply

logger = logging.getLogger(__name__)

COMMANDS_START = ("/start",)
COMMAND_CANCEL = "/cancel"
COMMAND_HELP = "/help"


def route_message(survey: PharmBridgeSurvey, *, chat_id: int, text: str | None, has_media: bool,
                  username: str | None) -> Reply | None:
    """Ответ на входящее сообщение; None — ничего не отвечать."""
    if has_media:
        return survey.media(chat_id)
    value = (text or "").strip()
    if not value:
        return None
    parts = value.split()
    command = parts[0].split("@")[0].casefold()
    if command in COMMANDS_START:
        # t.me/<бот>?start=threads → «/start threads»: код канала из белого списка.
        return survey.start(chat_id, username=username, source=parts[1] if len(parts) > 1 else None)
    if command == COMMAND_CANCEL:
        return survey.cancel(chat_id)
    if command == COMMAND_HELP:
        return survey.help(chat_id)
    return survey.text(chat_id, value, username=username)


def route_callback(survey: PharmBridgeSurvey, *, chat_id: int, data: bytes | None) -> Reply | None:
    """None — не кнопка бота."""
    if not data:
        return None
    try:
        raw = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    return survey.press(chat_id, raw)


def buttons_for(reply: Reply):
    if not reply.rows:
        return None
    return [[Button.inline(label, data.encode("ascii")) for label, data in row] for row in reply.rows]


def register(client: TelegramClient, survey: PharmBridgeSurvey) -> None:
    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def _on_message(event: events.NewMessage.Event) -> None:
        has_media = bool(event.message.photo or event.message.document)
        username = None
        if not has_media:
            sender = await event.get_sender()
            username = getattr(sender, "username", None)
        reply = route_message(survey, chat_id=event.chat_id, text=event.raw_text, has_media=has_media,
                              username=username)
        if reply is None:
            return
        logger.info("фармМост: сообщение обработано (%s)", "медиа" if has_media else "текст")
        await event.respond(reply.text, buttons=buttons_for(reply))

    @client.on(events.CallbackQuery(func=lambda e: e.is_private))
    async def _on_callback(event: events.CallbackQuery.Event) -> None:
        reply = route_callback(survey, chat_id=event.chat_id, data=event.data)
        if reply is None:
            await event.answer()
            return
        if reply.ignored:
            await event.answer(reply.text)
            return
        await event.answer()
        try:
            await event.edit(reply.text, buttons=buttons_for(reply))
        except Exception as exc:  # noqa: BLE001 — старое сообщение нельзя править: шлём новое
            logger.info("фармМост: правка сообщения не удалась (%s), отправляем новое", type(exc).__name__)
            await event.respond(reply.text, buttons=buttons_for(reply))
