"""Раздел eSIM в Telethon-ботах: отрисовка экранов сервиса заказов и доставка его outbox.

Всё здесь fail-open: любая ошибка сервиса eSIM превращается в короткое «раздел временно
недоступен» и никогда не доходит до логики штрафов. В лог не пишутся ни тексты экранов, ни данные
установки (QR, коды активации) — только id доставок и типы ошибок.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from typing import Any, Callable

import httpx
from telethon import Button

from reader.esim_shop.config import EsimShopSettings, load_esim_shop_settings

logger = logging.getLogger(__name__)

UNAVAILABLE_TEXT = ("Раздел eSIM временно недоступен. Проверка штрафов работает как обычно — "
                    "попробуйте открыть раздел чуть позже.")
START_PREFIX = "/start esim_"
_PERMANENT_ERRORS = ("UserIsBlockedError", "InputUserDeactivatedError", "PeerIdInvalidError",
                     "ChatWriteForbiddenError", "UserDeactivatedError", "UserDeactivatedBanError")


class EsimOrdersClient:
    """HTTP-клиент сервиса заказов (127.0.0.1). Возвращает None/[] вместо исключений."""

    def __init__(self, settings: EsimShopSettings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)

    def __repr__(self) -> str:
        return f"EsimOrdersClient({self._settings.orders_url!r})"

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            response = await self._http.post(self._settings.orders_url + path, json=body,
                                             headers={"X-Api-Key": self._settings.api_key})
        except httpx.HTTPError as exc:
            logger.warning("eSIM: сервис заказов недоступен (%s)", type(exc).__name__)
            return None
        if response.status_code != 200:
            logger.warning("eSIM: сервис заказов ответил HTTP %s на %s", response.status_code, path.split("/")[2])
            return None
        try:
            return response.json()
        except ValueError:
            return None

    async def action(self, *, user_id: int, chat_id: int, username: str | None, action: str) -> dict | None:
        data = await self._post("/v1/ui/action", {"user_id": user_id, "chat_id": chat_id,
                                                   "username": username, "action": action[:64]})
        return data if isinstance(data, dict) and isinstance(data.get("text"), str) else None

    async def claim(self, limit: int = 10) -> list[dict]:
        data = await self._post("/v1/deliveries/claim", {"limit": limit})
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    async def ack(self, delivery_id: int) -> None:
        await self._post(f"/v1/deliveries/{int(delivery_id)}/ack", {})

    async def fail(self, delivery_id: int, error: str, *, permanent: bool = False) -> None:
        await self._post(f"/v1/deliveries/{int(delivery_id)}/fail", {"error": error[:200], "permanent": permanent})

    async def aclose(self) -> None:
        await self._http.aclose()


def inline_buttons(rows: Any) -> list[list[Button]] | None:
    """[[{"text","data"}]] или [[[text, data]]] -> Telethon inline-кнопки (только esim:-данные)."""
    result = []
    for row in rows or []:
        line = []
        for item in row:
            text, data = (item.get("text"), item.get("data")) if isinstance(item, dict) else (item[0], item[1])
            if isinstance(text, str) and isinstance(data, str) and data.startswith("esim:") and len(data.encode()) <= 64:
                line.append(Button.inline(text, data.encode()))
        if line:
            result.append(line)
    return result or None


class EsimShop:
    def __init__(self, settings: EsimShopSettings, client: EsimOrdersClient, *,
                 main_menu: Callable[[bool], Any], main_menu_text: str,
                 reset_conversation: Callable[[int], None] | None = None) -> None:
        self.settings = settings
        self.client = client
        self._main_menu = main_menu
        self._main_menu_text = main_menu_text
        self._reset = reset_conversation

    @property
    def label(self) -> str:
        return self.settings.label

    def wants_message(self, text: str | None) -> bool:
        text = (text or "").strip()
        return text == self.settings.label or text.startswith(START_PREFIX)

    async def handle_message(self, event, *, is_trusted: bool) -> bool:
        """Пункт меню «📶 …» или /start esim_<код>. False — сообщение не наше."""
        text = (event.raw_text or "").strip()
        if not self.wants_message(text):
            return False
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
        data = event.data.decode("utf-8", "replace") if isinstance(event.data, bytes) else str(event.data)
        screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id,
                                          username=await _username(event), action=data)
        try:
            await event.answer((screen or {}).get("toast") or "")
        except Exception:  # noqa: BLE001 - устаревший callback и т.п.
            pass
        await self._show(event, screen, is_trusted=is_trusted, edit=True)

    async def _show(self, event, screen: dict | None, *, is_trusted: bool, edit: bool) -> None:
        if screen is None:
            await event.respond(UNAVAILABLE_TEXT, buttons=self._main_menu(is_trusted))
            return
        if screen.get("main_menu"):
            await event.respond(self._main_menu_text, buttons=self._main_menu(is_trusted))
            return
        buttons = inline_buttons(screen.get("buttons"))
        if edit:
            try:
                await event.edit(screen["text"], parse_mode="html", buttons=buttons, link_preview=False)
                return
            except Exception as exc:  # noqa: BLE001 - «message not modified», сообщение с фото и т.п.
                if type(exc).__name__ == "MessageNotModifiedError":
                    return
        await event.respond(screen["text"], parse_mode="html", buttons=buttons, link_preview=False)

    # --- outbox ---------------------------------------------------------------------------------

    async def deliver_pending(self, telegram) -> int:
        """Одна выборка outbox: отправить своим токеном, подтвердить или вернуть с ошибкой."""
        sent = 0
        for item in await self.client.claim():
            delivery_id = item.get("delivery_id")
            try:
                chat_id = int(item["chat_id"])
                if item.get("kind") == "install" and item.get("photo_b64"):
                    photo = io.BytesIO(base64.b64decode(item["photo_b64"]))
                    photo.name = "esim-install-qr.png"
                    await telegram.send_file(chat_id, photo, caption=item.get("caption") or None)
                await telegram.send_message(chat_id, item.get("text") or "", parse_mode="html",
                                            buttons=inline_buttons(item.get("buttons")), link_preview=False)
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                logger.warning("eSIM: доставка %s не отправлена (%s)", delivery_id, name)
                await self.client.fail(delivery_id, name, permanent=name in _PERMANENT_ERRORS)
                continue
            await self.client.ack(delivery_id)
            logger.info("eSIM: доставка %s отправлена (%s)", delivery_id, item.get("kind"))
            sent += 1
        return sent

    async def aclose(self) -> None:
        await self.client.aclose()


async def _username(event) -> str | None:
    try:
        sender = await event.get_sender()
    except Exception:  # noqa: BLE001
        return None
    return getattr(sender, "username", None) if sender is not None else None


def build_esim_shop(bot_code: str, env, *, main_menu: Callable[[bool], Any], main_menu_text: str,
                    reset_conversation: Callable[[int], None] | None = None,
                    http: httpx.AsyncClient | None = None) -> EsimShop | None:
    """None — раздел выключен: вызывающий код ничего не меняет в меню и обработчиках."""
    settings = load_esim_shop_settings(bot_code, env)
    if settings is None:
        return None
    return EsimShop(settings, EsimOrdersClient(settings, http), main_menu=main_menu,
                    main_menu_text=main_menu_text, reset_conversation=reset_conversation)


async def run_esim_delivery_poller(shop: EsimShop | None, telegram, *, stop: asyncio.Event | None = None) -> None:
    """Фоновая доставка. Никогда не завершается ошибкой: падение здесь не должно останавливать бота."""
    if shop is None:
        return
    interval = shop.settings.poll_interval_seconds
    while stop is None or not stop.is_set():
        try:
            sent = await shop.deliver_pending(telegram)
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM: проход доставки не удался (%s)", type(exc).__name__)
            sent = 0
        await asyncio.sleep(0.2 if sent else interval)
