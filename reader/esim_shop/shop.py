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

Сервис недоступен — в журнал только переходы («недоступен» / «снова доступен, N неудачных запросов»),
опрос outbox реже (30–60 с). Доставка outbox не повторяет уже отправленные части (фото QR, тексты) при
повторе той же доставки. Незаписанные оплаты Stars повторяются и при выключенном разделе/Stars
(build_stars_recovery).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
from telethon import events
from telethon.tl import types

from reader.esim_shop.config import EsimShopSettings, load_esim_shop_settings, load_orders_connection
from reader.esim_shop.logfilter import install_esim_log_redaction
from reader.esim_shop.render import caption_parts, decode_photo, inline_buttons, split_html
from reader.esim_shop.stars import (
    BACKFILL_INTERVAL_SECONDS,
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
BUSY_TOAST = "Подождите…"
START_PREFIX = "/start esim_"
INPUT_TTL_SECONDS = 3600.0        # сколько ждём ответ текстом: e-mail для чека (как срок счёта), вопрос в «Помощи»
REPLY_TTL_SECONDS = 24 * 3600.0   # ответ на сообщение оператора eSIM: клиент может увидеть его не сразу
_BARE_EMAIL = re.compile(r"[^\s@]+@[^\s@]+")
# Номер авто целиком, а не «похоже на номер»: «iPhone 14» — это ответ в «Помощи» eSIM. Буквы — после _PLATE_LETTERS.
_PLATE = re.compile(
    r"[A-Z]\d{3}[A-Z]{2}\d{2,3}"                       # Россия
    r"|[A-Z]{2}\d{3}[A-Z]{2}|[A-Z]{3}\d{3}"            # Грузия
    r"|\d{2}[A-Z]{1,3}\d{2,5}|\d{3}[A-Z]{2,3}\d{2,3}"  # Турция, Армения, Азербайджан, Казахстан
    r"|\d{4}[A-Z]{2}\d{1,3}|[A-Z]{2}\d{4}[A-Z]{2}"      # Беларусь, Украина
    r"|\d{2}(?:KG|[A-Z])?\d{3}[A-Z]{2,3}"              # Киргизия, Узбекистан
    r"|[A-Z]{2}\d{5,7}")                               # прицепы и такси
_PLATE_LETTERS = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX", " -")
STARS_COMMANDS = {"/paysupport": "paysupport", "/terms": "terms"}
CONFIG_TTL_SECONDS = 55.0       # контракт: кэш не дольше 60 с
HIDDEN_TTL_SECONDS = 60.0
_PERMANENT_ERRORS = ("UserIsBlockedError", "InputUserDeactivatedError", "PeerIdInvalidError",
                     "ChatWriteForbiddenError", "UserDeactivatedError", "UserDeactivatedBanError")
_OPEN_STAGES = frozenset({"demo", "public"})
_DOWN_STATUSES = frozenset({502, 503, 504})      # как сетевая ошибка: сервис (или прокси) не отвечает
_REPEAT_LOG_SECONDS = 600.0                      # одинаковый неожиданный ответ — не чаще раза в 10 мин
_STILL_DOWN_LOG_SECONDS = 3600.0
DOWN_POLL_SECONDS = (30.0, 60.0)                 # опрос outbox, пока сервис недоступен
_SENT_PARTS_TTL_SECONDS = 24 * 3600.0
_SENT_PARTS_MAX = 5000

__all__ = ["BUSY_TOAST", "EsimOrdersClient", "EsimShop", "HIDDEN_TEXT", "NOT_AVAILABLE_TOAST", "START_PREFIX",
           "StarsRecovery", "UNAVAILABLE_TEXT", "build_esim_shop", "build_stars_recovery", "inline_buttons",
           "run_esim_delivery_poller", "run_stars_recovery"]


class EsimOrdersClient:
    """HTTP-клиент сервиса заказов (127.0.0.1). Возвращает None/[]/(0, None) вместо исключений."""

    def __init__(self, settings: EsimShopSettings, http: httpx.AsyncClient | None = None,
                 features: tuple[str, ...] = (), clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=settings.timeout_seconds, trust_env=False)
        self.features = list(features)
        self.unauthorized = False          # последний ответ — 401 (неверный ключ бота)
        self.down = False                  # сервис не отвечает (сеть, таймаут, 502–504)
        self.failures = 0                  # неудачных запросов за текущий сбой
        self._clock = clock
        self._down_since = 0.0
        self._down_logged_at = 0.0
        self._logged: dict[tuple[str, int], tuple[float, int]] = {}

    def __repr__(self) -> str:
        return f"EsimOrdersClient({self._settings.orders_url!r})"

    def _failed(self, reason: str) -> None:
        """Только переходы в журнал: первый сбой, раз в час «всё ещё», восстановление (в _recovered)."""
        now = self._clock()
        self.failures += 1
        if not self.down:
            self.down = True
            self._down_since = self._down_logged_at = now
            logger.warning("eSIM: сервис заказов недоступен (%s) — до восстановления сбои не пишутся, "
                           "опрос реже", reason)
        elif now - self._down_logged_at >= _STILL_DOWN_LOG_SECONDS:
            self._down_logged_at = now
            logger.warning("eSIM: сервис заказов всё ещё недоступен (%s мин, неудачных запросов: %s)",
                           int((now - self._down_since) // 60), self.failures)

    def _recovered(self) -> None:
        if self.down:
            logger.info("eSIM: сервис заказов снова доступен (сбой %s с, неудачных запросов: %s)",
                        int(self._clock() - self._down_since), self.failures)
        self.down = False
        self.failures = 0

    def _note(self, status: int, path: str, quiet: tuple[int, ...] = ()) -> None:
        if status in _DOWN_STATUSES:
            self._failed(f"HTTP {status}")
            return
        self._recovered()
        if status == 401 and not self.unauthorized:
            logger.warning("eSIM: сервис заказов отклонил ключ бота (HTTP 401) — раздел скрыт до исправления ключа")
        if status in (200, 401):
            self.unauthorized = status == 401
        elif status not in quiet:
            where = "/".join(path.split("/")[:3])
            now = self._clock()
            last, suppressed = self._logged.get((where, status), (None, 0))
            if last is not None and now - last < _REPEAT_LOG_SECONDS:
                self._logged[(where, status)] = (last, suppressed + 1)
                return
            self._logged[(where, status)] = (now, 0)
            logger.warning("eSIM: сервис заказов ответил HTTP %s на %s%s", status, where,
                           f" (ещё {suppressed} таких ответов не записаны)" if suppressed else "")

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
            self._failed(type(exc).__name__)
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

    async def action(self, *, user_id: int, chat_id: int, username: str | None, action: str,
                     text: str | None = None) -> dict | None:
        data = await self._post("/v1/ui/action", {"user_id": user_id, "chat_id": chat_id, "username": username,
                                                   "action": action[:64], "features": self.features,
                                                   **({"text": text[:256]} if text is not None else {})})
        return data if isinstance(data, dict) and isinstance(data.get("text"), str) else None

    async def config(self) -> tuple[int, Any]:
        # 404/405 — сервис контракта v1 (демо): этапа нет, решает настройка бота; без предупреждений.
        return await self.request("/v1/ui/config", method="GET", quiet=(404, 405))

    async def claim(self, limit: int = 10) -> list[dict]:
        data = await self._post("/v1/deliveries/claim", {"limit": limit, "features": self.features})
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    async def ack(self, delivery_id: int) -> bool:
        status, data = await self.request(f"/v1/deliveries/{int(delivery_id)}/ack", {})
        return status == 200 and isinstance(data, dict) and data.get("ok") is True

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


def _awaited(item: dict) -> tuple[str, str] | None:
    """Поле `input` экрана или доставки: (вид, действие сервиса), если оно по контракту."""
    answer = item.get("input")
    kind, action = (answer.get("kind"), answer.get("action")) if isinstance(answer, dict) else (None, None)
    ours = kind in ("email", "text") and isinstance(action, str) and action.startswith("esim:em:") and len(action) <= 64
    return (kind, action) if ours else None


def _is_for_fines(text: str) -> bool:
    """Кнопка меню (все начинаются со значка) или номер авто: это логике штрафов, даже если раздел ждёт вопрос."""
    return ord(text[0]) >= 0x2190 or text[0] == "ℹ" or \
        _PLATE.fullmatch(text.upper().translate(_PLATE_LETTERS)) is not None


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
        self._input: dict[int, tuple[str, str, float]] = {}   # ждём ответ текстом: вид, действие и срок
        self._busy: set[int] = set()                          # пользователи с esim:-кнопкой в работе
        # (delivery_id, отпечаток содержимого) -> (отправлено частей, когда): повтор доставки не дублирует QR
        self._sent_parts: dict[tuple[int, str], tuple[int, float]] = {}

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
        """Только для допущенных: пункт меню, /start esim_<код>, ответ текстом, пока раздел его ждёт (e-mail
        для чека, вопрос в «Помощи»), при Stars — /paysupport и /terms. Остальной текст — логике штрафов."""
        if not self.allows(user_id):
            return False
        text = (text or "").strip()
        if text == self.settings.label or text.startswith(START_PREFIX):
            return True
        if self._input_action(text, user_id) is not None:
            return True
        if self.stars is not None and _command(text) in STARS_COMMANDS:
            return True
        self.stop_waiting_question(user_id)
        return False

    def _input_action(self, text: str, user_id: int | None) -> str | None:
        """Действие сервиса, если этот текст — ожидаемый ответ. E-mail для чека — только текст с «@», вопрос в
        «Помощи» — любой, кроме номера авто; команды и кнопки меню всегда идут в логику штрафов."""
        item = self._input.get(int(user_id)) if user_id else None
        if item is None or not text or text.startswith(("/", "@")):
            return None
        kind, action, until = item
        if until <= self._clock():
            self._input.pop(int(user_id), None)
            return None
        ours = not _is_for_fines(text) if kind == "text" else "@" in text and len(text) <= 256
        return action if ours else None

    def stop_waiting_question(self, user_id: int | None) -> None:
        """Клиент занялся штрафами или пишет оператору: следующий его текст (имя, номер) — не вопрос по eSIM.
        Ожидание e-mail для чека остаётся: его узнаём по «@»."""
        if user_id and self._input.get(int(user_id), ("",))[0] == "text":
            self._input.pop(int(user_id), None)

    def _awaited_email(self, text: str, user_id: int | None) -> bool:
        """Раздел ждёт e-mail, и сообщение — только адрес. Фраза с адресом внутри остаётся оператору."""
        return self._input_action(text, user_id) is not None and self._input[int(user_id)][0] == "email" \
            and _BARE_EMAIL.fullmatch(text) is not None

    def _remember_input(self, user_id: int, screen: dict | None) -> None:
        """Последний экран раздела решает, ждём ли мы текст: `input` есть — ждём, нет — уже нет."""
        if screen is None:
            return                                     # сбой сервиса: ожидание остаётся, клиент повторит
        answer = _awaited(screen)
        if answer is not None:
            self._input[int(user_id)] = (*answer, self._clock() + INPUT_TTL_SECONDS)
        else:
            self._input.pop(int(user_id), None)

    def _remember_reply(self, user_id: int, item: dict) -> None:
        """Доставлено сообщение оператора eSIM: следующий обычный текст клиента — ответ на него."""
        answer = _awaited(item)
        if answer is not None and answer[0] == "text" and self._input.get(user_id, ("",))[0] != "email":
            self._input[user_id] = (*answer, self._clock() + REPLY_TTL_SECONDS)

    # --- сообщения и кнопки -------------------------------------------------------------------

    async def handle_message(self, event, *, is_trusted: bool) -> bool:
        """Пункт меню «📶 …», /start esim_<код>, /paysupport, /terms. False — сообщение не наше."""
        text = (event.raw_text or "").strip()
        if not self.wants_message(text, event.sender_id):
            return False
        answer_to = self._input_action(text, event.sender_id)
        if answer_to is not None:
            uid = int(event.sender_id)
            if uid in self._busy:
                return True                            # предыдущий ответ ещё в работе: второй счёт не нужен
            self._busy.add(uid)
            try:
                screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id,
                                                  username=await _username(event), action=answer_to, text=text)
                self._remember_input(uid, screen)
                await self._show(event, screen, is_trusted=is_trusted, edit=False)
            finally:
                self._busy.discard(uid)
            return True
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
        self._remember_input(event.sender_id, screen)
        await self._show(event, screen, is_trusted=is_trusted, edit=False)
        return True

    async def handle_claim_during_support(self, event, support, *, is_trusted: bool) -> bool:
        """При открытом диалоге с оператором в раздел, а не в группу менеджеров, идут /start esim_<код>
        (одноразовый код не должен туда уйти) и e-mail для чека, которого раздел сейчас ждёт (иначе адрес
        увидят в группе, а счёт не создастся). Диалог остаётся открытым."""
        text = (getattr(event, "raw_text", None) or "").strip()
        if not self.allows(event.sender_id) or support is None:
            return False
        if not text.startswith(START_PREFIX) and not self._awaited_email(text, event.sender_id):
            return False
        try:
            if support.open_dialog(event.sender_id) is None:
                return False
        except Exception:  # noqa: BLE001 - пусть решает обычный путь
            return False
        return await self.handle_message(event, is_trusted=is_trusted)

    @staticmethod
    def support_forward_text(text: str) -> str:
        """Что переслать менеджерам вместо текста клиента: /start esim_<код> — просто /start."""
        return "/start" if (text or "").strip().startswith(START_PREFIX) else text

    async def handle_callback(self, event, *, is_trusted: bool) -> None:
        if not self.allows(event.sender_id):
            # Кнопка из чужого/старого сообщения или подделка: без сервиса и без смены состояния.
            logger.info("eSIM: кнопка раздела от недопущенного пользователя %s погашена", event.sender_id)
            try:
                await event.answer(NOT_AVAILABLE_TOAST)
            except Exception:  # noqa: BLE001
                pass
            return
        uid = int(event.sender_id)
        if uid in self._busy:
            # Двойное нажатие («✅ Подтвердить» дважды): одна кнопка пользователя за раз — второй счёт не выйдет.
            try:
                await event.answer(BUSY_TOAST)
            except Exception:  # noqa: BLE001
                pass
            return
        self._busy.add(uid)
        try:
            data = event.data.decode("utf-8", "replace") if isinstance(event.data, bytes) else str(event.data)
            screen = await self.client.action(user_id=event.sender_id, chat_id=event.chat_id,
                                              username=await _username(event), action=data)
            self._remember_input(uid, screen)
            try:
                await event.answer((screen or {}).get("toast") or "")
            except Exception:  # noqa: BLE001 - устаревший callback и т.п.
                pass
            await self._show(event, screen, is_trusted=is_trusted, edit=True)
        finally:
            self._busy.discard(uid)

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

    async def _render(self, out, item: dict, *, delivery_key: tuple[int, str] | None = None) -> None:
        """Фото (+подпись) -> текст частями (кнопки на последней) -> счёт Stars (если есть и включены).
        delivery_key (outbox): уже отправленные части этой доставки при её повторе не отправляются снова."""
        photo = decode_photo(item.get("photo_b64"))
        caption, long_caption = caption_parts(item.get("caption"))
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
        parts: list[tuple[str, Any, Any]] = [("photo", photo, caption)] if photo is not None else []
        parts += [("text", chunk, buttons if index == len(chunks) - 1 else None) for index, chunk in enumerate(chunks)]
        if invoice is not None:
            parts.append(("invoice", invoice, None))
        start = self._sent_parts.get(delivery_key, (0, 0.0))[0] if delivery_key is not None else 0
        for index in range(start, len(parts)):
            kind, value, extra = parts[index]
            if kind == "photo":
                await out.photo(value, extra)
            elif kind == "text":
                await _send_text(out, value, extra)
            else:
                await self.stars.send_invoice(out.telegram, out.chat_id, value)
            if delivery_key is not None:
                self._sent_parts[delivery_key] = (index + 1, self._clock())

    # --- outbox ---------------------------------------------------------------------------------

    async def deliver_pending(self, telegram) -> int:
        """Одна выборка outbox: отправить своим токеном, подтвердить или вернуть с ошибкой."""
        sent = 0
        self._prune_sent_parts()
        for item in await self.client.claim():
            if not isinstance(item, dict):
                logger.warning("eSIM: пропущен элемент outbox без формата доставки")
                continue
            try:
                delivery_id = int(item.get("delivery_id"))
            except (TypeError, ValueError):
                # Без номера доставку нельзя ни подтвердить, ни вернуть: пропуск, остальные идут дальше.
                logger.warning("eSIM: пропущена доставка без корректного номера")
                continue
            kind = item.get("kind")
            try:
                chat_id = int(item["chat_id"])
            except (KeyError, TypeError, ValueError):
                logger.warning("eSIM: доставка %s без корректного chat_id, без повтора", delivery_id)
                await self.client.fail(delivery_id, "bad_chat_id", permanent=True)
                continue
            if kind != "stars_refund" and not self.settings.allows(chat_id):
                # Пока раздел открыт не всем, бот не пишет тем, кого нет в списке, — даже по очереди сервиса.
                logger.warning("eSIM: доставка %s адресована пользователю вне списка допуска — не отправлена",
                               delivery_id)
                await self.client.fail(delivery_id, "not_allowed", permanent=True)
                continue
            try:
                if kind == "stars_refund":
                    await self._refund(telegram, chat_id, item)
                else:
                    await self._render(_ChatOut(telegram, chat_id), item, delivery_key=_delivery_key(item))
                    self._remember_reply(chat_id, item)
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                refund_error = kind == "stars_refund"
                # Telegram 400 (неверная разметка/кнопка/фото и т.п.) повтор не исправит.
                permanent = name in _PERMANENT_ERRORS or isinstance(exc, StarsDisabledError) or (
                    StarsPayments.refund_error_is_permanent(exc) if refund_error else _bad_request(exc))
                # Контракт: error — имя исключения; у возврата добавляется код Telegram (CHARGE_ID_INVALID…).
                detail = getattr(exc, "message", None) if refund_error else None
                error = f"{name}:{detail}" if isinstance(detail, str) and detail else name
                logger.warning("eSIM: доставка %s не отправлена (%s%s)", delivery_id, name,
                               ", без повтора" if permanent else "")
                await self.client.fail(delivery_id, error, permanent=permanent)
                continue
            if await self.client.ack(delivery_id):
                logger.info("eSIM: доставка %s отправлена (%s)", delivery_id, kind)
            else:
                # Отправленное запомнено: если сервис выдаст доставку снова, бот только подтвердит её.
                logger.warning("eSIM: доставка %s отправлена, но сервис не принял подтверждение", delivery_id)
            sent += 1
        return sent

    def _prune_sent_parts(self) -> None:
        if not self._sent_parts:
            return
        cutoff = self._clock() - _SENT_PARTS_TTL_SECONDS
        for key in [k for k, (_n, at) in self._sent_parts.items() if at < cutoff]:
            del self._sent_parts[key]
        while len(self._sent_parts) > _SENT_PARTS_MAX:
            del self._sent_parts[next(iter(self._sent_parts))]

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


def _delivery_key(item: dict) -> tuple[int, str] | None:
    """id доставки + отпечаток содержимого: после сброса базы сервиса тот же id с другим содержимым —
    это другая доставка (её части отправляются)."""
    delivery_id = item.get("delivery_id")
    if not isinstance(delivery_id, int) or isinstance(delivery_id, bool):
        return None
    content = {k: item.get(k) for k in ("chat_id", "kind", "text", "caption", "photo_b64", "buttons", "invoice")}
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    return delivery_id, digest[:32]


def _bad_request(exc: BaseException) -> bool:
    return getattr(exc, "code", None) == 400


async def _send_text(out, text: str, buttons) -> None:
    """Текст с кнопками; Telegram 400 из-за кнопок (неверная ссылка и т.п.) — тот же текст без кнопок."""
    try:
        await out.text(text, buttons)
    except Exception as exc:  # noqa: BLE001
        if buttons is None or not _bad_request(exc):
            raise
        logger.warning("eSIM: Telegram не принял сообщение с кнопками (%s) — отправляю без кнопок",
                       type(exc).__name__)
        await out.text(text, None)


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
    Никогда не бросает: сбой сборки раздела не останавливает бота штрафов.

    main_menu(is_trusted, user_id) — главное меню бота для этого пользователя (с кнопкой раздела,
    только если он допущен)."""
    try:
        return _build_esim_shop(bot_code, env, main_menu=main_menu, main_menu_text=main_menu_text,
                                reset_conversation=reset_conversation, http=http,
                                stars_spool_path=stars_spool_path, stars_backend=stars_backend)
    except Exception as exc:  # noqa: BLE001
        logger.error("eSIM: раздел не собран (%s) — бот работает без раздела eSIM", type(exc).__name__)
        return None


def _build_esim_shop(bot_code, env, *, main_menu, main_menu_text, reset_conversation, http, stars_spool_path,
                     stars_backend) -> EsimShop | None:
    settings = load_esim_shop_settings(bot_code, env)
    if settings is None:
        return None
    install_esim_log_redaction()
    features = ("url_buttons", "text_input", "free_text") + (("stars",) if settings.stars_enabled else ())
    client = EsimOrdersClient(settings, http, features=features)
    shop = EsimShop(settings, client, main_menu=main_menu, main_menu_text=main_menu_text,
                    reset_conversation=reset_conversation)
    if settings.stars_enabled:
        if stars_spool_path is None:
            logger.warning("eSIM: очередь подтверждений Stars в памяти — после перезапуска повторов не будет")
        try:
            spool = StarsSpool(stars_spool_path if stars_spool_path is not None else ":memory:")
            pending = spool.pending_count()
        except (sqlite3.Error, OSError) as exc:
            # Без очереди на диске оплату звёздами не принимаем: раздел работает, счета Stars не выставляются.
            logger.error("eSIM Stars: очередь подтверждений не открыта (%s) — раздел без оплаты Stars",
                         type(exc).__name__)
            client.features = [f for f in client.features if f != "stars"]
            return shop
        shop.stars = StarsPayments(stars_backend or HttpStarsBackend(client), spool, allows=settings.allows)
        (logger.warning if pending else logger.info)(
            "eSIM Stars: в очереди %s неподтверждённых оплат/возвратов%s", pending, " — повтор в фоне" if pending else "")
    return shop


class StarsRecovery:
    """Повтор незаписанных оплат/возвратов Stars из очереди на диске, когда раздел или Stars выключены
    (или настройка раздела стала неверной): деньги клиента уже списаны — сервис должен их записать."""

    def __init__(self, stars: StarsPayments, client: EsimOrdersClient, *, interval: float = 30.0) -> None:
        self.stars = stars
        self.client = client
        self.interval = interval

    async def aclose(self) -> None:
        try:
            self.stars.close()
        except Exception:  # noqa: BLE001
            pass
        await self.client.aclose()


def build_stars_recovery(bot_code: str, env, *, spool_path: str | Path, shop: EsimShop | None,
                         http: httpx.AsyncClient | None = None,
                         stars_backend: StarsBackend | None = None) -> StarsRecovery | None:
    """None — повторять нечего (файла очереди нет или он пуст) или это уже делает раздел (Stars включены).
    Файл очереди не создаётся. Повтор — если есть незаписанные записи и верны ESIM_ORDERS_URL и ключ бота,
    независимо от флагов раздела и Stars. Никогда не бросает."""
    if shop is not None and shop.stars is not None:
        return None
    try:
        path = Path(spool_path)
        if not path.is_file():
            return None
        spool = StarsSpool(path, create=False)
    except Exception as exc:  # noqa: BLE001
        logger.error("eSIM Stars: очередь подтверждений не открыта (%s) — проверьте её вручную", type(exc).__name__)
        return None
    try:
        pending = spool.pending_count()
        if not pending:
            spool.close()
            return None
        settings = load_orders_connection(bot_code, env)
        if settings is None:
            logger.error("eSIM Stars: в очереди %s неподтверждённых оплат/возвратов, но ESIM_ORDERS_URL или ключ "
                         "бота неверны — отправить сервису нельзя, нужен разбор", pending)
            spool.close()
            return None
        install_esim_log_redaction()
        client = EsimOrdersClient(settings, http, features=("url_buttons", "stars"))
        stars = StarsPayments(stars_backend or HttpStarsBackend(client), spool, allows=lambda _uid: False)
    except Exception as exc:  # noqa: BLE001
        logger.error("eSIM Stars: повтор подтверждений не запущен (%s)", type(exc).__name__)
        try:
            spool.close()
        except Exception:  # noqa: BLE001
            pass
        return None
    logger.warning("eSIM Stars: в очереди %s неподтверждённых оплат/возвратов, а раздел или Stars выключены — "
                   "повторяю отправку сервису, пока он их не запишет", pending)
    return StarsRecovery(stars, client)


async def _pause(seconds: float, stop: asyncio.Event | None) -> None:
    if stop is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except asyncio.TimeoutError:
        pass


async def run_stars_recovery(recovery: StarsRecovery | None, *, stop: asyncio.Event | None = None) -> None:
    """Фон: повтор, пока очередь не опустеет; затем завершается. Никогда не падает."""
    if recovery is None:
        return
    while stop is None or not stop.is_set():
        try:
            await recovery.stars.retry_due()
            if recovery.stars.spool.pending_count() == 0:
                logger.info("eSIM Stars: все оплаты/возвраты из очереди записаны сервисом — повтор остановлен")
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning("eSIM Stars: повтор подтверждений не удался (%s)", type(exc).__name__)
        await _pause(DOWN_POLL_SECONDS[1] if recovery.client.down else recovery.interval, stop)


async def run_esim_delivery_poller(shop: EsimShop | None, telegram, *, stop: asyncio.Event | None = None) -> None:
    """Фон: этап сервиса (раз в минуту), outbox, повтор незаписанных оплат Stars, раз в 10 мин — оплаты Stars,
    пропущенные, пока бот был остановлен. Сервис недоступен — опрос раз в 30–60 с. Никогда не падает."""
    if shop is None:
        return
    interval = shop.settings.poll_interval_seconds
    down_polls = 0
    backfill_at: float | None = None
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
            now = time.monotonic()
            if backfill_at is None or now - backfill_at >= BACKFILL_INTERVAL_SECONDS:
                backfill_at = now
                try:
                    await shop.stars.backfill(telegram)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("eSIM Stars: проверка пропущенных оплат не удалась (%s)", type(exc).__name__)
            try:
                await shop.stars.retry_due()
            except Exception as exc:  # noqa: BLE001
                logger.warning("eSIM Stars: повтор подтверждений не удался (%s)", type(exc).__name__)
        if shop.client.down:
            down_polls += 1
            pause = DOWN_POLL_SECONDS[min(down_polls, len(DOWN_POLL_SECONDS)) - 1]
        else:
            down_polls = 0
            pause = 0.2 if sent else interval
        await _pause(pause, stop)
