"""EsimShop для бота, в котором кроме eSIM ничего нет.

Куда уходит сообщение клиента (EsimBotShop._route):
- команда — на свой экран; /start ge|am|tr — сразу тарифы страны, /start ge_3_15 — сразу тариф «3 ГБ на 15 дней» (такие
  ссылки стоят на сайте), /start esim_<код> — заказ, оформленный менеджером; /operator со словами — сразу вопрос;
- экран ждёт e-mail для чека — адрес, в том числе с опечаткой, идёт в заказ (что не так, объяснит сервис). Фраза из нескольких
  слов без «@» — это вопрос; e-mail заказ после него ждёт по-прежнему;
- экран ждёт вопрос или ответ оператору — туда;
- любой другой текст — ASK_ACTION: страну, подсказку или оператора выбирает сервис. Длинный текст (больше одной строки
  сервиса) — сразу оператору и целиком (PERSON_ACTION): подсказка прочла бы только его начало.

Действия одного клиента выполняются по очереди: второе быстрое сообщение дождётся первого, второе нажатие кнопки гаснет
(EsimShop._busy). Поэтому из двух сообщений не выйдет двух запросов, а из двух нажатий — двух заказов.
"""

from __future__ import annotations

import asyncio
import logging
import re
import textwrap
import time
from contextlib import asynccontextmanager
from typing import Any, Callable

import httpx
from telethon import events
from telethon.tl import types

from reader.esim_shop.config import EsimShopSettings, load_esim_shop_settings
from reader.esim_shop.logfilter import EsimRedactFilter, install_esim_log_redaction
from reader.esim_shop.render import inline_buttons
from reader.esim_shop.shop import (
    _BARE_EMAIL,
    INPUT_TTL_SECONDS,
    NOT_AVAILABLE_TOAST,
    EsimOrdersClient,
    EsimShop,
    _awaited,
    _username,
)
from reader.settings import ConfigError

logger = logging.getLogger(__name__)

BOT_CODE = "ES"
FEATURES = ("url_buttons", "text_input", "free_text")
START_ACTION, OPERATOR_ACTION = "esim:m", "esim:op"
ASK_ACTION, PERSON_ACTION = "esim:em:op", "esim:em:op:1"        # слова клиента: решает сервис | сразу оператору
COMMANDS = {"/my": "esim:my", "/help": "esim:info", "/privacy": "esim:info", "/operator": OPERATOR_ACTION,
            "/support": OPERATOR_ACTION}
_START_LINK = re.compile(r"(ge|am|tr)(?:_([0-9]{1,3}_[0-9]{1,3}))?", re.IGNORECASE)     # страна | страна_ГБ_дни
CLAIM_PREFIX = "esim_"
_REQUEST_LINE = re.compile(r"esim:em:(?:@[A-Z]{2}:)?a:\d+")      # «ещё одна строка в запрос оператору»

UNAVAILABLE_TEXT = "Сервис сейчас не отвечает. Попробуйте через минуту: ваши заказы сохранены."
NOT_TAKEN_TEXT = "Сообщение не принято: сервис сейчас не отвечает. Отправьте его ещё раз через минуту."
CLOSED_TEXT = "Бот пока не открыт. Загляните позже."
WORDS_ONLY_TEXT = "Напишите, пожалуйста, словами: фото, голосовые и файлы бот не читает."
FILE_DROPPED_TEXT = "Передан только текст, без фото и файлов."
CUT_TEXT = "Сообщение длинное, принято только начало. Отправьте остальное следующим сообщением."
TOO_FAST_TEXT = "Слишком быстро, это сообщение не принято. Подождите пару секунд и отправьте его ещё раз."
START_BUTTON = "🌍 Выбрать страну"

LINE, MAX_LINES = 190, 5            # сервис хранит до 200 символов в строке вопроса: длинный идёт несколькими строками
WAITING_LIMIT = 3                   # сообщений одного клиента, которые ждут ответа на предыдущее
HINT_SECONDS = 10.0                 # альбом из пяти фото — одна просьба писать словами, а не пять


class _Turns:
    """Действия одного клиента — по очереди и в порядке прихода; разные клиенты друг друга не ждут."""

    def __init__(self) -> None:
        self._queues: dict[int, tuple[asyncio.Lock, list[int]]] = {}

    @property
    def active(self) -> bool:
        return bool(self._queues)

    def waiting(self, uid: int) -> int:
        """Сколько действий клиента уже в работе и в очереди."""
        queue = self._queues.get(uid)
        return queue[1][0] if queue else 0

    @asynccontextmanager
    async def turn(self, uid: int):
        lock, count = self._queues.setdefault(uid, (asyncio.Lock(), [0]))
        count[0] += 1
        try:
            async with lock:
                yield
        finally:
            count[0] -= 1
            if not count[0]:
                self._queues.pop(uid, None)


