"""Раздел eSIM в Telethon-ботах: отрисовка экранов сервиса заказов и доставка его outbox.

Контракт с сервисом: esim-reseller docs/esim-live-api.md (v2; бот заявляет `features`).
Всё здесь fail-open: любая ошибка сервиса eSIM превращается в короткое «раздел временно
недоступен» и никогда не доходит до логики штрафов. В лог не пишутся ни тексты экранов, ни данные
установки (QR, коды активации), ни данные оплаты — только id доставок, id пользователей и типы ошибок.

Кому доступен раздел (EsimShop.allows) — пересечение двух правил:
1. настройка бота (EsimShopSettings.allows: список допущенных / `*_ESIM_PUBLIC=1`) — жёсткий барьер;
2. этап сервиса (`GET /v1/ui/config`: demo/public — все, owner_only — список, closed — никто), кэш до
   60 с; пока этап не известен (сервис недоступен или v1), решает только настройка бота.
Ответ сервиса `hidden: true` сразу убирает кнопку у этого пользователя (меню отправляется заново).
Недопущенные видят прежнее меню, их текст уходит в логику штрафов как раньше, а `esim:`-кнопки из
старых сообщений или подделки вежливо гасятся без обращения к сервису.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from telethon import events
from telethon.tl import types

from reader.esim_shop.config import EsimShopSettings, load_esim_shop_settings
from reader.esim_shop.logfilter import install_esim_log_redaction
from reader.esim_shop.render import caption_parts, decode_photo, inline_buttons, split_html
from reader.esim_shop.stars import (
    PAYSUPPORT_TEXT,
    TERMS_TEXT,
    HttpStarsBackend,
    StarsBackend,
    StarsInvoice,
    StarsPayments,
    StarsSpool,
)

logger = logging.getLogger(__name__)

UNAVAILABLE_TEXT = ("Раздел eSIM временно недоступен. Проверка штрафов работает как обычно — "
                    "попробуйте открыть раздел чуть позже.")
HIDDEN_TEXT = "Раздел пока недоступен."
NOT_AVAILABLE_TOAST = "Эта кнопка сейчас недоступна"
START_PREFIX = "/start esim_"
STARS_COMMANDS = {"/paysupport": "paysupport", "/terms": "terms"}
CONFIG_TTL_SECONDS = 55.0       # контракт: кэш не дольше 60 с
HIDDEN_TTL_SECONDS = 60.0
_PERMANENT_ERRORS = ("UserIsBlockedError", "InputUserDeactivatedError", "PeerIdInvalidError",
                     "ChatWriteForbiddenError", "UserDeactivatedError", "UserDeactivatedBanError")
_OPEN_STAGES = frozenset({"demo", "public"})

__all__ = ["EsimOrdersClient", "EsimShop", "HIDDEN_TEXT", "NOT_AVAILABLE_TOAST", "START_PREFIX", "UNAVAILABLE_TEXT",
           "build_esim_shop", "inline_buttons", "run_esim_delivery_poller"]


class EsimOrdersClient:
    """HTTP-клиент сервиса заказов (127.0.0.1). Возвращает None/[]/(0, None) вместо исключений."""

    def __init__(self, settings: EsimShopSettings, http: httpx.AsyncClient | None = None,
                 features: tuple[str, ...] = ()) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)
        self.features = list(features)
        self.unauthorized = False          # последний ответ — 401 (неверный ключ бота)

    def __repr__(self) -> str:
        return f"EsimOrdersClient({self._settings.orders_url!r})"

    def _note(self, status: int, path: str, quiet: tuple[int, ...] = ()) -> None:
        if status == 401 and not self.unauthorized:
            logger.warning("eSIM: сервис заказов отклонил ключ бота (HTTP 401) — раздел скрыт до исправления ключа")
        if status in (200, 401):
            self.unauthorized = status == 401
        elif status not in quiet:
            logger.warning("eSIM: сервис заказов ответил HTTP %s на %s", status, "/".join(path.split("/")[:3]))

    async def request(self, path: str, body: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None,
                      timeout: float | None = None, method: str = "POST",
                      quiet: tuple[int, ...] = ()) -> tuple[int, Any]:
        """(HTTP-статус, JSON или None); статус 0 — сервис недоступен (сеть/таймаут)."""
        extra: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        if method == "POST":
            extra["json"] = body or {}
        try:
            response = await self._http.request(method, self._settings.orders_url + path,
                                                headers={"X-Api-Key": self._settings.api_key, **(headers or {})},
                                                **extra)
        except httpx.HTTPError as exc:
            logger.warning("eSIM: сервис заказов недоступен (%s)", type(exc).__name__)
            return 0, None
        try:
            data = response.json()
        except ValueError:
            data = None
        self._note(response.status_code, path, quiet)
        return response.status_code, data

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        status, data = await self.request(path, body)
        return data if status == 200 else None

    async def action(self, *, user_id: int, chat_id: int, username: str | None, action: str) -> dict | None:
        data = await self._post("/v1/ui/action", {"user_id": user_id, "chat_id": chat_id, "username": username,
                                                   "action": action[:64], "features": self.features})
        return data if isinstance(data, dict) and isinstance(data.get("text"), str) else None

    async def config(self) -> tuple[int, Any]:
        # 404/405 — сервис контракта v1 (демо): этапа нет, решает настройка бота; без предупреждений.
        return await self.request("/v1/ui/config", method="GET", quiet=(404, 405))

    async def claim(self, limit: int = 10) -> list[dict]:
        data = await self._post("/v1/deliveries/claim", {"limit": limit, "features": self.features})
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    async def ack(self, delivery_id: int) -> None:
        await self._post(f"/v1/deliveries/{int(delivery_id)}/ack", {})

    async def fail(self, delivery_id: int, error: str, *, permanent: bool = False) -> None:
        await self._post(f"/v1/deliveries/{int(delivery_id)}/fail", {"error": error[:200], "permanent": permanent})

    async def aclose(self) -> None:
        await self._http.aclose()


@dataclass(frozen=True)
class ServiceStage:
    """`GET /v1/ui/config`: этап запуска у сервиса (без кэширования ID в логах)."""
    stage: str
    allowed_ids: frozenset[int]
    payment_method: str | None = None
    sales_enabled: bool | None = None

    def allows(self, user_id: int) -> bool:
        if self.stage in _OPEN_STAGES:
            return True
        if self.stage == "owner_only":
            return user_id in self.allowed_ids
        return False                                   # closed и неизвестные этапы — никому

    @classmethod
    def parse(cls, data: Any) -> "ServiceStage | None":
        if not isinstance(data, dict) or not isinstance(data.get("stage"), str):
            return None
        ids = data.get("allowed_user_ids") or []
        allowed = frozenset(int(x) for x in ids if isinstance(x, int) and not isinstance(x, bool)) \
            if isinstance(ids, list) else frozenset()
        method = data.get("payment_method") if isinstance(data.get("payment_method"), str) else None
        sales = data.get("sales_enabled") if isinstance(data.get("sales_enabled"), bool) else None
        return cls(stage=data["stage"], allowed_ids=allowed, payment_method=method, sales_enabled=sales)


# --- куда отправлять: ответ на событие или чат из outbox -------------------------------------------------


class _EventOut:
    def __init__(self, event) -> None:
        self._event = event

    @property
    def telegram(self):
        return self._event.client

    @property
    def chat_id(self) -> int:
        return self._event.chat_id

    async def text(self, text: str, buttons) -> None:
        await self._event.respond(text, parse_mode="html", buttons=buttons, link_preview=False)

    async def photo(self, photo, caption: str | None) -> None:
        await self._event.client.send_file(self._event.chat_id, photo, caption=caption, parse_mode=None)


class _ChatOut:
    def __init__(self, telegram, chat_id: int) -> None:
        self.telegram = telegram
        self.chat_id = chat_id

    async def text(self, text: str, buttons) -> None:
        await self.telegram.send_message(self.chat_id, text, parse_mode="html", buttons=buttons, link_preview=False)

    async def photo(self, photo, caption: str | None) -> None:
        await self.telegram.send_file(self.chat_id, photo, caption=caption, parse_mode=None)


def _command(text: str) -> str:
    head = text.split()[0] if text.split() else ""
    return head.split("@", 1)[0].lower()


class EsimShop:
    def __init__(self, settings: EsimShopSettings, client: EsimOrdersClient, *,
                 main_menu: Callable[[bool, int | None], Any], main_menu_text: str,
                 reset_conversation: Callable[[int], None] | None = None,
                 stars: StarsPayments | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.client = client
        self._main_menu = main_menu
        self._main_menu_text = main_menu_text
        self._reset = reset_conversation
        self.stars = stars if settings.stars_enabled else None
        self._clock = clock
        self.service_stage: ServiceStage | None = None
        self._stage_at: float | None = None
        self._hidden_until: dict[int, float] = {}

    @property
    def label(self) -> str:
        return self.settings.label

    # --- кто видит раздел ---------------------------------------------------------------------

    def allows(self, user_id: int | None) -> bool:
        if not self.settings.allows(user_id):
            return False
        uid = int(user_id)
        until = self._hidden_until.get(uid)
        if until is not None:
            if until > self._clock():
                return False
            self._hidden_until.pop(uid, None)
        if self.client.unauthorized:
            return False
        return self.service_stage is None or self.service_stage.allows(uid)

    def menu_label_for(self, user_id: int | None) -> str | None:
        """Подпись кнопки главного меню для этого пользователя; None — кнопки нет (меню прежнее)."""
        return self.settings.label if self.allows(user_id) else None

    async def refresh_config(self, *, force: bool = False) -> None:
        """Этап сервиса (кэш до 60 с). force — после `hidden: true`, не чаще раза в 5 с."""
        now = self._clock()
        if self._stage_at is not None and now - self._stage_at < (5.0 if force else CONFIG_TTL_SECONDS):
            return
        self._stage_at = now
        status, data = await self.client.config()
        stage = ServiceStage.parse(data) if status == 200 else None
        if stage is None:
            return                                     # 404 (контракт v1) / сбой: прежнее правило
        previous = self.service_stage
        self.service_stage = stage
        if previous is None or (previous.stage, previous.payment_method, previous.sales_enabled) != \
                (stage.stage, stage.payment_method, stage.sales_enabled):
            logger.info("eSIM: этап сервиса %s, оплата %s, продажи %s", stage.stage, stage.payment_method,
                        "открыты" if stage.sales_enabled else "закрыты")
            if stage.payment_method == "telegram_stars" and self.stars is None:
                logger.warning("eSIM: сервис принимает оплату Stars, а у бота %s_ESIM_STARS выключен — "
                               "клиенты увидят «оплата пока недоступна»", self.settings.bot_code)

    def wants_message(self, text: str | None, user_id: int | None = None) -> bool:
        """Только для допущенных: пункт меню, /start esim_<код>, при Stars — /paysupport и /terms."""
        if not self.allows(user_id):
            return False
        text = (text or "").strip()
        if text == self.settings.label or text.startswith(START_PREFIX):
            return True
        return self.stars is not None and _command(text) in STARS_COMMANDS

    # --- сообщения и кнопки -------------------------------------------------------------------

    async def handle_message(self, event, *, is_trusted: bool) -> bool:
        """Пункт меню «📶 …», /start esim_<код>, /paysupport, /terms. False — сообщение не наше."""
        text = (event.raw_text or "").strip()
        if not self.wants_message(text, event.sender_id):
            return False
        command = _command(text)
        if self.stars is not None and command in STARS_COMMANDS:
            await self._support_text(event, STARS_COMMANDS[command])
            return True
        if self._reset is not None:
            try:
                self._reset(event.chat_id)   # незавершённый ввод номера авто не перехватит следующий текст
            except Exception:  # noqa: BLE001
                logger.warning("eSIM: не удалось сбросить шаг диалога")
        if text.startswith(START_PREFIX):
            code = text[len(START_PREFIX):].split()[0] if len(text) > len(START_PREFIX) else ""
            action = f"esim:claim:{code[:40]}"
        else:
            action = "esim:m"
        screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id,
                                          username=await _username(event), action=action)
        await self._show(event, screen, is_trusted=is_trusted, edit=False)
        return True

    async def handle_callback(self, event, *, is_trusted: bool) -> None:
        if not self.allows(event.sender_id):
            # Кнопка из чужого/старого сообщения или подделка: без сервиса и без смены состояния.
            logger.info("eSIM: кнопка раздела от недопущенного пользователя %s погашена", event.sender_id)
            try:
                await event.answer(NOT_AVAILABLE_TOAST)
            except Exception:  # noqa: BLE001
                pass
            return
        data = event.data.decode("utf-8", "replace") if isinstance(event.data, bytes) else str(event.data)
        screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id,
                                          username=await _username(event), action=data)
        try:
            await event.answer((screen or {}).get("toast") or "")
        except Exception:  # noqa: BLE001 - устаревший callback и т.п.
            pass
        await self._show(event, screen, is_trusted=is_trusted, edit=True)

    async def _support_text(self, event, kind: str) -> None:
        text = None
        try:
            text = await self.stars.backend.support_text(kind, user_id=event.sender_id, chat_id=event.chat_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM: текст /%s от сервиса не получен (%s)", kind, type(exc).__name__)
        for chunk in split_html(text or (PAYSUPPORT_TEXT if kind == "paysupport" else TERMS_TEXT)):
            await event.respond(chunk, parse_mode="html", link_preview=False)

    async def _show(self, event, screen: dict | None, *, is_trusted: bool, edit: bool) -> None:
        if screen is None:
            await event.respond(UNAVAILABLE_TEXT, buttons=self._main_menu(is_trusted, event.sender_id))
            return
        if screen.get("hidden"):
            # Сервис скрыл раздел от этого пользователя: меню без кнопки eSIM — сразу.
            self._hidden_until[int(event.sender_id)] = self._clock() + HIDDEN_TTL_SECONDS
            try:
                await self.refresh_config(force=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("eSIM: этап сервиса не обновлён (%s)", type(exc).__name__)
            await event.respond(split_html(screen.get("text") or HIDDEN_TEXT)[0], parse_mode="html",
                                buttons=self._main_menu(is_trusted, event.sender_id), link_preview=False)
            return
        if screen.get("main_menu"):
            await event.respond(self._main_menu_text, buttons=self._main_menu(is_trusted, event.sender_id))
            return
        text = screen.get("text") or ""
        chunks = split_html(text) if text.strip() else []
        simple = not screen.get("photo_b64") and not screen.get("invoice") and len(chunks) == 1
        if edit and simple:
            try:
                await event.edit(chunks[0], parse_mode="html", buttons=inline_buttons(screen.get("buttons")),
                                 link_preview=False)
                return
            except Exception as exc:  # noqa: BLE001 - «message not modified», сообщение с фото и т.п.
                if type(exc).__name__ == "MessageNotModifiedError":
                    return
        await self._render(_EventOut(event), screen)

    async def _render(self, out, item: dict) -> None:
        """Фото (+подпись) -> текст частями (кнопки на последней) -> счёт Stars (если есть и включены)."""
        photo = decode_photo(item.get("photo_b64"))
        caption, long_caption = caption_parts(item.get("caption"))
        if photo is not None:
            await out.photo(photo, caption)
        text = item.get("text") if isinstance(item.get("text"), str) else ""
        chunks = ([] if long_caption is None and (photo is not None or caption is None)
                  else split_html(html.escape(long_caption or caption)))
        chunks += split_html(text) if text.strip() else []
        invoice = None
        if item.get("invoice") is not None:
            invoice = StarsInvoice.parse(item.get("invoice")) if self.stars is not None else None
            if invoice is None:
                logger.warning("eSIM: счёт Stars не выставлен (%s)",
                               "Stars выключены" if self.stars is None else "счёт неполный")
        buttons = inline_buttons(item.get("buttons"))
        for index, chunk in enumerate(chunks):
            await out.text(chunk, buttons if index == len(chunks) - 1 else None)
        if invoice is not None:
            await self.stars.send_invoice(out.telegram, out.chat_id, invoice)

    # --- outbox ---------------------------------------------------------------------------------

    async def deliver_pending(self, telegram) -> int:
        """Одна выборка outbox: отправить своим токеном, подтвердить или вернуть с ошибкой."""
        sent = 0
        for item in await self.client.claim():
            delivery_id = item.get("delivery_id")
            kind = item.get("kind")
            try:
                chat_id = int(item["chat_id"])
                if kind == "stars_refund":
                    await self._refund(telegram, chat_id, item)
                else:
                    await self._render(_ChatOut(telegram, chat_id), item)
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                refund_error = kind == "stars_refund"
                permanent = name in _PERMANENT_ERRORS or isinstance(exc, StarsDisabledError) or (
                    refund_error and StarsPayments.refund_error_is_permanent(exc))
                # Контракт: error — имя исключения; у возврата добавляется код Telegram (CHARGE_ID_INVALID…).
                detail = getattr(exc, "message", None) if refund_error else None
                error = f"{name}:{detail}" if isinstance(detail, str) and detail else name
                logger.warning("eSIM: доставка %s не отправлена (%s)", delivery_id, name)
                await self.client.fail(delivery_id, error, permanent=permanent)
                continue
            await self.client.ack(delivery_id)
            logger.info("eSIM: доставка %s отправлена (%s)", delivery_id, kind)
            sent += 1
        return sent

    async def _refund(self, telegram, chat_id: int, item: dict) -> None:
        if self.stars is None:
            raise StarsDisabledError("stars_disabled")
        charge_id = item.get("telegram_payment_charge_id") or item.get("charge_id")
        if not isinstance(charge_id, str) or not charge_id:
            raise StarsDisabledError("charge_id_missing")
        user_id = int(item.get("user_id") or chat_id)
        result = await self.stars.refund(telegram, user_id, charge_id)
        logger.info("eSIM Stars: возврат пользователю %s — %s", user_id, result)
        if isinstance(item.get("text"), str) and item["text"].strip():
            try:
                await self._render(_ChatOut(telegram, chat_id), {"text": item["text"], "buttons": item.get("buttons")})
            except Exception as exc:  # noqa: BLE001 - возврат уже сделан: повтор доставки не должен его повторять
                logger.warning("eSIM Stars: сообщение о возврате не отправлено (%s)", type(exc).__name__)

    # --- Stars: обработчики обновлений Telegram ----------------------------------------------------

    def attach_payment_handlers(self, client) -> None:
        """Только при <BOT>_ESIM_STARS=1: pre_checkout_query и служебные сообщения об оплате/возврате
        (обычные обработчики NewMessage служебных сообщений не видят)."""
        if self.stars is None:
            return
        stars = self.stars

        async def _on_precheckout(update) -> None:
            try:
                await stars.answer_precheckout(client, update)
            except Exception as exc:  # noqa: BLE001 - не отдаём исключение (и его данные) в лог Telethon
                logger.warning("eSIM Stars: pre_checkout не обработан (%s)", type(exc).__name__)

        async def _on_new_message(update) -> None:
            item = StarsPayments.payment_from_update(update) or StarsPayments.refund_from_update(update)
            if item is None:
                return
            try:
                await stars.on_payment(item)
            except Exception as exc:  # noqa: BLE001 - очередь на диске; фон повторит
                logger.error("eSIM Stars: оплата/возврат пользователя %s не обработаны (%s)",
                             item.user_id, type(exc).__name__)

        client.add_event_handler(_on_precheckout, events.Raw(types.UpdateBotPrecheckoutQuery))
        client.add_event_handler(_on_new_message, events.Raw(types.UpdateNewMessage))
        logger.info("eSIM: оплата Telegram Stars включена (pre_checkout, successful_payment, возвраты)")

    async def aclose(self) -> None:
        await self.client.aclose()
        if self.stars is not None:
            self.stars.close()


class StarsDisabledError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def _username(event) -> str | None:
    try:
        sender = await event.get_sender()
    except Exception:  # noqa: BLE001
        return None
    return getattr(sender, "username", None) if sender is not None else None


def build_esim_shop(bot_code: str, env, *, main_menu: Callable[[bool, int | None], Any], main_menu_text: str,
                    reset_conversation: Callable[[int], None] | None = None,
                    http: httpx.AsyncClient | None = None,
                    stars_spool_path: str | Path | None = None,
                    stars_backend: StarsBackend | None = None) -> EsimShop | None:
    """None — раздел выключен или скрыт от всех: вызывающий код ничего не меняет в меню и обработчиках.

    main_menu(is_trusted, user_id) — главное меню бота для этого пользователя (с кнопкой раздела,
    только если он допущен)."""
    settings = load_esim_shop_settings(bot_code, env)
    if settings is None:
        return None
    install_esim_log_redaction()
    features = ("url_buttons", "stars") if settings.stars_enabled else ("url_buttons",)
    client = EsimOrdersClient(settings, http, features=features)
    shop = EsimShop(settings, client, main_menu=main_menu, main_menu_text=main_menu_text,
                    reset_conversation=reset_conversation)
    if settings.stars_enabled:
        if stars_spool_path is None:
            logger.warning("eSIM: очередь подтверждений Stars в памяти — после перезапуска повторов не будет")
        spool = StarsSpool(stars_spool_path if stars_spool_path is not None else ":memory:")
        shop.stars = StarsPayments(stars_backend or HttpStarsBackend(client), spool, allows=settings.allows)
    return shop


async def run_esim_delivery_poller(shop: EsimShop | None, telegram, *, stop: asyncio.Event | None = None) -> None:
    """Фон: этап сервиса (раз в минуту), outbox, повтор незаписанных оплат Stars. Никогда не падает."""
    if shop is None:
        return
    interval = shop.settings.poll_interval_seconds
    while stop is None or not stop.is_set():
        try:
            await shop.refresh_config()
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM: этап сервиса не обновлён (%s)", type(exc).__name__)
        try:
            sent = await shop.deliver_pending(telegram)
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM: проход доставки не удался (%s)", type(exc).__name__)
            sent = 0
        if shop.stars is not None:
            try:
                await shop.stars.retry_due()
            except Exception as exc:  # noqa: BLE001
                logger.warning("eSIM Stars: повтор подтверждений не удался (%s)", type(exc).__name__)
        await asyncio.sleep(0.2 if sent else interval)
