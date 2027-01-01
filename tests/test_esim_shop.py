"""«📶 Интернет в Грузии / Турции» (reader/esim_shop) в @ProtocolGEbot / @ProtocolTRbot.

Проверяет:
- флаг выключен — меню, обработчики и тексты в точности как на main; флаг включён, но пользователь
  не допущен (или нет ни списка, ни PUBLIC) — то же самое, подделанные esim:-кнопки гасятся без сервиса;
- допущенный пользователь: пункт меню и esim:-кнопки уходят в сервис заказов, номер авто не нужен;
  кнопка раздела в меню везде, где бот строит главное меню (/start, назад, после диалога с оператором);
- отрисовка всего, что шлёт сервис: URL-кнопки, фото QR с подписью, длинные HTML-тексты, deep link;
- контракт v2 сервиса (esim-reseller docs/esim-live-api.md): features, этап /v1/ui/config, hidden;
- Telegram Stars: счёт XTR, pre_checkout, successful_payment с идемпотентными повторами (и после
  перезапуска), возврат по просьбе сервиса и сообщение о возврате мимо сервиса, /paysupport и /terms;
- сбой сервиса eSIM не ломает штрафы и наоборот; outbox своим токеном с ack/fail;
- в логах нет кодов активации, кодов привязки, payload оплаты, id платежей и ключей;
- доработки после ревью: незаписанные оплаты Stars повторяются бесконечно (и при выключенном
  разделе/Stars), пропущенные во время простоя оплаты находятся по транзакциям Stars, недоступный
  сервис не засыпает журнал, повтор доставки не дублирует QR, код из ссылки не уходит менеджерам,
  двойное нажатие не выставляет второй счёт.
Реальный Telegram, реальные токены и реальный сервис заказов не используются.
"""

import asyncio
import base64
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest
from telethon.tl import functions, types

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from reader.esim_shop import build_esim_shop, load_esim_shop_settings, run_esim_delivery_poller  # noqa: E402
from reader.esim_shop import build_stars_recovery, run_stars_recovery  # noqa: E402
from reader.esim_shop import shop as shop_module  # noqa: E402
from reader.esim_shop import stars as stars_module  # noqa: E402
from reader.esim_shop.config import load_orders_connection, parse_allowed_ids  # noqa: E402
from reader.esim_shop.logfilter import (  # noqa: E402
    EsimPollNoiseFilter,
    EsimRedactFilter,
    install_esim_log_redaction,
    redact,
)
from reader.esim_shop.render import CAPTION_LIMIT, inline_buttons, split_html  # noqa: E402
from reader.esim_shop.shop import BUSY_TOAST, HIDDEN_TEXT, NOT_AVAILABLE_TOAST, UNAVAILABLE_TEXT  # noqa: E402
from reader.esim_shop.stars import (  # noqa: E402
    PAYSUPPORT_TEXT,
    PRECHECKOUT_FORBIDDEN,
    PRECHECKOUT_UNAVAILABLE,
    TERMS_TEXT,
    ConfirmOutcome,
    HttpStarsBackend,
    PrecheckoutDecision,
    StarsInvoice,
    StarsPayments,
    StarsSpool,
)
from reader.protocol_support.telethon_gateway import TelethonSupportGateway  # noqa: E402
from reader.protocol_support.texts import OPERATOR_LABEL  # noqa: E402
from reader.public_bot import keyboards as ge_keyboards  # noqa: E402
from reader.public_bot import texts as ge_texts  # noqa: E402
from reader.public_bot.handlers import register as ge_register  # noqa: E402
from reader.turkey_bot import handlers as tr_handlers  # noqa: E402
from reader.turkey_bot import keyboards as tr_keyboards  # noqa: E402
from reader.turkey_bot import texts as tr_texts  # noqa: E402
from reader.turkey_bot.handlers import register as tr_register  # noqa: E402
from test_public_bot_handlers_check_now_ack import _Fixture as GeFixture  # noqa: E402
from test_public_bot_handlers_check_now_ack import _FakeTelethonClient  # noqa: E402
from test_turkey_bot_handlers_check_callback import _Fixture as TrFixture  # noqa: E402

GE_KEY = "ge-bot-key-0123456789abcdef"
TR_KEY = "tr-bot-key-0123456789abcdef"
USER = 5550001          # допущенный (владелец)
STRANGER = 5550002      # не в списке
ENV_ON = {"GESHTRAFBOT_ESIM_ENABLED": "true", "GESHTRAFBOT_ESIM_API_KEY": GE_KEY,
          "GESHTRAFBOT_ESIM_ALLOWED_IDS": f"{USER}",
          "TURKEYBOT_ESIM_ENABLED": "1", "TURKEYBOT_ESIM_API_KEY": TR_KEY,
          "TURKEYBOT_ESIM_ALLOWED_IDS": f" {USER} , 42"}
ENV_STARS = {**ENV_ON, "GESHTRAFBOT_ESIM_STARS": "1", "TURKEYBOT_ESIM_STARS": "1"}
DEMO_CODE = "LPA:1$demo-smdp.invalid$DEMO-NOT-ACTIVATABLE-ABC123"
CLAIM_CODE = "AbC123xyzSECRET"
PAYLOAD = "order:7f3a-SECRET-PAYLOAD"
CHARGE = "tg-charge-SECRET-0001"
LABEL_GE = "📶 Интернет в Грузии"
LABEL_TR = "📶 Интернет в Турции"


@pytest.fixture(autouse=True)
def _reset_menu_hooks():
    yield
    ge_keyboards.ESIM_MENU_LABEL_FOR = None
    tr_keyboards.ESIM_MENU_LABEL_FOR = None


class RpcError(Exception):
    """Как telethon RPCError: .message — код ошибки Telegram, .code — HTTP-подобный код."""

    def __init__(self, message: str, code: int | None = 400):
        super().__init__(message)
        self.message = message
        self.code = code


class FakeOrders:
    """Сервис заказов на httpx.MockTransport: записывает запросы, отвечает экранами/outbox/Stars."""

    def __init__(self, *, down: bool = False):
        self.down = down
        self.requests: list[tuple[str, dict, dict]] = []
        self.outbox: list[dict] = []
        self.acked: list[int] = []
        self.failed: list[tuple[int, str, bool]] = []
        self.screens: dict[str, dict] = {}
        self.config: dict | None = None          # GET /v1/ui/config; None — 404 (сервис v1)
        self.precheckout = (200, {"ok": True})
        self.payment_replies: list = []
        self.refund_replies: list = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("order service down", request=request)
        body = json.loads(request.content or b"{}")
        self.requests.append((request.url.path, body, dict(request.headers)))
        path = request.url.path
        if path == "/v1/ui/action":
            action = body["action"]
            if action in self.screens:
                return httpx.Response(200, json=self.screens[action])
            if action == "esim:back":
                return httpx.Response(200, json={"text": "Главное меню.", "buttons": [], "main_menu": True})
            return httpx.Response(200, json={"text": f"<b>экран</b> {action}", "toast": "ok",
                                             "buttons": [[{"text": "📱 Мои eSIM", "data": "esim:my"}],
                                                         [{"text": "чужая", "data": "checknow:1"}]],
                                             "main_menu": False})
        if path == "/v1/deliveries/claim":
            items, self.outbox = self.outbox, []
            return httpx.Response(200, json={"items": items})
        if path.endswith("/ack"):
            self.acked.append(int(path.split("/")[3]))
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/fail"):
            self.failed.append((int(path.split("/")[3]), body["error"], body["permanent"]))
            return httpx.Response(200, json={"state": "PENDING"})
        if path == "/v1/ui/config":
            return httpx.Response(200, json=self.config) if self.config is not None else httpx.Response(404)
        if path == "/v1/payments/stars/pre-checkout":
            status, data = self.precheckout
            return httpx.Response(status, json=data)
        for endpoint, replies, default in (
                ("/v1/payments/stars/confirm", self.payment_replies, (200, {"ok": True, "status": "accepted",
                                                                          "ref": "C-9F1C1234"})),
                ("/v1/payments/stars/refunded", self.refund_replies, (200, {"ok": True, "status": "recorded"}))):
            if path == endpoint:
                reply = replies.pop(0) if replies else default
                if reply == "down":
                    raise httpx.ConnectError("order service down", request=request)
                return httpx.Response(reply[0], json=reply[1])
        return httpx.Response(404)

    def actions(self) -> list[str]:
        return [b["action"] for p, b, _ in self.requests if p == "/v1/ui/action"]

    def calls_to(self, path: str) -> list[tuple[dict, dict]]:
        return [(b, h) for p, b, h in self.requests if p == path]


class FakeTelegram:
    """Токен бота: send_message / send_file / сырые запросы (счёт, pre_checkout, возврат) — записываются."""

    def __init__(self, fail_with: Exception | None = None, request_error: Exception | None = None):
        self.sent: list[tuple] = []
        self.requests: list = []
        self.handlers: list = []
        self.fail_with = fail_with
        self.request_error = request_error

    async def send_file(self, chat_id, file, *, caption=None, parse_mode=(), **_):
        if self.fail_with:
            raise self.fail_with
        self.sent.append(("photo", chat_id, file.read()[:8], caption))

    async def send_message(self, chat_id, text, *, parse_mode=None, buttons=None, link_preview=True, **_):
        if self.fail_with:
            raise self.fail_with
        self.sent.append(("text", chat_id, text, buttons))

    async def __call__(self, request):
        if self.request_error is not None:
            raise self.request_error
        self.requests.append(request)
        return True

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))