def _like_address(text: str) -> bool:
    """Ответ на просьбу об e-mail, пусть и с опечаткой: что-то с «@», одно слово или одни цифры (телефон)."""
    return "@" in text or len(text.split()) == 1 or not any(ch.isalpha() for ch in text)


def _request_line(screen: dict | None) -> str | None:
    """Действие «ещё одна строка в этот запрос», если экран — запрос оператору."""
    wait = _awaited(screen) if screen is not None else None
    return wait[1] if wait is not None and _REQUEST_LINE.fullmatch(wait[1]) else None


def _has_file(event) -> bool:
    media = getattr(getattr(event, "message", None), "media", None)
    return media is not None and not isinstance(media, (types.MessageMediaWebPage, types.MessageMediaEmpty))


class EsimBotShop(EsimShop):
    def __init__(self, settings: EsimShopSettings, client: EsimOrdersClient, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(settings, client, main_menu=lambda _trusted, _uid: None, main_menu_text=CLOSED_TEXT, clock=clock)
        self._turns = _Turns()
        self._email: dict[int, tuple[str, float]] = {}      # заказ, который ждёт e-mail: действие сервиса и срок
        self._hinted: dict[int, float] = {}

    # --- сообщения ------------------------------------------------------------------------------

    async def handle_message(self, event, *, is_trusted: bool = False) -> bool:
        if not event.is_private or not event.sender_id:
            return False
        uid, text = int(event.sender_id), (event.raw_text or "").strip()
        if not self.allows(uid):
            await event.respond(CLOSED_TEXT)
        elif not text:
            await self._ask_for_words(event, uid)
        elif self._turns.waiting(uid) > WAITING_LIMIT:
            await event.respond(TOO_FAST_TEXT)
        else:
            async with self._turns.turn(uid):
                self._busy.add(uid)
                try:
                    await self._answer(event, uid, text)
                finally:
                    self._busy.discard(uid)
        return True

    async def handle_callback(self, event, *, is_trusted: bool = False) -> None:
        if not event.is_private or not event.sender_id:
            return
        data = event.data if isinstance(event.data, bytes) else str(event.data).encode()
        if not data.startswith(b"esim:"):
            await event.answer(NOT_AVAILABLE_TOAST)
            return
        uid = int(event.sender_id)
        if uid in self._busy or not self.allows(uid):
            await super().handle_callback(event, is_trusted=False)      # только всплывающий ответ
            return
        async with self._turns.turn(uid):
            await super().handle_callback(event, is_trusted=False)

    async def _ask_for_words(self, event, uid: int) -> None:
        now = self._clock()
        self._hinted = {u: at for u, at in self._hinted.items() if now - at < HINT_SECONDS}
        if uid not in self._hinted:
            self._hinted[uid] = now
            await event.respond(WORDS_ONLY_TEXT)

    async def _do(self, event, action: str, text: str | None = None) -> dict | None:
        screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id, username=await _username(event),
                                          action=action, text=text)
        self._remember_input(event.sender_id, screen)
        return screen

    async def _answer(self, event, uid: int, text: str) -> None:
        action, words = self._route(uid, text)
        if words is None:
            await self._show(event, await self._do(event, action), is_trusted=False, edit=False)
            return
        if uid in self._email and action == self._email[uid][0]:
            screen, left = await self._do(event, action, words), False
            if screen is not None and self._input.get(uid, ("",))[0] != "email":
                self._email.pop(uid, None)              # адрес принят, заказ его больше не ждёт
        else:
            screen, left = await self._pass_question(event, action, words)
        if screen is None:
            await event.respond(NOT_TAKEN_TEXT)
            return
        await self._show(event, screen, is_trusted=False, edit=False)
        if left:
            await event.respond(CUT_TEXT)
        elif _has_file(event):
            await event.respond(FILE_DROPPED_TEXT)

    async def _pass_question(self, event, action: str, words: str) -> tuple[dict | None, bool]:
        """(последний экран, осталось ли непринятое). Длинный вопрос — строками в один и тот же запрос оператору."""
        first, *rest = textwrap.wrap(" ".join(words.split()), LINE, break_on_hyphens=False)
        screen = await self._do(event, PERSON_ACTION if rest and action == ASK_ACTION else action, first)
        if rest and screen is not None and action != ASK_ACTION and _request_line(screen) is None:
            screen = await self._do(event, PERSON_ACTION, first) or screen      # на начало ответила подсказка, а не запрос
        for number, line in enumerate(rest, 2):
            into = _request_line(screen) if number <= MAX_LINES else None
            answer = await self._do(event, into, line) if into else None
            if answer is None:
                return screen, True
            screen = answer
        return screen, False

    def _route(self, uid: int, text: str) -> tuple[str, str | None]:
        """(действие сервиса, слова клиента к нему или None)."""
        if text.startswith("/"):
            head, rest = (*text.split(maxsplit=1), "")[:2]
            command = head.split("@", 1)[0].lower()
            if command == "/start" and rest.startswith(CLAIM_PREFIX):
                return f"esim:claim:{rest[len(CLAIM_PREFIX):].split(' ')[0][:40]}", None
            if command == "/start" and (link := _START_LINK.fullmatch(rest)):
                return f"esim:@{link[1].upper()}:{f'p:{link[2]}' if link[2] else 'm'}", None
            action = COMMANDS.get(command, START_ACTION)
            return (PERSON_ACTION, rest) if rest and action == OPERATOR_ACTION else (action, None)
        now = self._clock()
        for waits, until in ((self._input, 2), (self._email, 1)):
            if uid in waits and waits[uid][until] <= now:
                del waits[uid]
        kind = self._input[uid][0] if uid in self._input else None
        if uid in self._email and (_BARE_EMAIL.fullmatch(text) or kind == "email" and _like_address(text)):
            return self._email[uid][0], text
        return self._input[uid][1] if kind == "text" else ASK_ACTION, text

    def _remember_input(self, user_id: int, screen: dict | None) -> None:
        super()._remember_input(user_id, screen)
        answer = _awaited(screen) if screen is not None else None
        if answer is not None and answer[0] == "email":
            self._email[int(user_id)] = (answer[1], self._clock() + INPUT_TTL_SECONDS)

    # --- экраны ---------------------------------------------------------------------------------

    async def _show(self, event, screen: dict | None, *, is_trusted: bool, edit: bool) -> None:
        if screen is None:
            await event.respond(UNAVAILABLE_TEXT, buttons=inline_buttons([[(START_BUTTON, START_ACTION)]]))
            return
        if screen.get("hidden"):
            screen = {**screen, "text": CLOSED_TEXT}
        elif screen.get("main_menu"):                   # для этого бота сервис такого не присылает
            screen = {"text": screen["text"], "buttons": [[(START_BUTTON, START_ACTION)]]}
        await super()._show(event, screen, is_trusted=False, edit=edit)

    async def finish(self, seconds: float) -> None:
        """Остановка процесса: дать начатым ответам закончиться."""
        until = time.monotonic() + seconds
        while self._turns.active and time.monotonic() < until:
            await asyncio.sleep(0.05)