class FakeMessageEvent:
    def __init__(self, text: str, sender_id: int = USER, telegram: FakeTelegram | None = None):
        self.raw_text = text
        self.text = text
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.is_private = True
        self.client = telegram or FakeTelegram()
        self.calls: list[tuple] = []

    async def get_sender(self):
        return type("Sender", (), {"username": "client_demo", "first_name": "К", "last_name": None})()

    async def respond(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.calls.append(("respond", text, buttons, parse_mode))


class FakeCallbackEvent(FakeMessageEvent):
    def __init__(self, data: bytes, sender_id: int = USER, telegram: FakeTelegram | None = None):
        super().__init__("", sender_id, telegram)
        self.data = data

    async def answer(self, *args, **kwargs):
        self.calls.append(("answer", args, kwargs))

    async def edit(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.calls.append(("edit", text, buttons, parse_mode))


def _labels(rows) -> list[str]:
    # Button.text(..., resize=True) returns a wrapper; the TL button with .text is in .button.
    return [getattr(b, "button", b).text for row in rows or [] for b in row]


def _layout(rows) -> list[list[str]]:
    return [[getattr(b, "button", b).text for b in row] for row in rows]


def _menu_of(calls) -> list[list[str]]:
    """Главное меню (reply-клавиатура со «ℹ️ Справка») из ответов на одно событие."""
    menus = [_layout(c[2]) for c in calls if c[0] == "respond" and c[2]
             and any(getattr(b, "button", b).text in (ge_texts.HELP_LABEL, tr_texts.HELP_LABEL)
                     for row in c[2] for b in row)]
    assert menus, calls
    return menus[-1]


def _shop(bot: str, orders: FakeOrders, resets: list | None = None, env: dict | None = None, **kwargs):
    keyboards = ge_keyboards if bot == "GE" else tr_keyboards
    shop = build_esim_shop(bot, env or ENV_ON,
                           main_menu=lambda trusted, uid: keyboards.main_menu_keyboard(is_trusted=trusted, user_id=uid),
                           main_menu_text="MAIN", http=orders.http,
                           reset_conversation=(resets.append if resets is not None else None), **kwargs)
    keyboards.ESIM_MENU_LABEL_FOR = shop.menu_label_for
    return shop


async def _no_sleep(_seconds):
    return None


def _stars_shop(orders: FakeOrders, tmp_path, *, backend=None, clock=None):
    shop = _shop("GE", orders, env=ENV_STARS, stars_spool_path=tmp_path / "esim_stars_ge.sqlite3",
                 stars_backend=backend)
    shop.stars._sleep = _no_sleep
    if clock is not None:
        shop.stars._clock = clock
    return shop


# ===================================================================================================
# 1. Настройки: по умолчанию выключено, список допущенных, публичный режим, fail closed
# ===================================================================================================


def test_flag_is_off_by_default_and_misconfiguration_disables_only_the_section():
    assert load_esim_shop_settings("GE", {}) is None
    assert load_esim_shop_settings("TR", {"TURKEYBOT_ESIM_ENABLED": "false"}) is None
    assert load_esim_shop_settings("GE", {**ENV_ON, "GESHTRAFBOT_ESIM_API_KEY": "short"}) is None
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_URL": "https://esim.example.com"}) is None
    settings = load_esim_shop_settings("GE", ENV_ON)
    assert settings.label == LABEL_GE and GE_KEY not in repr(settings)
    assert settings.timeout_seconds == 8.0 and settings.stars_enabled is False
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_TIMEOUT_SECONDS": "30"}).timeout_seconds == 30.0
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_TIMEOUT_SECONDS": "999"}).timeout_seconds == 60.0
    assert load_esim_shop_settings("TR", ENV_ON).label == LABEL_TR
    assert build_esim_shop("GE", {}, main_menu=lambda t, u: None, main_menu_text="") is None


def test_allowlist_public_and_fail_closed_rules():
    assert parse_allowed_ids(" 1, 2;3  4 ") == frozenset({1, 2, 3, 4})
    assert parse_allowed_ids("") == frozenset() and parse_allowed_ids(None) == frozenset()
    assert parse_allowed_ids("123,@owner") is None and parse_allowed_ids("-5") is None

    owner_only = load_esim_shop_settings("TR", ENV_ON)
    assert owner_only.allowed_ids == frozenset({USER, 42}) and owner_only.public is False
    assert owner_only.allows(USER) and owner_only.allows(42) and not owner_only.allows(STRANGER)
    assert not owner_only.allows(None) and "2" in owner_only.audience and str(USER) not in owner_only.audience

    base = {k: v for k, v in ENV_ON.items() if not k.endswith("ALLOWED_IDS")}
    # Флаг включён, но нет ни списка, ни PUBLIC — скрыт от всех.
    assert load_esim_shop_settings("GE", base) is None
    assert build_esim_shop("GE", base, main_menu=lambda t, u: None, main_menu_text="") is None
    # Опечатка в списке не открывает раздел всем, даже при PUBLIC=1.
    assert load_esim_shop_settings("GE", {**base, "GESHTRAFBOT_ESIM_ALLOWED_IDS": "@owner",
                                          "GESHTRAFBOT_ESIM_PUBLIC": "1"}) is None
    # Публичный режим — только при пустом списке и явном PUBLIC=1.
    public = load_esim_shop_settings("GE", {**base, "GESHTRAFBOT_ESIM_PUBLIC": "1"})
    assert public.public and public.allows(STRANGER) and public.allows(USER)
    # Список важнее PUBLIC.
    both = load_esim_shop_settings("GE", {**ENV_ON, "GESHTRAFBOT_ESIM_PUBLIC": "1"})
    assert not both.public and not both.allows(STRANGER) and both.allows(USER)
    # Stars — отдельный флаг на бота.
    assert load_esim_shop_settings("GE", ENV_STARS).stars_enabled
    assert not load_esim_shop_settings("GE", {**ENV_ON, "TURKEYBOT_ESIM_STARS": "1"}).stars_enabled


# ===================================================================================================
# 2. Флаг выключен / пользователь не допущен: меню, обработчики и тексты как на main
# ===================================================================================================

# Макеты главного меню на origin/main (9e3d807) — reader/*/keyboards.py::main_menu_keyboard.
GE_MAIN_USER = [[ge_texts.ADD_CAR_LABEL, ge_texts.MY_CARS_LABEL], [ge_texts.CHECK_NOW_LABEL, ge_texts.OSAGO_LABEL],
                [OPERATOR_LABEL, ge_texts.TURKEY_BOT_LINK_LABEL], [ge_texts.HELP_LABEL]]
GE_MAIN_TRUSTED = [[ge_texts.ADD_CAR_LABEL, ge_texts.MY_CARS_LABEL], [ge_texts.CHECK_NOW_LABEL, ge_texts.OSAGO_LABEL],
                   [ge_texts.STATISTICS_LABEL, ge_texts.SEARCH_LABEL], [ge_texts.HELP_LABEL, ge_texts.TURKEY_BOT_LINK_LABEL]]
TR_ADMIN_ROW = [tr_texts.ORPHAN_LINKS_LABEL, tr_texts.ADMIN_LINK_SEARCH_LABEL]
TR_MAIN_USER = [[tr_texts.ADD_CAR_LABEL, tr_texts.MY_CARS_LABEL], [tr_texts.CHECK_NOW_LABEL, tr_texts.OSAGO_TR_LABEL],
                [OPERATOR_LABEL, tr_texts.GEORGIAN_BOT_LINK_LABEL], [tr_texts.HELP_LABEL]]
TR_MAIN_TRUSTED = [[tr_texts.ADD_CAR_LABEL, tr_texts.MY_CARS_LABEL], [tr_texts.CHECK_NOW_LABEL, tr_texts.SEARCH_LABEL],
                   [tr_texts.STATISTICS_LABEL, tr_texts.OSAGO_TR_LABEL],
                   [tr_texts.HELP_LABEL, tr_texts.GEORGIAN_BOT_LINK_LABEL]]


def _menus(user_id):
    return {
        "ge_user": _layout(ge_keyboards.main_menu_keyboard(is_trusted=False, user_id=user_id)),
        "ge_trusted": _layout(ge_keyboards.main_menu_keyboard(is_trusted=True, user_id=user_id)),
        "tr_user": _layout(tr_keyboards.main_menu_keyboard(is_trusted=False, user_id=user_id)),
        "tr_trusted": _layout(tr_keyboards.main_menu_keyboard(is_trusted=True, user_id=user_id)),
        "tr_user_admin": _layout(tr_keyboards.main_menu_keyboard(is_trusted=False, is_admin=True, user_id=user_id)),
        "tr_trusted_admin": _layout(tr_keyboards.main_menu_keyboard(is_trusted=True, is_admin=True, user_id=user_id)),
    }


MAIN_MENUS = {"ge_user": GE_MAIN_USER, "ge_trusted": GE_MAIN_TRUSTED, "tr_user": TR_MAIN_USER,
              "tr_trusted": TR_MAIN_TRUSTED, "tr_user_admin": TR_MAIN_USER + [TR_ADMIN_ROW],
              "tr_trusted_admin": TR_MAIN_TRUSTED + [TR_ADMIN_ROW]}


@pytest.mark.parametrize("user_id", [None, USER, STRANGER])
def test_flag_off_menus_are_exactly_the_main_layouts(user_id):
    assert ge_keyboards.ESIM_MENU_LABEL_FOR is None and tr_keyboards.ESIM_MENU_LABEL_FOR is None
    assert _menus(user_id) == MAIN_MENUS
    # Вызов без user_id (как на main) — тот же результат.
    assert _layout(ge_keyboards.main_menu_keyboard(is_trusted=False)) == GE_MAIN_USER
    assert _layout(tr_keyboards.main_menu_keyboard(is_trusted=True, is_admin=True)) == MAIN_MENUS["tr_trusted_admin"]


def test_flag_on_only_allowed_users_get_the_button_others_see_main_layouts():
    orders = FakeOrders()
    _shop("GE", orders)
    _shop("TR", orders)
    assert _menus(STRANGER) == MAIN_MENUS and _menus(None) == MAIN_MENUS
    mine = _menus(USER)
    assert mine["ge_user"] == GE_MAIN_USER[:-1] + [[ge_texts.HELP_LABEL, LABEL_GE]]
    assert mine["ge_trusted"] == GE_MAIN_TRUSTED + [[LABEL_GE]]
    assert mine["tr_user"] == TR_MAIN_USER[:-1] + [[tr_texts.HELP_LABEL, LABEL_TR]]
    assert mine["tr_trusted_admin"] == TR_MAIN_TRUSTED + [[LABEL_TR], TR_ADMIN_ROW]
    assert mine["tr_user_admin"] == TR_MAIN_USER[:-1] + [[tr_texts.HELP_LABEL, LABEL_TR], TR_ADMIN_ROW]
    assert orders.requests == []                                      # меню строится без сервиса


def test_a_broken_menu_hook_never_breaks_the_main_menu():
    def boom(_uid):
        raise RuntimeError("esim bug")

    ge_keyboards.ESIM_MENU_LABEL_FOR = boom
    tr_keyboards.ESIM_MENU_LABEL_FOR = boom
    assert _menus(USER) == MAIN_MENUS


async def _ge_replies(tmp_path, texts_, *, esim=None, sender=USER):
    tmp_path.mkdir(parents=True, exist_ok=True)
    fx = GeFixture(tmp_path)
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=esim)
        out = []
        for text in texts_:
            event = FakeMessageEvent(text, sender_id=sender)
            await client.message_handler(event)
            out.append([(c[0], c[1], _layout(c[2]) if c[2] else None) for c in event.calls])
        callback = FakeCallbackEvent(b"esim:my", sender_id=sender)
        await client.callback_handler(callback)
        out.append(callback.calls)
        return out
    finally:
        fx.close()


GE_PROBES = [LABEL_GE, f"/start esim_{CLAIM_CODE}", "/start", "/paysupport", "/terms", "ℹ️ Справка"]


async def test_ge_flag_off_and_stranger_get_identical_replies(tmp_path):
    off = await _ge_replies(tmp_path / "off", GE_PROBES)
    orders = FakeOrders()
    stranger = await _ge_replies(tmp_path / "on", GE_PROBES, esim=_stars_shop(orders, tmp_path), sender=STRANGER)
    # Тексты, клавиатуры и шаги — те же, кроме ответа на esim:-кнопку (без флага — «неизвестная кнопка»
    # как на main, у недопущенного — тихая подсказка без сервиса).
    assert off[:-1] == stranger[:-1]
    assert all(reply for reply in off[:-1])                         # every probe got a real reply
    assert off[-1] == [("answer", ("Неизвестная или устаревшая кнопка",), {"alert": True})]
    assert stranger[-1] == [("answer", (NOT_AVAILABLE_TOAST,), {})]
    assert orders.requests == []                                     # недопущенный не дошёл до сервиса
    assert all(LABEL_GE not in [x for row in layout for x in row]
               for reply in off[:-1] for _k, _t, layout in reply if layout)
    assert "экран" not in json.dumps(off, ensure_ascii=False)


async def test_tr_flag_off_and_stranger_get_identical_replies():
    async def replies(esim, sender):
        fx = TrFixture()
        client = _FakeTelethonClient()
        tr_register(client, fx.controller, known_users_repository=None, esim=esim)
        out = []
        for text in [LABEL_TR, f"/start esim_{CLAIM_CODE}", "/start", "/paysupport"]:
            event = FakeMessageEvent(text, sender_id=sender)
            await client.message_handler(event)
            out.append([(c[0], c[1], _layout(c[2]) if c[2] else None) for c in event.calls])
        callback = FakeCallbackEvent(b"esim:my", sender_id=sender)
        await client.callback_handler(callback)
        out.append(callback.calls)
        return out

    off = await replies(None, USER)
    orders = FakeOrders()
    stranger = await replies(_shop("TR", orders, env=ENV_STARS), STRANGER)
    assert off[:-1] == stranger[:-1]
    assert all(reply for reply in off[:-1])                         # every probe got a real reply
    assert off[-1] == [("answer", (tr_handlers.UNKNOWN_BUTTON_TEXT,), {"alert": True})]
    assert stranger[-1] == [("answer", (NOT_AVAILABLE_TOAST,), {})]
    assert orders.requests == []


# ===================================================================================================
# 3. Допущенный пользователь: раздел без номера авто, кнопка меню везде
# ===================================================================================================


async def test_ge_on_menu_label_opens_the_section_without_a_car_number(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()
    resets: list = []
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository,
                    esim=_shop("GE", orders, resets))
        event = FakeMessageEvent(LABEL_GE)
        await client.message_handler(event)
        path, body, headers = orders.requests[0]
        assert path == "/v1/ui/action" and body["action"] == "esim:m" and body["user_id"] == USER
        assert headers["x-api-key"] == GE_KEY
        kind, text, buttons, parse_mode = event.calls[0]
        assert kind == "respond" and parse_mode == "html" and "экран" in text
        assert [b.data for row in buttons for b in row] == [b"esim:my"]   # only esim:-callbacks pass through
        assert resets == [USER]                                         # a pending plate input is dropped

        callback = FakeCallbackEvent(b"esim:p:3_15")
        await client.callback_handler(callback)
        assert orders.requests[-1][1]["action"] == "esim:p:3_15"
        assert [c[0] for c in callback.calls] == ["answer", "edit"]

        back = FakeCallbackEvent(b"esim:back")
        await client.callback_handler(back)
        assert back.calls[-1][1] == "MAIN" and LABEL_GE in _labels(back.calls[-1][2])
    finally:
        fx.close()


async def test_ge_start_menu_has_the_button_only_for_the_allowed_user(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        mine, theirs = FakeMessageEvent("/start"), FakeMessageEvent("/start", sender_id=STRANGER)
        await client.message_handler(mine)
        await client.message_handler(theirs)
        assert _menu_of(mine.calls) == GE_MAIN_USER[:-1] + [[ge_texts.HELP_LABEL, LABEL_GE]]
        assert _menu_of(theirs.calls) == GE_MAIN_USER
        assert orders.requests == []
    finally:
        fx.close()


async def test_ge_start_claim_link_binds_through_the_service(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        await client.message_handler(FakeMessageEvent(f"/start esim_{CLAIM_CODE}"))
        assert orders.actions() == [f"esim:claim:{CLAIM_CODE}"]
        plain = FakeMessageEvent("/start")
        await client.message_handler(plain)                              # ordinary /start unchanged
        assert len(orders.requests) == 1 and plain.calls
    finally:
        fx.close()


async def test_tr_on_label_and_callbacks_reach_the_service_and_menus_follow_the_user():
    fx = TrFixture()
    orders = FakeOrders()
    client = _FakeTelethonClient()
    tr_register(client, fx.controller, known_users_repository=None, esim=_shop("TR", orders))
    await client.message_handler(FakeMessageEvent(LABEL_TR))
    await client.callback_handler(FakeCallbackEvent(b"esim:h:m"))
    assert orders.actions() == ["esim:m", "esim:h:m"]
    assert all(r[2]["x-api-key"] == TR_KEY for r in orders.requests)
    mine, theirs = FakeMessageEvent("/start"), FakeMessageEvent("/start", sender_id=STRANGER)
    await client.message_handler(mine)
    await client.message_handler(theirs)
    assert _menu_of(mine.calls) == TR_MAIN_USER[:-1] + [[tr_texts.HELP_LABEL, LABEL_TR]]
    assert _menu_of(theirs.calls) == TR_MAIN_USER


async def test_tr_reply_with_extra_texts_carries_the_per_user_menu_on_the_last_message():
    orders = FakeOrders()
    _shop("TR", orders)
    reply = tr_handlers.BotReply(text="результат", extra_texts=("🚗 Штрафы Турции 🇹🇷",), show_main_menu=True)
    for sender, expected in ((USER, True), (STRANGER, False)):
        event = FakeMessageEvent("", sender_id=sender)
        await tr_handlers._send_reply(event, reply, is_trusted=False)
        assert event.calls[0][2] is None                               # main text: no keyboard
        assert (LABEL_TR in _labels(event.calls[-1][2])) is expected
    assert tr_handlers._first_message_buttons(
        tr_handlers.BotReply(text="x", show_main_menu=True), is_trusted=False, has_extra=False) is not None


async def test_support_gateway_builds_the_menu_for_the_recipient():
    orders = FakeOrders()
    _shop("GE", orders)
    telegram = FakeTelegram()
    gateway = TelethonSupportGateway(
        telegram, user_main_menu=lambda: ge_keyboards.main_menu_keyboard(is_trusted=False),
        user_main_menu_for=lambda uid: ge_keyboards.main_menu_keyboard(is_trusted=False, user_id=uid))
    await gateway.send_to_user(USER, "Диалог завершён", main_menu=True)
    await gateway.send_to_user(STRANGER, "Диалог завершён", main_menu=True)
    await gateway.send_to_user(USER, "ответ оператора")
    assert LABEL_GE in _labels(telegram.sent[0][3]) and _layout(telegram.sent[1][3]) == GE_MAIN_USER
    assert telegram.sent[2][3] is None
    legacy = TelethonSupportGateway(telegram, user_main_menu=lambda: ge_keyboards.main_menu_keyboard(is_trusted=False))
    await legacy.send_to_user(USER, "как раньше", main_menu=True)
    assert _layout(telegram.sent[3][3]) == GE_MAIN_USER


# ===================================================================================================
# 4. Изоляция сбоев в обе стороны
# ===================================================================================================


async def test_order_service_down_shows_short_notice_and_fines_keep_working(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders(down=True)
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        event = FakeMessageEvent(LABEL_GE)
        await client.message_handler(event)                              # must not raise
        assert event.calls[0][1] == UNAVAILABLE_TEXT and LABEL_GE in _labels(event.calls[0][2])
        callback = FakeCallbackEvent(b"esim:my")
        await client.callback_handler(callback)
        assert callback.calls[-1][1] == UNAVAILABLE_TEXT
        fines = FakeMessageEvent("ℹ️ Справка")
        await client.message_handler(fines)                              # fines path untouched
        assert fines.calls and fines.calls[0][1] != UNAVAILABLE_TEXT
    finally:
        fx.close()


async def test_fines_failure_does_not_block_esim(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()

    async def broken(*_a, **_k):
        raise RuntimeError("police.ge unreachable")

    fx.controller.handle_text = broken                                  # the fines side is down
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        event = FakeMessageEvent(LABEL_GE)
        await client.message_handler(event)
        assert "экран" in event.calls[0][1]
    finally:
        fx.close()


# ===================================================================================================
# 5. Отрисовка: URL-кнопки, фото, длинные тексты
# ===================================================================================================


def test_inline_buttons_accept_esim_callbacks_and_https_links_only():
    rows = inline_buttons([
        [{"text": "💳 Оплатить", "url": "https://pay.example/abc?x=1"}, {"text": "bad", "url": "http://pay.example"}],
        [["🔗 Ссылка", "https://t.me/x"], ["js", "javascript:alert(1)"], ["⬅️ Назад", "esim:back"]],
        [{"text": "fines", "data": "checknow:1"}, {"text": "", "data": "esim:x"}, {"text": "long", "data": "esim:" + "x" * 64}],
        "not-a-row",
    ])
    flat = [getattr(b, "button", b) for row in rows for b in row]
    assert [(b.text, getattr(b, "url", None), getattr(b, "data", None)) for b in flat] == [
        ("💳 Оплатить", "https://pay.example/abc?x=1", None),
        ("🔗 Ссылка", "https://t.me/x", None),
        ("⬅️ Назад", None, b"esim:back"),
    ]
    assert inline_buttons([]) is None and inline_buttons(None) is None


def test_split_html_keeps_short_text_and_balances_tags_in_long_text():
    assert split_html("<b>коротко</b>") == ["<b>коротко</b>"]
    line = "строка &amp; данные 0123456789\n"
    text = "<b>Заголовок</b>\n<i>" + line * 300 + "</i><a href=\"https://x.example\">" + "длинная" * 900 + "</a>"
    chunks = split_html(text, limit=1000)
    import re
    visible = [re.sub(r"<[^<>]+>", "", c) for c in chunks]
    assert len(chunks) > 3 and all(len(v) <= 1000 for v in visible)
    assert "".join(visible) == re.sub(r"<[^<>]+>", "", text)          # nothing lost, nothing duplicated
    for chunk in chunks:
        for tag in ("b", "i", "a"):
            assert chunk.count(f"<{tag}") == chunk.count(f"</{tag}>"), chunk[:80]
    assert any(c.startswith('<a href="https://x.example">') for c in chunks[1:])
    assert all("&amp" not in c[-4:] for c in visible)                  # an entity is never cut in half


async def test_long_screen_is_split_with_buttons_on_the_last_part(tmp_path):
    orders = FakeOrders()
    shop = _shop("GE", orders)
    orders.screens["esim:i"] = {"text": ("📖 Установка\n" + "шаг установки eSIM\n" * 400),
                                "buttons": [[{"text": "⬅️ Назад", "data": "esim:m"}]]}
    callback = FakeCallbackEvent(b"esim:i")
    await shop.handle_callback(callback, is_trusted=False)
    responds = [c for c in callback.calls if c[0] == "respond"]
    assert len(responds) >= 2 and all(len(c[1]) <= 3900 for c in responds)  # not an edit: several messages
    assert all(c[2] is None for c in responds[:-1]) and _labels(responds[-1][2]) == ["⬅️ Назад"]


async def test_screen_with_photo_and_payment_link(tmp_path):
    orders = FakeOrders()
    shop = _shop("GE", orders)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nQR").decode()
    orders.screens["esim:q:1"] = {"text": "Повторная выдача", "photo_b64": png, "caption": "📲 QR для установки",
                                  "buttons": [[{"text": "💳 Оплатить", "url": "https://securepay.example/x"}]]}
    telegram = FakeTelegram()
    callback = FakeCallbackEvent(b"esim:q:1", telegram=telegram)
    await shop.handle_callback(callback, is_trusted=False)
    assert telegram.sent == [("photo", USER, b"\x89PNG\r\n\x1a\n", "📲 QR для установки")]
    respond = [c for c in callback.calls if c[0] == "respond"][0]
    assert respond[1] == "Повторная выдача" and getattr(respond[2][0][0], "url", None) == "https://securepay.example/x"


async def test_outbox_install_is_sent_and_acked_without_logging_the_code(caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    orders.outbox = [_install_item(), {"delivery_id": 8, "chat_id": USER, "kind": "notice", "text": "✅ Оплата",
                                       "buttons": []}]
    telegram = FakeTelegram()
    shop = _shop("GE", orders)
    assert await shop.deliver_pending(telegram) == 2
    assert [s[0] for s in telegram.sent] == ["photo", "text", "text"]
    assert telegram.sent[0][2].startswith(b"\x89PNG") and "ДЕМО" in telegram.sent[0][3]
    assert _labels(telegram.sent[1][3]) == ["🍎 iPhone"]
    assert orders.acked == [7, 8] and orders.failed == []
    assert DEMO_CODE not in caplog.text and "DEMO-NOT-ACTIVATABLE" not in caplog.text


async def test_outbox_long_caption_and_broken_photo_still_reach_the_client():
    orders = FakeOrders()
    long_caption = "📲 " + "подпись & пояснение " * 80
    assert len(long_caption) > CAPTION_LIMIT
    orders.outbox = [{**_install_item(11), "caption": long_caption},
                     {**_install_item(12), "photo_b64": "%%% not base64 %%%"}]
    telegram = FakeTelegram()
    await _shop("GE", orders).deliver_pending(telegram)
    kinds = [(s[0], s[3] if s[0] == "photo" else s[2][:12]) for s in telegram.sent]
    assert kinds[0] == ("photo", None)                                  # photo without the long caption
    assert telegram.sent[1][2].startswith("📲 подпись &amp; пояснение")  # caption as an escaped text message
    assert telegram.sent[3][2].startswith("📲 QR для УСТАНОВКИ")         # broken photo: caption + text only
    assert orders.acked == [11, 12]


async def test_outbox_telegram_errors_are_returned_for_retry_or_marked_permanent():
    class UserIsBlockedError(Exception):
        pass

    orders = FakeOrders()
    orders.outbox = [_install_item(9)]
    await _shop("GE", orders).deliver_pending(FakeTelegram(fail_with=TimeoutError("flood")))
    orders.outbox = [_install_item(10)]
    await _shop("GE", orders).deliver_pending(FakeTelegram(fail_with=UserIsBlockedError()))
    assert orders.failed == [(9, "TimeoutError", False), (10, "UserIsBlockedError", True)] and orders.acked == []


async def test_outbox_to_a_user_outside_the_allowlist_is_not_sent_and_failed_permanently(caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    orders.outbox = [{**_install_item(31), "chat_id": STRANGER},
                     {"delivery_id": 32, "chat_id": STRANGER, "kind": "notice", "text": "✅ Оплата", "buttons": []},
                     _install_item(33)]
    telegram = FakeTelegram()
    assert await _shop("GE", orders).deliver_pending(telegram) == 1
    assert {s[1] for s in telegram.sent} == {USER}
    assert orders.failed == [(31, "not_allowed", True), (32, "not_allowed", True)] and orders.acked == [33]
    assert str(STRANGER) not in caplog.text and DEMO_CODE not in caplog.text


async def test_outbox_malformed_ids_do_not_stop_the_batch():
    orders = FakeOrders()
    orders.outbox = [{**_install_item(), "delivery_id": "not-a-number"},
                     {**_install_item(), "delivery_id": None},
                     "garbage",
                     {**_install_item(34), "chat_id": "abc"},
                     {k: v for k, v in _install_item(35).items() if k != "chat_id"},
                     _install_item(36)]
    telegram = FakeTelegram()
    assert await _shop("GE", orders).deliver_pending(telegram) == 1
    assert {s[1] for s in telegram.sent} == {USER}
    assert orders.failed == [(34, "bad_chat_id", True), (35, "bad_chat_id", True)] and orders.acked == [36]


def test_poll_noise_filter_drops_only_successful_local_poll_lines():
    def rec(msg, level=logging.INFO):
        return logging.LogRecord("httpx", level, __file__, 1, msg, None, None)

    noise = EsimPollNoiseFilter()
    for line in ('HTTP Request: POST http://127.0.0.1:18090/v1/deliveries/claim "HTTP/1.1 200 OK"',
                 'HTTP Request: GET http://127.0.0.1:18090/v1/ui/config "HTTP/1.1 200 OK"',
                 'HTTP Request: GET http://localhost:18190/v1/ui/config "HTTP/1.1 200 OK"'):
        assert noise.filter(rec(line)) is False
    for line in ('HTTP Request: POST http://127.0.0.1:18090/v1/deliveries/claim "HTTP/1.1 401 Unauthorized"',
                 'HTTP Request: GET http://127.0.0.1:18090/v1/ui/config "HTTP/1.1 404 Not Found"',
                 'HTTP Request: POST http://127.0.0.1:18090/v1/deliveries/7/ack "HTTP/1.1 200 OK"',
                 'HTTP Request: POST http://127.0.0.1:18090/v1/ui/action "HTTP/1.1 200 OK"',
                 'HTTP Request: POST https://api.example/v1/deliveries/claim "HTTP/1.1 200 OK"',
                 'HTTP Request: GET https://police.example/fines "HTTP/1.1 200 OK"'):
        assert noise.filter(rec(line)) is True
    assert noise.filter(rec('HTTP Request: POST http://127.0.0.1:18090/v1/deliveries/claim "HTTP/1.1 200 OK"',
                            logging.WARNING)) is True
    httpx_logger = logging.getLogger("httpx")
    before = list(httpx_logger.filters)
    try:
        install_esim_log_redaction()
        install_esim_log_redaction()                                     # idempotent
        assert sum(isinstance(f, EsimPollNoiseFilter) for f in httpx_logger.filters) == 1
    finally:
        httpx_logger.filters[:] = before


async def test_poller_is_a_noop_when_off_and_never_raises_when_on(tmp_path):
    await run_esim_delivery_poller(None, FakeTelegram())                 # returns at once
    orders = FakeOrders(down=True)
    shop = _stars_shop(orders, tmp_path)
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(0.05)
        stop.set()

    shop.settings = type(shop.settings)(**{**shop.settings.__dict__, "poll_interval_seconds": 0.01})
    await asyncio.gather(run_esim_delivery_poller(shop, FakeTelegram(), stop=stop), stopper())


def _install_item(delivery_id=7):
    png = b"\x89PNG\r\n\x1a\nDEMO"
    return {"delivery_id": delivery_id, "chat_id": USER, "kind": "install",
            "photo_b64": base64.b64encode(png).decode(), "caption": "📲 QR для УСТАНОВКИ eSIM — ДЕМО",
            "text": f"ДЕМО <code>{DEMO_CODE}</code>", "buttons": [[["🍎 iPhone", "esim:ii"]]]}


# ===================================================================================================
# 6. Контракт v2: features, этап сервиса, hidden
# ===================================================================================================


async def test_requests_declare_bot_features(tmp_path):
    orders = FakeOrders()
    plain = _shop("GE", orders)
    await plain.handle_message(FakeMessageEvent(LABEL_GE), is_trusted=False)
    await plain.deliver_pending(FakeTelegram())
    assert orders.calls_to("/v1/ui/action")[-1][0]["features"] == ["url_buttons", "text_input", "free_text"]
    assert orders.calls_to("/v1/deliveries/claim")[-1][0] == {"limit": 10,
                                                              "features": ["url_buttons", "text_input", "free_text"]}
    stars = _stars_shop(orders, tmp_path)
    await stars.handle_callback(FakeCallbackEvent(b"esim:my"), is_trusted=False)
    assert orders.calls_to("/v1/ui/action")[-1][0]["features"] == ["url_buttons", "text_input", "free_text", "stars"]


async def test_service_stage_narrows_the_bot_allowlist():
    orders = FakeOrders()
    shop = _shop("GE", orders, env={**ENV_ON, "GESHTRAFBOT_ESIM_ALLOWED_IDS": "",
                                    "GESHTRAFBOT_ESIM_PUBLIC": "1"})       # bot: public
    assert shop.allows(USER) and shop.allows(STRANGER)                      # stage unknown (v1): bot rule
    await shop.refresh_config()
    assert shop.service_stage is None and shop.allows(STRANGER)             # 404 — still the bot rule
    now = [0.0]
    shop._clock = lambda: now[0]
    shop._stage_at = None
    orders.config = {"contract": 2, "mode": "live", "stage": "owner_only", "sales_enabled": True,
                     "payment_method": "payment_hub", "allowed_user_ids": [USER]}
    await shop.refresh_config()
    assert shop.allows(USER) and not shop.allows(STRANGER)
    assert LABEL_GE not in _labels(ge_keyboards.main_menu_keyboard(user_id=STRANGER))
    orders.config = {**orders.config, "stage": "closed", "allowed_user_ids": []}
    await shop.refresh_config()                                              # cached (< 60 s)
    assert shop.allows(USER)
    now[0] += 56
    await shop.refresh_config()
    assert not shop.allows(USER) and _layout(ge_keyboards.main_menu_keyboard(user_id=USER)) == GE_MAIN_USER
    orders.config = {**orders.config, "stage": "public", "allowed_user_ids": None}
    now[0] += 56
    await shop.refresh_config()
    assert shop.allows(STRANGER)
    # The bot allowlist stays a hard gate: the service cannot open the section wider than the bot.
    owner_only = _shop("TR", orders)
    await owner_only.refresh_config()
    assert owner_only.allows(USER) and not owner_only.allows(STRANGER)


async def test_wrong_bot_key_hides_the_section():
    orders = FakeOrders()
    shop = _shop("GE", orders)
    orders.screens["esim:m"] = {"text": "x"}
    original = orders._handle

    def unauthorized(request):
        original(request)
        return httpx.Response(401, json={"error": "bad key"})

    orders.http = httpx.AsyncClient(transport=httpx.MockTransport(unauthorized))
    shop.client._http = orders.http
    event = FakeMessageEvent(LABEL_GE)
    await shop.handle_message(event, is_trusted=False)
    assert event.calls[0][1] == UNAVAILABLE_TEXT and not shop.allows(USER)
    assert _layout(event.calls[0][2]) == GE_MAIN_USER                       # the button is gone at once


async def test_hidden_screen_refreshes_the_menu_without_the_button():
    orders = FakeOrders()
    shop = _shop("GE", orders)
    orders.screens["esim:m"] = {"contract": 2, "text": "Раздел пока недоступен.", "hidden": True,
                                "buttons": [[{"text": "⬅️ Назад", "data": "esim:back"}]], "main_menu": False}
    event = FakeMessageEvent(LABEL_GE)
    await shop.handle_message(event, is_trusted=False)
    kind, text, buttons, _ = event.calls[-1]
    assert text == HIDDEN_TEXT and _layout(buttons) == GE_MAIN_USER and not shop.allows(USER)
    assert any(p == "/v1/ui/config" for p, _b, _h in orders.requests)       # stage re-read at once
    callback = FakeCallbackEvent(b"esim:my")
    await shop.handle_callback(callback, is_trusted=False)
    assert callback.calls == [("answer", (NOT_AVAILABLE_TOAST,), {})]
    shop._hidden_until[USER] = 0.0                                            # 60 s later
    assert shop.allows(USER)


# ===================================================================================================
# 7. Telegram Stars (контракт v2, раздел 5)
# ===================================================================================================

INVOICE = {"type": "stars", "checkout_id": "9f1c" * 8, "payload": PAYLOAD, "currency": "XTR", "amount": 539,
           "title": "eSIM 🇬🇪 Грузия · 5 GB", "description": "5 GB на 30 дней. Мобильный интернет в Грузии.",
           "label": "eSIM 5 GB · 30 дней", "expires_at": "2027-01-05T10:00:00+00:00"}


def test_invoice_parsing_and_the_telegram_request_shape():
    assert StarsInvoice.parse({**INVOICE, "currency": "RUB"}) is None
    assert StarsInvoice.parse({**INVOICE, "type": "card"}) is None
    assert StarsInvoice.parse({**INVOICE, "amount": 0}) is None and StarsInvoice.parse({**INVOICE, "amount": "539"}) is None
    assert StarsInvoice.parse({**INVOICE, "amount": True}) is None
    assert StarsInvoice.parse({**INVOICE, "payload": "x" * 129}) is None and StarsInvoice.parse("x") is None
    invoice = StarsInvoice.parse({**INVOICE, "title": "Т" * 50, "label": None, "photo_url": "http://insecure.example/p.jpg"})
    assert len(invoice.title) == 32 and invoice.photo_url is None and invoice.label == invoice.title
    assert PAYLOAD not in repr(invoice)
    assert PAYLOAD not in repr(stars_module.StarsPayment(1, 1, PAYLOAD, "XTR", 1, CHARGE))
    media = StarsPayments.invoice_media(StarsInvoice.parse(INVOICE))
    assert media.invoice.currency == "XTR" and len(media.invoice.prices) == 1
    assert (media.invoice.prices[0].label, media.invoice.prices[0].amount) == ("eSIM 5 GB · 30 дней", 539)
    assert media.provider is None and media.payload == PAYLOAD.encode() and media.title == INVOICE["title"]
    bytes(media)                                                        # serializes as a valid TL object
    bytes(functions.messages.SetBotPrecheckoutResultsRequest(query_id=1, success=True))
    bytes(functions.messages.SetBotPrecheckoutResultsRequest(query_id=1, error="нет"))


async def test_screen_invoice_is_sent_right_after_the_screen_only_with_stars(tmp_path, caplog):
    orders = FakeOrders()
    orders.screens["esim:c:5_30:539"] = {"contract": 2, "text": "Заказ C-9F1C1234: оплатите счёт ниже",
                                         "invoice": INVOICE, "buttons": [[{"text": "⬅️ Назад", "data": "esim:m"}]]}
    telegram = FakeTelegram()
    callback = FakeCallbackEvent(b"esim:c:5_30:539", telegram=telegram)
    await _stars_shop(orders, tmp_path).handle_callback(callback, is_trusted=False)
    assert [c[0] for c in callback.calls] == ["answer", "respond"]     # screen first (not an edit), then the invoice
    request = telegram.requests[0]
    assert isinstance(request, functions.messages.SendMediaRequest) and request.peer == USER
    assert request.media.invoice.currency == "XTR" and request.media.invoice.prices[0].amount == 539

    off = FakeTelegram()
    callback = FakeCallbackEvent(b"esim:c:5_30:539", telegram=off)
    await _shop("GE", orders).handle_callback(callback, is_trusted=False)
    assert off.requests == [] and callback.calls[-1][1].startswith("Заказ C-9F1C1234")
    assert PAYLOAD not in caplog.text


async def test_outbox_refund_is_refused_permanently_without_stars():
    orders = FakeOrders()
    orders.outbox = [{"delivery_id": 22, "chat_id": USER, "kind": "stars_refund", "user_id": USER,
                      "telegram_payment_charge_id": CHARGE}]
    telegram = FakeTelegram()
    await _shop("GE", orders).deliver_pending(telegram)
    assert telegram.requests == [] and orders.acked == []
    assert orders.failed == [(22, "StarsDisabledError:stars_disabled", True)]


def _precheckout(user_id=USER, currency="XTR"):
    return types.UpdateBotPrecheckoutQuery(query_id=777, user_id=user_id, payload=PAYLOAD.encode(),
                                           currency=currency, total_amount=539)


async def test_precheckout_asks_the_service_and_answers(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    telegram = FakeTelegram()
    await shop.stars.answer_precheckout(telegram, _precheckout())
    assert telegram.requests[-1].success is True and telegram.requests[-1].query_id == 777
    body, headers = orders.calls_to("/v1/payments/stars/pre-checkout")[-1]
    assert body == {"user_id": USER, "payload": PAYLOAD, "currency": "XTR", "total_amount": 539}
    assert headers["x-api-key"] == GE_KEY

    orders.precheckout = (200, {"ok": False, "error_message": "Счёт устарел — оформите заказ заново. Деньги не списаны."})
    await shop.stars.answer_precheckout(telegram, _precheckout())
    assert telegram.requests[-1].success is None
    assert telegram.requests[-1].error == "Счёт устарел — оформите заказ заново. Деньги не списаны."

    orders.precheckout = (500, {})
    await shop.stars.answer_precheckout(telegram, _precheckout())
    assert telegram.requests[-1].error == PRECHECKOUT_UNAVAILABLE
    assert PRECHECKOUT_UNAVAILABLE == "Сервис временно недоступен, деньги не списаны. Попробуйте позже."

    calls = len(orders.requests)
    await shop.stars.answer_precheckout(telegram, _precheckout(user_id=STRANGER))      # forwarded invoice
    await shop.stars.answer_precheckout(telegram, _precheckout(currency="USD"))
    assert [r.error for r in telegram.requests[-2:]] == [PRECHECKOUT_FORBIDDEN] * 2 and len(orders.requests) == calls
    assert PAYLOAD not in caplog.text


async def test_precheckout_answers_in_time_when_the_service_hangs_or_breaks(tmp_path, monkeypatch):
    class Hanging:
        async def precheckout(self, query):
            await asyncio.sleep(30)

    class Broken:
        async def precheckout(self, query):
            raise RuntimeError("adapter bug")

    class Garbage:
        async def precheckout(self, query):
            return {"ok": True}

    monkeypatch.setattr(stars_module, "PRECHECKOUT_DEADLINE_SECONDS", 0.05)
    for name, backend in (("hang", Hanging()), ("broken", Broken()), ("garbage", Garbage())):
        (tmp_path / name).mkdir()
        shop = _stars_shop(FakeOrders(), tmp_path / name, backend=backend)
        telegram = FakeTelegram()
        await asyncio.wait_for(shop.stars.answer_precheckout(telegram, _precheckout()), 2)
        assert telegram.requests[-1].error == PRECHECKOUT_UNAVAILABLE
    shop = _stars_shop(FakeOrders(), tmp_path)
    await shop.stars.answer_precheckout(FakeTelegram(request_error=RpcError("QUERY_ID_INVALID")), _precheckout())


def _payment_update(charge=CHARGE, user_id=USER, currency="XTR"):
    action = types.MessageActionPaymentSentMe(currency=currency, total_amount=539, payload=PAYLOAD.encode(),
                                              charge=types.PaymentCharge(id=charge, provider_charge_id=""))
    message = types.MessageService(id=10, peer_id=types.PeerUser(user_id), date=None, action=action,
                                   from_id=types.PeerUser(user_id))
    return types.UpdateNewMessage(message=message, pts=1, pts_count=1)


def _refund_update(charge=CHARGE, user_id=USER):
    action = types.MessageActionPaymentRefunded(peer=types.PeerUser(user_id), currency="XTR", total_amount=539,
                                                charge=types.PaymentCharge(id=charge, provider_charge_id=""))
    message = types.MessageService(id=11, peer_id=types.PeerUser(user_id), date=None, action=action, out=True)
    return types.UpdateNewMessage(message=message, pts=2, pts_count=1)


def test_payment_and_refund_are_read_from_service_messages_only():
    payment = StarsPayments.payment_from_update(_payment_update())
    assert (payment.user_id, payment.chat_id, payment.payload, payment.total_amount, payment.telegram_charge_id) == \
        (USER, USER, PAYLOAD, 539, CHARGE)
    refund = StarsPayments.refund_from_update(_refund_update())
    assert (refund.user_id, refund.telegram_charge_id) == (USER, CHARGE)
    plain = types.UpdateNewMessage(message=types.Message(id=1, peer_id=types.PeerUser(USER), date=None, message="hi"),
                                   pts=1, pts_count=1)
    for update in (plain, object(), _payment_update(currency="RUB")):
        assert StarsPayments.payment_from_update(update) is None and StarsPayments.refund_from_update(update) is None
    assert StarsPayments.refund_from_update(_payment_update()) is None
    assert StarsPayments.payment_from_update(_refund_update()) is None


async def test_successful_payment_is_confirmed_once_and_the_bot_writes_nothing(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    payment = StarsPayments.payment_from_update(_payment_update())
    assert await shop.stars.on_payment(payment) == "accepted"
    body, headers = orders.calls_to("/v1/payments/stars/confirm")[-1]
    assert body == {"user_id": USER, "chat_id": USER, "payload": PAYLOAD, "currency": "XTR", "total_amount": 539,
                    "telegram_payment_charge_id": CHARGE, "provider_payment_charge_id": ""}
    assert headers["idempotency-key"] == f"stars:{CHARGE}"
    # Telegram прислал то же обновление ещё раз — второго запроса нет.
    assert await shop.stars.on_payment(payment) == "duplicate_update"
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 1
    assert PAYLOAD not in caplog.text and CHARGE not in caplog.text


async def test_payment_confirmation_retries_survive_a_restart_without_double_effects(tmp_path):
    now = [1000.0]
    orders = FakeOrders()
    orders.payment_replies = ["down", (503, {}), (422, {}), "down"]
    shop = _stars_shop(orders, tmp_path, clock=lambda: now[0])
    payment = StarsPayments.payment_from_update(_payment_update())
    assert await shop.stars.on_payment(payment) == "retry"                # 3 attempts in the handler
    assert shop.stars.spool.pending_count() == 1
    assert await shop.stars.retry_due() == 0                               # backoff not elapsed
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 3
    now[0] += 61                                                           # backoff after 3 attempts: 60 s
    assert await shop.stars.retry_due() == 0                               # 4th attempt: down again
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 4

    # «Перезапуск»: новый процесс, та же очередь на диске, сервис снова отвечает.
    restarted = _stars_shop(orders, tmp_path, clock=lambda: now[0])
    now[0] += 3600
    assert await restarted.stars.retry_due() == 1
    assert restarted.stars.spool.pending_count() == 0 and await restarted.stars.retry_due() == 0
    calls = orders.calls_to("/v1/payments/stars/confirm")
    assert len(calls) == 5 and {h["idempotency-key"] for _b, h in calls} == {f"stars:{CHARGE}"}
    assert {b["telegram_payment_charge_id"] for b, _h in calls} == {CHARGE}
    assert await restarted.stars.on_payment(payment) == "duplicate_update"
    assert restarted.stars.spool.state(CHARGE) == "done"


async def test_confirm_statuses_and_stuck_payments(tmp_path, caplog):
    now = [1000.0]
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path, clock=lambda: now[0])
    for index, (reply, expected) in enumerate([((200, {"ok": True, "status": "duplicate"}), "duplicate"),
                                               ((200, {"ok": True, "status": "review"}), "review"),
                                               ((200, {"ok": True, "status": "late"}), "late"),
                                               ((200, {"ok": True, "status": "orphan", "ref": None}), "orphan"),
                                               ((404, {"error": "unknown_order"}), "unknown_order")]):
        orders.payment_replies = [reply]
        payment = StarsPayments.payment_from_update(_payment_update(charge=f"tg-charge-{index}"))
        assert await shop.stars.on_payment(payment) == expected
        assert shop.stars.spool.state(f"tg-charge-{index}") == "done"           # done: no retry
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 5
    assert "статусом review" in caplog.text and "статусом unknown_order" in caplog.text
    # orphan / duplicate: exactly one WARNING each, with the charge id (for the admin refund) and no payload.
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings if "tg-charge-3" in r.getMessage()] == [
        f"eSIM Stars: платёж tg-charge-3 пользователя {USER} записан сервисом со статусом orphan — "
        "eSIM не покупается, нужен разбор (возможен возврат)"]
    assert len([r for r in warnings if "tg-charge-0" in r.getMessage() and "duplicate" in r.getMessage()]) == 1
    assert PAYLOAD not in caplog.text
    # A long charge id stays readable once redaction is installed (the strict filter would mask >= 48 chars).
    long_charge = "stx" + "A1b2C3d4" * 10
    orders.payment_replies = [(200, {"ok": True, "status": "orphan"})]
    await shop.stars.on_payment(StarsPayments.payment_from_update(_payment_update(charge=long_charge)))
    assert long_charge in caplog.text

    # Сервис долго недоступен: повторы не прекращаются (пауза до 1 ч), через 72 ч — одна ошибка в журнал,
    # и только после очередной попытки (без попытки запись не бросается).
    orders.down = True
    slow = StarsPayments.payment_from_update(_payment_update(charge="tg-charge-slow"))
    assert await shop.stars.on_payment(slow) == "retry"
    pauses = []
    for _ in range(12):                                  # ~25 ч: паузы растут и упираются в 1 ч
        row = shop.stars.spool._db.execute("SELECT next_attempt_at FROM esim_stars_queue WHERE charge_id = ?",
                                           ("tg-charge-slow",)).fetchone()
        pauses.append(row[0] - now[0])
        now[0] = row[0] + 1
        await shop.stars.retry_due()
    assert max(pauses) == 3600 and pauses == sorted(pauses) and "72 ч" not in caplog.text
    now[0] += 70 * 3600                                  # now > 72 h since the payment
    orders.down = False
    orders.payment_replies = ["down"]
    before = len(orders.calls_to("/v1/payments/stars/confirm"))
    await shop.stars.retry_due()
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == before + 1   # the 72 h mark: one more attempt
    assert shop.stars.spool.state("tg-charge-slow") == "pending" and caplog.text.count("72 ч") == 1
    now[0] += 3601
    orders.payment_replies = ["down"]
    await shop.stars.retry_due()
    assert caplog.text.count("72 ч") == 1                                     # one alert, retries go on
    now[0] += 3601
    assert await shop.stars.retry_due() == 1 and shop.stars.spool.state("tg-charge-slow") == "done"


async def test_refund_made_outside_the_service_is_reported_with_retries(tmp_path):
    now = [1000.0]
    orders = FakeOrders()
    orders.refund_replies = ["down", "down", "down"]
    shop = _stars_shop(orders, tmp_path, clock=lambda: now[0])
    refund = StarsPayments.refund_from_update(_refund_update())
    assert await shop.stars.on_payment(refund) == "retry"
    now[0] += 61
    assert await shop.stars.retry_due() == 1
    calls = orders.calls_to("/v1/payments/stars/refunded")
    assert len(calls) == 4 and calls[-1][0] == {"user_id": USER, "telegram_payment_charge_id": CHARGE}
    assert shop.stars.spool.state(CHARGE, "refund") == "done" and shop.stars.spool.state(CHARGE) is None
    assert await shop.stars.on_payment(refund) == "duplicate_update"


async def test_adapter_garbage_is_retried(tmp_path):
    class Backend:
        async def confirm_payment(self, payment):
            return None

    shop = _stars_shop(FakeOrders(), tmp_path, backend=Backend())
    assert await shop.stars.on_payment(StarsPayments.payment_from_update(_payment_update())) == "retry"


async def test_payment_handlers_are_registered_only_with_stars(tmp_path):
    telegram = FakeTelegram()
    _shop("GE", FakeOrders()).attach_payment_handlers(telegram)
    assert telegram.handlers == []
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    shop.attach_payment_handlers(telegram)
    assert len(telegram.handlers) == 2
    assert isinstance(telegram.handlers[0][1], __import__("telethon").events.Raw)
    on_precheckout, on_message = telegram.handlers[0][0], telegram.handlers[1][0]
    await on_precheckout(_precheckout())
    await on_message(_payment_update())
    await on_message(_refund_update(charge="tg-charge-refund"))
    await on_message(types.UpdateNewMessage(message=types.Message(id=2, peer_id=types.PeerUser(USER), date=None,
                                                                  message="текст"), pts=2, pts_count=1))
    assert telegram.requests[0].success is True and telegram.sent == []    # the bot itself writes nothing
    assert shop.stars.spool.state(CHARGE) == "done"
    assert shop.stars.spool.state("tg-charge-refund", "refund") == "done"
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 1


async def test_service_requested_refund(tmp_path):
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    orders.outbox = [{"delivery_id": 41, "kind": "stars_refund", "chat_id": USER, "user_id": USER,
                      "telegram_payment_charge_id": CHARGE, "amount": 539, "currency": "XTR", "ref": "C-9F1C1234"}]
    telegram = FakeTelegram()
    await shop.deliver_pending(telegram)
    request = telegram.requests[0]
    assert isinstance(request, functions.payments.RefundStarsChargeRequest)
    assert request.user_id == USER and request.charge_id == CHARGE
    assert orders.acked == [41] and telegram.sent == []

    for error, code, expected in (("CHARGE_ALREADY_REFUNDED", 400, None), ("CHARGE_ID_INVALID", 400, True),
                                  ("RPC_TIMEOUT", 500, False)):
        orders.outbox = [{"delivery_id": 42, "kind": "stars_refund", "chat_id": USER, "user_id": USER,
                          "telegram_payment_charge_id": CHARGE}]
        orders.acked, orders.failed = [], []
        await shop.deliver_pending(FakeTelegram(request_error=RpcError(error, code)))
        if expected is None:
            assert orders.acked == [42] and orders.failed == []        # a repeated refund is not an error
        else:
            assert orders.failed == [(42, f"RpcError:{error}", expected)] and orders.acked == []
    orders.outbox = [{"delivery_id": 43, "kind": "stars_refund", "chat_id": USER}]
    orders.acked, orders.failed = [], []
    await shop.deliver_pending(FakeTelegram())
    assert orders.failed == [(43, "StarsDisabledError:charge_id_missing", True)]


async def test_paysupport_and_terms_with_stars(tmp_path):
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    support = FakeMessageEvent("/paysupport")
    await shop.handle_message(support, is_trusted=False)
    assert support.calls[0][1] == PAYSUPPORT_TEXT and "Поддержка Telegram" in PAYSUPPORT_TEXT
    terms = FakeMessageEvent("/terms@ProtocolGEbot")
    await shop.handle_message(terms, is_trusted=False)
    assert terms.calls[0][1] == TERMS_TEXT and orders.requests == []     # contract v2: bot texts, no service call

    class Backend:
        async def support_text(self, kind, *, user_id, chat_id):
            return f"текст сервиса: {kind}"

    (tmp_path / "svc").mkdir()
    custom = _stars_shop(FakeOrders(), tmp_path / "svc", backend=Backend())
    event = FakeMessageEvent("/paysupport")
    await custom.handle_message(event, is_trusted=False)
    assert event.calls[0][1] == "текст сервиса: paysupport"
    # Без Stars или для недопущенного — команды не раздела (уходят в логику штрафов как раньше).
    assert not _shop("GE", FakeOrders()).wants_message("/paysupport", USER)
    assert not shop.wants_message("/paysupport", STRANGER) and shop.wants_message("/terms", USER)


async def test_http_stars_backend_maps_statuses(tmp_path):
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    backend = HttpStarsBackend(shop.client)
    payment = StarsPayments.payment_from_update(_payment_update())
    statuses = []
    for reply in [(200, {"ok": True, "status": "accepted", "ref": "C-1"}), (200, {"ok": True, "status": "duplicate"}),
                  (200, {"ok": True, "status": "orphan", "ref": None}), (200, {"ok": True}),
                  (404, {"error": "unknown_order"}), (404, {"detail": "Not Found"}), (400, {}), (422, {}), (401, {}),
                  (429, {}), (500, {}), "down"]:
        orders.payment_replies = [reply]
        statuses.append((await backend.confirm_payment(payment)).status)
    # 404 without {"error": "unknown_order"} (e.g. a build without the route) and 400 are retried, never dropped.
    assert statuses == ["accepted", "duplicate", "orphan", "accepted", "unknown_order", "retry", "retry", "retry",
                        "retry", "retry", "retry", "retry"]
    orders.payment_replies = [(200, {"ok": True, "status": "accepted", "ref": "C-1"})]
    assert (await backend.confirm_payment(payment)).ref == "C-1"
    orders.precheckout = (200, {"ok": True})
    assert await backend.precheckout(stars_module.PrecheckoutQuery(1, USER, PAYLOAD, "XTR", 539)) == PrecheckoutDecision(True)
    assert await backend.support_text("terms", user_id=USER, chat_id=USER) is None
    refund = stars_module.StarsRefundNotice(USER, CHARGE)
    orders.refund_replies = [(200, {"ok": True, "status": "duplicate"})]
    assert (await backend.report_refund(refund)).status == "duplicate"
    assert ConfirmOutcome("retry").done is False and ConfirmOutcome("late").done is True
    assert ConfirmOutcome("orphan").done is True and ConfirmOutcome("duplicate").done is True


def test_spool_is_idempotent_by_kind_and_charge_id(tmp_path):
    spool = StarsSpool(tmp_path / "s.sqlite3")
    payment = stars_module.StarsPayment(USER, USER, PAYLOAD, "XTR", 539, CHARGE)
    refund = stars_module.StarsRefundNotice(USER, CHARGE)
    assert spool.add(payment, 1.0) is True and spool.add(payment, 2.0) is False
    assert spool.add(refund, 1.0) is True and spool.pending_count() == 2
    assert spool.due(30.0) == [] and len(spool.due(61.0)) == 2   # reserved while the handler retries
    assert spool.state(CHARGE) == "pending" and spool.state(CHARGE, "refund") == "pending"
    assert spool.has_payload(PAYLOAD) and not spool.has_payload("esim:other")
    assert spool.mark(payment, "done", 3.0, result="accepted") is True
    # 'done' is never turned back into 'pending' (a late handler/background result changes nothing).
    assert spool.mark(payment, "pending", 4.0, attempts=9, next_attempt_at=5.0) is False
    assert spool.state(CHARGE) == "done"
    spool.prune(3.0 + 31 * 24 * 3600)
    assert spool.state(CHARGE) is None and spool.state(CHARGE, "refund") == "pending"
    spool.close()


def test_spool_of_the_first_version_is_upgraded_and_stuck_rows_are_retried_again(tmp_path):
    import sqlite3

    db = sqlite3.connect(tmp_path / "old.sqlite3")
    db.execute("CREATE TABLE esim_stars_queue (kind TEXT NOT NULL, charge_id TEXT NOT NULL, user_id INTEGER NOT NULL,"
               " chat_id INTEGER NOT NULL, payload TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT 'XTR',"
               " total_amount INTEGER NOT NULL DEFAULT 0, provider_charge_id TEXT NOT NULL DEFAULT '',"
               " state TEXT NOT NULL DEFAULT 'pending', result TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
               " next_attempt_at REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,"
               " PRIMARY KEY (kind, charge_id))")
    db.execute("INSERT INTO esim_stars_queue (kind, charge_id, user_id, chat_id, payload, total_amount, state,"
               " created_at, updated_at) VALUES ('payment', ?, ?, ?, ?, 539, 'stuck', 1, 1)", (CHARGE, USER, USER, PAYLOAD))
    db.commit()
    db.close()
    spool = StarsSpool(tmp_path / "old.sqlite3", create=False)
    assert spool.state(CHARGE) == "pending" and len(spool.due(10.0)) == 1
    spool.close()
    with pytest.raises(Exception):
        StarsSpool(tmp_path / "missing.sqlite3", create=False)          # never created by recovery
    assert not (tmp_path / "missing.sqlite3").exists()


async def test_background_retry_skips_a_payment_the_handler_is_still_sending(tmp_path):
    now = [1000.0]
    release = asyncio.Event()
    calls = []

    class SlowBackend:
        async def confirm_payment(self, payment):
            calls.append(payment.telegram_charge_id)
            await release.wait()                     # e.g. 3 x 60 s timeouts
            return ConfirmOutcome("accepted")

    shop = _stars_shop(FakeOrders(), tmp_path, backend=SlowBackend(), clock=lambda: now[0])
    handler = asyncio.ensure_future(shop.stars.on_payment(StarsPayments.payment_from_update(_payment_update())))
    await asyncio.sleep(0)
    now[0] += 600                                    # far beyond the 60 s reservation
    # (a timeout, not a hang, if the background retry wrongly waits on the same payment)
    assert await asyncio.wait_for(shop.stars.retry_due(), 2) == 0 and calls == [CHARGE]
    release.set()
    assert await handler == "accepted" and shop.stars.spool.state(CHARGE) == "done"
    now[0] += 600
    assert await shop.stars.retry_due() == 0 and calls == [CHARGE]


# --- незаписанные оплаты при выключенном разделе / Stars -------------------------------------------------------

ENV_CONN = {"GESHTRAFBOT_ESIM_API_KEY": GE_KEY}          # section and Stars off, connection still valid


def _pending_spool(path, charge=CHARGE):
    spool = StarsSpool(path)
    spool.add(stars_module.StarsPayment(USER, USER, "esim:9f1c-SECRET", "XTR", 539, charge), 0.0)
    spool.close()


async def test_pending_stars_payments_are_retried_even_when_the_section_is_off(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(shop_module, "DOWN_POLL_SECONDS", (0.01, 0.01))
    spool_path = tmp_path / "esim_stars_ge.sqlite3"
    # Nothing to retry: no file -> nothing happens and no file is created (flag off = no change).
    assert build_stars_recovery("GE", {}, spool_path=spool_path, shop=None) is None
    assert not spool_path.exists() and caplog.text == ""
    await run_stars_recovery(None)                                       # returns at once

    _pending_spool(spool_path)
    orders = FakeOrders()
    orders.payment_replies = ["down"]
    recovery = build_stars_recovery("GE", ENV_CONN, spool_path=spool_path, shop=None, http=orders.http)
    assert recovery is not None and "в очереди 1 неподтверждённых" in caplog.text
    ticks = iter(range(10_000, 10_000_000, 100))
    recovery.stars._clock = lambda: float(next(ticks))                 # time moves on between passes
    recovery.interval = 0.01
    await asyncio.wait_for(run_stars_recovery(recovery), 5)              # stops once the queue is empty
    calls = orders.calls_to("/v1/payments/stars/confirm")
    assert len(calls) == 2 and calls[-1][1]["idempotency-key"] == f"stars:{CHARGE}"
    assert recovery.stars.spool.pending_count() == 0 and "повтор остановлен" in caplog.text
    await recovery.aclose()
    # Empty queue -> nothing to do.
    assert build_stars_recovery("GE", ENV_CONN, spool_path=spool_path, shop=None) is None
    assert CHARGE not in caplog.text and GE_KEY not in caplog.text


async def test_stars_recovery_cases(tmp_path, caplog):
    spool_path = tmp_path / "esim_stars_ge.sqlite3"
    _pending_spool(spool_path)
    # Pending rows but no valid connection: one error, nothing started.
    assert build_stars_recovery("GE", {}, spool_path=spool_path, shop=None) is None
    assert "отправить сервису нельзя" in caplog.text
    assert load_orders_connection("GE", {**ENV_CONN, "ESIM_ORDERS_URL": "https://esim.example"}) is None
    assert load_orders_connection("GE", ENV_CONN).allows(USER) is False   # opens the section to nobody
    # Section on, Stars on: the section itself retries — no separate recovery.
    orders = FakeOrders()
    stars_shop = _stars_shop(orders, tmp_path)
    assert build_stars_recovery("GE", ENV_STARS, spool_path=spool_path, shop=stars_shop) is None
    # Section on, Stars switched off: recovery takes over.
    plain = _shop("GE", orders)
    recovery = build_stars_recovery("GE", ENV_ON, spool_path=spool_path, shop=plain, http=orders.http)
    assert recovery is not None and recovery.stars.spool.pending_count() == 1
    await recovery.aclose()
    # Config became invalid (bad allowlist) — the section is off, the payments are still retried.
    broken = {**ENV_STARS, "GESHTRAFBOT_ESIM_ALLOWED_IDS": "@owner"}
    assert build_esim_shop("GE", broken, main_menu=lambda t, u: None, main_menu_text="") is None
    recovery = build_stars_recovery("GE", broken, spool_path=spool_path, shop=None, http=orders.http)
    assert recovery is not None
    await recovery.aclose()


async def test_stars_startup_logs_the_pending_count_and_a_broken_spool_keeps_the_section(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    spool_path = tmp_path / "esim_stars_ge.sqlite3"
    _pending_spool(spool_path)
    shop = _shop("GE", FakeOrders(), env=ENV_STARS, stars_spool_path=spool_path)
    assert shop.stars is not None and "в очереди 1 неподтверждённых оплат/возвратов — повтор в фоне" in caplog.text
    # The spool cannot be opened (a directory): the section works, Stars are off, the bot keeps running.
    bad = tmp_path / "dir.sqlite3"
    bad.mkdir()
    shop = _shop("GE", FakeOrders(), env=ENV_STARS, stars_spool_path=bad)
    assert shop is not None and shop.stars is None
    assert shop.client.features == ["url_buttons", "text_input", "free_text"]
    assert "раздел без оплаты Stars" in caplog.text


def test_building_the_section_never_raises(monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr(shop_module, "load_esim_shop_settings", boom)
    assert build_esim_shop("GE", ENV_ON, main_menu=lambda t, u: None, main_menu_text="") is None
    assert "раздел не собран (RuntimeError)" in caplog.text


# --- оплаты, пришедшие, пока бот был остановлен --------------------------------------------------------------

def _tx(charge, payload, *, user=USER, amount=539, **flags):
    return types.StarsTransaction(id=charge, amount=types.StarsAmount(amount=amount, nanos=0), date=None,
                                  peer=types.StarsTransactionPeer(peer=types.PeerUser(user)),
                                  bot_payload=payload.encode(), **flags)


class StarsHistoryTelegram(FakeTelegram):
    def __init__(self, pages, **kwargs):
        super().__init__(**kwargs)
        self.pages = list(pages)

    async def __call__(self, request):
        if isinstance(request, functions.payments.GetStarsTransactionsRequest):
            if self.request_error is not None:
                raise self.request_error
            self.requests.append(request)
            history, next_offset = self.pages.pop(0) if self.pages else ([], None)
            return types.payments.StarsStatus(balance=types.StarsAmount(amount=0, nanos=0), chats=[], users=[],
                                              history=history, next_offset=next_offset)
        return await super().__call__(request)


async def test_payments_missed_while_the_bot_was_down_are_found_in_stars_transactions(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    await shop.stars.on_payment(stars_module.StarsPayment(USER, USER, "esim:known", "XTR", 539, "tg-known"))
    telegram = StarsHistoryTelegram([
        ([_tx("tg-missed", "esim:9f1c-SECRET"), _tx("tg-known", "esim:known"),
          _tx("tg-other", "donation:1"), _tx("tg-refund", "esim:r", refund=True),
          _tx("tg-same-payload", "esim:known")], "page-2"),
        ([_tx("tg-missed-2", "esim:7a2b-SECRET", user=STRANGER, amount=100)], None),
    ])
    assert await shop.stars.backfill(telegram) == 2
    first = telegram.requests[0]
    assert isinstance(first.peer, types.InputPeerSelf) and first.inbound is True and first.offset == ""
    assert telegram.requests[1].offset == "page-2"
    confirmed = {b["telegram_payment_charge_id"]: (b, h) for b, h in orders.calls_to("/v1/payments/stars/confirm")}
    assert set(confirmed) == {"tg-known", "tg-missed", "tg-missed-2"}
    body, headers = confirmed["tg-missed"]
    assert headers["idempotency-key"] == "stars:tg-missed"
    assert (body["user_id"], body["chat_id"], body["payload"], body["total_amount"]) == (USER, USER, "esim:9f1c-SECRET", 539)
    assert confirmed["tg-missed-2"][0]["user_id"] == STRANGER          # recorded even if no longer allowlisted
    # Next pass: everything is in the spool — nothing is sent again.
    telegram.pages = [([_tx("tg-missed", "esim:9f1c-SECRET")], None)]
    assert await shop.stars.backfill(telegram) == 0
    assert len(orders.calls_to("/v1/payments/stars/confirm")) == 3
    assert "SECRET" not in caplog.text and "tg-missed" not in caplog.text


async def test_backfill_errors_are_logged_once_and_never_raise(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    shop = _stars_shop(FakeOrders(), tmp_path)
    failing = StarsHistoryTelegram([], request_error=RpcError("BOT_METHOD_INVALID"))
    assert await shop.stars.backfill(failing) == 0
    assert await shop.stars.backfill(failing) == 0
    assert caplog.text.count("транзакции Stars не прочитаны") == 1
    assert await shop.stars.backfill(StarsHistoryTelegram([])) == 0
    assert "снова читаются" in caplog.text
    assert await shop.stars.backfill(FakeTelegram()) == 0               # unexpected reply shape


async def test_poller_checks_missed_payments_only_with_stars(tmp_path, monkeypatch):
    pauses = []
    stop = asyncio.Event()

    async def fake_pause(seconds, _stop):
        pauses.append(seconds)
        if len(pauses) >= 2:
            stop.set()

    monkeypatch.setattr(shop_module, "_pause", fake_pause)
    telegram = StarsHistoryTelegram([])
    await run_esim_delivery_poller(_stars_shop(FakeOrders(), tmp_path), telegram, stop=stop)
    reads = [r for r in telegram.requests if isinstance(r, functions.payments.GetStarsTransactionsRequest)]
    assert len(reads) == 1                                               # at start-up; then every 10 min
    stop.clear()
    pauses.clear()
    plain = StarsHistoryTelegram([])
    await run_esim_delivery_poller(_shop("GE", FakeOrders()), plain, stop=stop)
    assert plain.requests == []


# ===================================================================================================
# 8. Журнал: никаких секретов
# ===================================================================================================


# ===================================================================================================
# 7b. Недоступный сервис, повтор доставки, ссылка при диалоге с оператором, двойное нажатие
# ===================================================================================================


async def test_order_service_outage_logs_only_transitions_and_slows_the_poller(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    orders = FakeOrders(down=True)
    shop = _shop("GE", orders)
    for _ in range(5):
        await shop.deliver_pending(FakeTelegram())
        await shop.handle_message(FakeMessageEvent(LABEL_GE), is_trusted=False)
    assert caplog.text.count("сервис заказов недоступен") == 1 and shop.client.down
    orders.down = False
    await shop.deliver_pending(FakeTelegram())
    assert caplog.text.count("снова доступен") == 1 and "неудачных запросов: 10" in caplog.text
    assert not shop.client.down and shop.client.failures == 0
    # 502–504 count as an outage; other unexpected statuses — at most once per 10 min.
    original = orders._handle
    statuses = iter([503, 503, 422, 422, 422])

    def flaky(request):
        original(request)
        return httpx.Response(next(statuses), json={})

    shop.client._http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    for _ in range(5):
        await shop.client.claim()
    assert caplog.text.count("недоступен (HTTP 503)") == 1 and caplog.text.count("HTTP 422") == 1

    pauses = []
    stop = asyncio.Event()

    async def fake_pause(seconds, _stop):
        pauses.append(seconds)
        if len(pauses) >= 3:
            stop.set()

    monkeypatch.setattr(shop_module, "_pause", fake_pause)
    orders.down = True
    shop.client._http = orders.http
    await run_esim_delivery_poller(shop, FakeTelegram(), stop=stop)
    assert pauses == [30.0, 60.0, 60.0]


class ScriptedTelegram(FakeTelegram):
    """send_message падает по сценарию: список исключений (None — успех) на каждый вызов."""

    def __init__(self, text_script):
        super().__init__()
        self.text_script = list(text_script)

    async def send_message(self, chat_id, text, *, parse_mode=None, buttons=None, link_preview=True, **_):
        error = self.text_script.pop(0) if self.text_script else None
        if error is not None:
            raise error
        self.sent.append(("text", chat_id, text, buttons))


async def test_a_retried_install_delivery_never_sends_the_qr_twice(caplog):
    orders = FakeOrders()
    shop = _shop("GE", orders)
    telegram = ScriptedTelegram([TimeoutError("network")])
    orders.outbox = [_install_item(51)]
    await shop.deliver_pending(telegram)                                 # photo sent, text failed
    assert [s[0] for s in telegram.sent] == ["photo"] and orders.failed == [(51, "TimeoutError", False)]
    orders.outbox = [_install_item(51)]                                  # the service retries the same delivery
    await shop.deliver_pending(telegram)
    assert [s[0] for s in telegram.sent] == ["photo", "text"] and orders.acked == [51]

    # Telegram 400 because of the buttons: the same text without buttons, delivered.
    telegram = ScriptedTelegram([RpcError("BUTTON_URL_INVALID", 400)])
    orders.outbox = [_install_item(52)]
    await shop.deliver_pending(telegram)
    assert [(s[0], s[3] if s[0] == "text" else None) for s in telegram.sent] == [("photo", None), ("text", None)]
    assert orders.acked[-1] == 52
    # 400 without buttons: a retry would not help — permanent, and the photo is not sent again.
    telegram = ScriptedTelegram([RpcError("MESSAGE_TOO_LONG", 400)])
    orders.outbox = [{**_install_item(53), "buttons": []}]
    await shop.deliver_pending(telegram)
    assert orders.failed[-1] == (53, "RpcError", True)

    # The ack is lost: the service hands the delivery out again — the bot only acknowledges it.
    original = orders._handle

    def ack_fails(request):
        response = original(request)
        return httpx.Response(500, json={}) if request.url.path.endswith("/ack") else response

    shop.client._http = httpx.AsyncClient(transport=httpx.MockTransport(ack_fails))
    telegram = FakeTelegram()
    orders.outbox = [_install_item(54)]
    await shop.deliver_pending(telegram)
    assert "доставка 54 отправлена, но сервис не принял подтверждение" in caplog.text
    shop.client._http = orders.http
    orders.outbox = [_install_item(54)]
    await shop.deliver_pending(telegram)
    assert [s[0] for s in telegram.sent] == ["photo", "text"] and orders.acked.count(54) == 2
    # Same id, different content (e.g. after a service database reset) — a different delivery.
    orders.outbox = [{**_install_item(54), "text": "другая выдача"}]
    await shop.deliver_pending(telegram)
    assert [s[0] for s in telegram.sent] == ["photo", "text", "photo", "text"]
    assert DEMO_CODE not in caplog.text


class FakeSupport:
    """ProtocolSupportService: открытый диалог у всех; пересланное менеджерам записывается."""

    enabled = True

    def __init__(self):
        self.forwarded = []

    def open_dialog(self, user_id):
        return object()

    async def forward_from_user(self, user_id, *, username, display_name, message):
        self.forwarded.append((user_id, message.text))
        return True


async def _ge_in_dialog(tmp_path, text, sender, esim):
    tmp_path.mkdir(parents=True, exist_ok=True)
    fx = GeFixture(tmp_path)
    support = FakeSupport()
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, support=support,
                    esim=esim)
        event = FakeMessageEvent(text, sender_id=sender)
        await client.message_handler(event)
        return support.forwarded, event.calls
    finally:
        fx.close()


async def test_claim_link_during_an_operator_dialog_never_reaches_the_managers(tmp_path):
    link = f"/start esim_{CLAIM_CODE}"
    orders = FakeOrders()
    # Allowed user: straight to the eSIM section, nothing forwarded.
    forwarded, calls = await _ge_in_dialog(tmp_path / "a", link, USER, _shop("GE", orders))
    assert forwarded == [] and orders.actions() == [f"esim:claim:{CLAIM_CODE}"] and "экран" in calls[0][1]
    # Not allowed: forwarded as before, but without the one-time code.
    forwarded, _ = await _ge_in_dialog(tmp_path / "b", link, STRANGER, _shop("GE", orders))
    assert forwarded == [(STRANGER, "/start")] and len(orders.requests) == 1
    # Ordinary messages in the dialog are forwarded unchanged.
    forwarded, _ = await _ge_in_dialog(tmp_path / "c", "где мой QR?", USER, _shop("GE", orders))
    assert forwarded == [(USER, "где мой QR?")]
    # Flag off: exactly the old behaviour.
    forwarded, _ = await _ge_in_dialog(tmp_path / "d", link, STRANGER, None)
    assert forwarded == [(STRANGER, link)]

    fx = TrFixture()
    support = FakeSupport()
    client = _FakeTelethonClient()
    tr_register(client, fx.controller, known_users_repository=None, support=support, esim=_shop("TR", orders))
    await client.message_handler(FakeMessageEvent(link, sender_id=STRANGER))
    await client.message_handler(FakeMessageEvent(link, sender_id=USER))
    assert support.forwarded == [(STRANGER, "/start")] and orders.actions()[-1] == f"esim:claim:{CLAIM_CODE}"


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_awaited_receipt_email_during_an_operator_dialog_makes_the_invoice(bot, tmp_path):
    """Диалог с оператором открыт, раздел ждёт e-mail для чека: адрес идёт в раздел, менеджеры его не видят."""
    action = f"esim:em:{'0' * 32}"
    orders = FakeOrders()
    orders.screens = {"esim:c:3_15:499": {"text": "Отправьте e-mail", "buttons": [],
                                          "input": {"kind": "email", "action": action}},
                      action: {"text": "К оплате", "buttons": []}}
    shop, support, client = _shop(bot, orders), FakeSupport(), _FakeTelethonClient()
    fx = GeFixture(tmp_path) if bot == "GE" else TrFixture()
    register = ge_register if bot == "GE" else tr_register
    try:
        register(client, fx.controller, known_users_repository=None, support=support, esim=shop)
        write = lambda text, sender=USER: client.message_handler(FakeMessageEvent(text, sender_id=sender))
        await write("me@example.com")                                     # раздел ничего не спрашивал
        assert support.forwarded == [(USER, "me@example.com")] and orders.actions() == []
        await shop.handle_callback(FakeCallbackEvent(b"esim:c:3_15:499"), is_trusted=False)
        await write("пишите мне на me@example.com")                       # фраза с адресом: это оператору
        await write("me@example.com", STRANGER)
        assert [t for _, t in support.forwarded[1:]] == ["пишите мне на me@example.com", "me@example.com"]
        await write("me@example.com")
        assert len(support.forwarded) == 3 and orders.actions()[-1] == action
        await write("me@example.com")                                     # ответ принят: снова обычный диалог
        assert len(support.forwarded) == 4
    finally:
        if bot == "GE":
            fx.close()


async def test_double_tap_is_served_once_per_user(tmp_path):
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    release = asyncio.Event()
    actions = []
    real_action = shop.client.action

    async def slow_action(**kwargs):
        actions.append(kwargs["action"])
        await release.wait()
        return await real_action(**kwargs)

    shop.client.action = slow_action
    first = FakeCallbackEvent(b"esim:c:5_30:539")
    second = FakeCallbackEvent(b"esim:c:5_30:539")
    task = asyncio.ensure_future(shop.handle_callback(first, is_trusted=False))
    await asyncio.sleep(0)
    await asyncio.wait_for(shop.handle_callback(second, is_trusted=False), 2)   # answered at once
    assert second.calls == [("answer", (BUSY_TOAST,), {})] and BUSY_TOAST == "Подождите…"
    other = FakeCallbackEvent(b"esim:my", sender_id=42)                 # another user is not blocked
    shop.settings = type(shop.settings)(**{**shop.settings.__dict__, "allowed_ids": frozenset({USER, 42})})
    other_task = asyncio.ensure_future(shop.handle_callback(other, is_trusted=False))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(task, other_task)
    assert actions == ["esim:c:5_30:539", "esim:my"]
    again = FakeCallbackEvent(b"esim:my")
    await shop.handle_callback(again, is_trusted=False)                  # free again after the first one
    assert actions[-1] == "esim:my" and again.calls[0][0] == "answer" and again.calls[0][1] != (BUSY_TOAST,)


def test_redaction_filter_removes_codes_keys_and_long_tokens():
    text = (f"code {DEMO_CODE} link /start esim_{CLAIM_CODE} action esim:claim:{CLAIM_CODE} esim:ok:claim:{CLAIM_CODE} "
            f"X-Api-Key: {GE_KEY} phk_abcdef123 payload={'Q' * 60}")
    cleaned = redact(text)
    for secret in (DEMO_CODE, "DEMO-NOT-ACTIVATABLE", CLAIM_CODE, GE_KEY, "phk_abcdef123", "Q" * 60):
        assert secret not in cleaned
    record = logging.LogRecord("reader.esim_shop.shop", logging.INFO, __file__, 1, "x %s", (DEMO_CODE,), None)
    assert EsimRedactFilter().filter(record) and DEMO_CODE not in record.getMessage()
    # httpx (общий логгер бота): только шаблоны eSIM, длинные токены других частей бота не трогаем.
    light = redact(f"GET https://police.example/{'Q' * 60} {DEMO_CODE}", strict=False)
    assert "Q" * 60 in light and DEMO_CODE not in light


async def test_whole_flow_logs_no_secrets(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    orders = FakeOrders()
    shop = _stars_shop(orders, tmp_path)
    await shop.handle_message(FakeMessageEvent(f"/start esim_{CLAIM_CODE}"), is_trusted=False)
    orders.outbox = [_install_item(41)]
    await shop.deliver_pending(FakeTelegram())
    await shop.stars.answer_precheckout(FakeTelegram(), _precheckout())
    await shop.stars.on_payment(StarsPayments.payment_from_update(_payment_update()))
    await shop.stars.on_payment(StarsPayments.refund_from_update(_refund_update()))
    orders.outbox = [{"delivery_id": 42, "kind": "stars_refund", "chat_id": USER, "user_id": USER,
                      "telegram_payment_charge_id": CHARGE}]
    await shop.deliver_pending(FakeTelegram(request_error=RpcError("CHARGE_ID_INVALID")))
    orders.down = True
    await shop.handle_message(FakeMessageEvent(LABEL_GE), is_trusted=False)
    logging.getLogger("httpx").info("HTTP Request: POST %s", f"http://127.0.0.1/x?code={DEMO_CODE}")
    for secret in (DEMO_CODE, CLAIM_CODE, PAYLOAD, CHARGE, GE_KEY):
        assert secret not in caplog.text


# ===================================================================================================
# E-mail для чека: раздел просит текст, перехватывается только e-mail и только пока его ждут
# ===================================================================================================

_OID = "0" * 32
_ASK = {"text": "Отправьте e-mail", "buttons": [], "input": {"kind": "email", "action": f"esim:em:{_OID}"}}
_LINK = {"text": "К оплате", "buttons": [[{"text": "💳 Оплатить по ссылке", "url": "https://pay.example.com/1"}]]}


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_receipt_email_goes_to_the_service_and_the_link_comes_back(bot, caplog):
    orders = FakeOrders()
    orders.screens = {"esim:c:3_15:499": _ASK, f"esim:em:{_OID}": _LINK}
    shop = _shop(bot, orders)
    assert not shop.wants_message("me@example.com", USER)              # раздел ничего не спрашивал
    await shop.handle_callback(FakeCallbackEvent(b"esim:c:3_15:499"), is_trusted=False)
    for other in ("AB123CD", "34ABC123", "/start", "@someone", "🚗 Мои автомобили"):
        assert not shop.wants_message(other, USER)                     # логика штрафов не затронута
    assert shop.wants_message("me@example.com", USER) and not shop.wants_message("me@example.com", STRANGER)
    event = FakeMessageEvent("me@example.com")
    assert await shop.handle_message(event, is_trusted=False)
    body = orders.calls_to("/v1/ui/action")[-1][0]
    assert body["action"] == f"esim:em:{_OID}" and body["text"] == "me@example.com" and "text_input" in body["features"]
    assert event.calls[-1][2][0][0].url == "https://pay.example.com/1"
    assert not shop.wants_message("me@example.com", USER)              # ответ принят, больше не ждём
    assert "me@example.com" not in caplog.text


async def test_receipt_email_waiting_ends_with_time_or_another_screen_and_survives_an_outage():
    orders, now = FakeOrders(), [0.0]
    orders.screens = {"esim:c:3_15:499": _ASK}
    shop = _shop("GE", orders)
    shop._clock = lambda: now[0]
    ask = lambda: shop.handle_callback(FakeCallbackEvent(b"esim:c:3_15:499"), is_trusted=False)
    await ask()
    orders.down = True
    await shop.handle_message(FakeMessageEvent("me@example.com"), is_trusted=False)
    assert shop.wants_message("me@example.com", USER)                  # сервис лежал: можно повторить
    orders.down = False
    await shop.handle_callback(FakeCallbackEvent(b"esim:m"), is_trusted=False)
    assert not shop.wants_message("me@example.com", USER)
    await ask()
    now[0] = 3601.0
    assert not shop.wants_message("me@example.com", USER)

# ===================================================================================================
# «🆘 Помощь» eSIM: вопрос обычным текстом, без «@»; номер авто, команды и кнопки меню — штрафам
# ===================================================================================================

_QUESTION = f"esim:em:q:qq:o:{_OID}"
_HELP = {"text": "🆘 Помощь", "buttons": [], "input": {"kind": "text", "action": _QUESTION}}
_MENU = {"GE": ge_keyboards.main_menu_keyboard, "TR": tr_keyboards.main_menu_keyboard}


async def _asked(bot, orders, screen=_HELP):
    orders.screens = {**orders.screens, "esim:h": screen}
    shop = _shop(bot, orders)
    await shop.handle_callback(FakeCallbackEvent(b"esim:h"), is_trusted=False)
    return shop


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_a_help_question_needs_no_mark(bot, caplog):
    orders = FakeOrders()
    orders.screens = {_QUESTION: {"text": "Передано оператору", "buttons": []}}
    for words in ("не работает интернет", "iPhone 14", "Samsung A54 5G, Батуми", "Redmi Note 10", "SE 2020", "S23 Ultra",
                  "№ C-1A2B3C4D не пришла", "«ошибка» при установке", "Wi-Fi 5?", "да", "почта me@example.com", "ы" * 900):
        shop = await _asked(bot, orders)
        assert shop.wants_message(words, USER) and not shop.wants_message(words, STRANGER), words
        assert await shop.handle_message(FakeMessageEvent(words), is_trusted=False)
        body = orders.calls_to("/v1/ui/action")[-1][0]
        assert body["action"] == _QUESTION and body["text"] == words[:256] and "free_text" in body["features"]
        assert not shop.wants_message(words, USER)                    # следующий экран вопроса не ждёт
        assert words not in caplog.text


@pytest.mark.parametrize("bot", ["GE", "TR"])
@pytest.mark.parametrize("plate", ["A123BC77", "а123вс777", "О 127 РХ 62", "AA-001-AA", "abc-123", "34 ABC 123", "34AB1234",
                                   "77 AB 012", "123 AB 45", "123ABC02", "1234 AB-7", "AA1234BB", "01KG123ABC", "01A123BC",
                                   "AB 1234 77"])
async def test_a_plate_typed_on_a_help_screen_is_checked_for_fines(bot, plate):
    shop = await _asked(bot, FakeOrders())
    assert not shop.wants_message(plate, USER)
    assert not shop.wants_message("не работает интернет", USER)       # клиент ушёл к штрафам: дальше тоже они


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_menu_buttons_and_commands_leave_the_help(bot):
    keyboards = [_layout(_MENU[bot](is_trusted=trusted, user_id=user)) for trusted in (False, True) for user in (USER, STRANGER)]
    labels = {label for rows in keyboards for row in rows for label in row}
    assert len(labels) >= 8
    for text in (*labels, "/start", "/help", "@someone", "🏠 Главное меню", "❌ Завершить диалог", "📸 Проверить протокол"):
        shop = await _asked(bot, FakeOrders())
        assert not shop.wants_message(text, USER), text
        assert not shop.wants_message("Иван Петров", USER), text      # имя клиента для карточки авто — не вопрос по eSIM


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_a_fines_button_or_the_operator_end_the_question(bot, tmp_path):
    orders, support, client = FakeOrders(), FakeSupport(), _FakeTelethonClient()
    shop = await _asked(bot, orders)
    fx = GeFixture(tmp_path) if bot == "GE" else TrFixture()
    register = ge_register if bot == "GE" else tr_register
    try:
        register(client, fx.controller, known_users_repository=None, support=support, esim=shop)
        await client.message_handler(FakeMessageEvent("не работает интернет"))     # открыт диалог с оператором: это ему
        assert support.forwarded == [(USER, "не работает интернет")] and not shop.wants_message("Иван", USER)
        await shop.handle_callback(FakeCallbackEvent(b"esim:h"), is_trusted=False)
        assert shop.wants_message("Иван", USER)
        await client.callback_handler(FakeCallbackEvent(b"unknown:button"))
        assert not shop.wants_message("Иван", USER)
    finally:
        if bot == "GE":
            fx.close()


async def test_a_question_waits_an_hour_and_an_email_only_for_a_mark():
    now = [0.0]
    shop = await _asked("GE", FakeOrders())
    shop._clock = lambda: now[0]
    now[0] = 1e9
    assert not shop.wants_message("не работает интернет", USER)
    for bad in ({"kind": "text", "action": "esim:hs:nn"}, {"kind": "voice", "action": _QUESTION}, "text", None,
                {"kind": "text", "action": _QUESTION + "x" * 64}):
        shop = await _asked("GE", FakeOrders(), {**_HELP, "input": bad})
        assert not shop.wants_message("не работает интернет", USER), bad
    shop = await _asked("GE", FakeOrders(), _ASK)                     # ждём e-mail: обычный текст остаётся штрафам
    assert not shop.wants_message("не работает интернет", USER) and shop.wants_message("me@example.com", USER)
    shop.stop_waiting_question(USER)
    assert shop.wants_message("me@example.com", USER)


async def test_the_operators_message_is_answered_with_a_plain_message():
    orders = FakeOrders()
    reply = {"kind": "text", "action": "esim:em:a:7"}
    message = {"delivery_id": 51, "chat_id": USER, "kind": "notice", "text": "Оператор: вы в Грузии?", "buttons": [], "input": reply}
    shop, now = _shop("GE", orders), [0.0]
    shop._clock = lambda: now[0]
    orders.outbox = [message]
    await shop.deliver_pending(FakeTelegram(fail_with=RpcError("PEER_ID_INVALID")))
    assert not shop.wants_message("да", USER)                         # не доставлено — отвечать не на что
    orders.outbox = [{**message, "delivery_id": 52}]
    await shop.deliver_pending(FakeTelegram())
    now[0] = 23 * 3600.0
    assert shop.wants_message("да, в Батуми", USER) and not shop.wants_message("да", STRANGER)
    await shop.handle_message(FakeMessageEvent("да, в Батуми"), is_trusted=False)
    assert orders.actions()[-1] == "esim:em:a:7" and orders.calls_to("/v1/ui/action")[-1][0]["text"] == "да, в Батуми"
    orders.screens = {"esim:c:3_15:499": _ASK}
    await shop.handle_callback(FakeCallbackEvent(b"esim:c:3_15:499"), is_trusted=False)
    orders.outbox = [{**message, "delivery_id": 53}]
    await shop.deliver_pending(FakeTelegram())
    assert shop.wants_message("me@example.com", USER) and not shop.wants_message("да", USER)      # счёт важнее


@pytest.mark.parametrize("bot", ["GE", "TR"])
async def test_compatibility_question_is_shown_and_every_tap_keeps_the_plan(bot):
    """Экран «Ваш телефон поддерживает eSIM?» приходит от сервиса; бот показывает кнопки и передаёт нажатия без изменений."""
    rows = [("✅ Да, поддерживает", "esim:by:20_30:1890"), ("🔍 Как проверить?", "esim:bq:20_30:1890"),
            ("💬 Задать вопрос", "esim:h:c:20_30:1890"), ("⬅️ Назад", "esim:p:20_30")]
    orders = FakeOrders()
    orders.screens = {"esim:b:20_30:1890": {"text": "📱 <b>Ваш телефон поддерживает eSIM?</b>", "main_menu": False,
                                             "buttons": [[{"text": t, "data": d}] for t, d in rows]}}
    shop = _shop(bot, orders)
    event = FakeCallbackEvent(b"esim:b:20_30:1890")
    await shop.handle_callback(event, is_trusted=False)
    shown = next(c for c in event.calls if c[0] in ("edit", "respond"))
    assert "Ваш телефон поддерживает eSIM?" in shown[1]
    assert [(b.text, b.data.decode()) for row in shown[2] for b in row] == rows
    assert not shop.wants_message("me@example.com", USER)              # на этом шаге бот не ждёт никакого текста
    for _, data in rows:
        await shop.handle_callback(FakeCallbackEvent(data.encode()), is_trusted=False)
    assert orders.actions()[1:] == [d for _, d in rows]