def build_esim_bot(env, *, http: httpx.AsyncClient | None = None,
                   clock: Callable[[], float] = time.monotonic) -> EsimBotShop:
    """ConfigError — с неверными настройками бот не запускается: молчащий бот хуже остановленного."""
    settings = load_esim_shop_settings(BOT_CODE, env)
    if settings is None:
        raise ConfigError("настройки eSIM-бота неполны или неверны (подробности могут быть строкой выше). Нужны "
                          "ESIMBOT_ESIM_ENABLED=1, ESIMBOT_ESIM_PUBLIC=1 или ESIMBOT_ESIM_ALLOWED_IDS, ESIMBOT_ESIM_API_KEY "
                          "(от 24 символов) и ESIM_ORDERS_URL на 127.0.0.1")
    if settings.stars_enabled:
        raise ConfigError("ESIMBOT_ESIM_STARS: этот бот не принимает оплату звёздами, уберите настройку")
    install_esim_log_redaction()
    for name in ("reader.esim_bot.shop", "reader.esim_bot.main"):
        target = logging.getLogger(name)
        if not any(isinstance(f, EsimRedactFilter) for f in target.filters):
            target.addFilter(EsimRedactFilter())
    return EsimBotShop(settings, EsimOrdersClient(settings, http, features=FEATURES), clock=clock)


def register(client: Any, shop: EsimBotShop) -> None:
    """Только личные чаты. Ошибка одного сообщения остаётся при нём; в журнал — лишь её тип, без слов клиента."""

    async def on_message(event) -> None:
        try:
            await shop.handle_message(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM-бот: сообщение не обработано (%s)", type(exc).__name__)

    async def on_button(event) -> None:
        try:
            await shop.handle_callback(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM-бот: кнопка не обработана (%s)", type(exc).__name__)

    client.add_event_handler(on_message, events.NewMessage(incoming=True, func=lambda e: e.is_private))
    client.add_event_handler(on_button, events.CallbackQuery(func=lambda e: e.is_private))
