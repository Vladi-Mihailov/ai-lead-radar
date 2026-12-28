"""«📶 Интернет в Грузии / Турции» (reader/esim_shop) в @ProtocolGEbot / @ProtocolTRbot.

Проверяет: флаг по умолчанию выключен и меню/поведение не меняются; при включённом флаге пункт
меню и esim:-кнопки уходят в сервис заказов, а не в логику штрафов; сбой сервиса eSIM не ломает
штрафы и наоборот; outbox доставляется своим токеном с ack/fail, без данных установки в логах.
Реальный Telegram, реальные токены и реальный сервис заказов не используются.
"""

import base64
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from reader.esim_shop import build_esim_shop, load_esim_shop_settings, run_esim_delivery_poller  # noqa: E402
from reader.esim_shop.shop import UNAVAILABLE_TEXT  # noqa: E402
from reader.public_bot import keyboards as ge_keyboards  # noqa: E402
from reader.public_bot.handlers import register as ge_register  # noqa: E402
from reader.turkey_bot import keyboards as tr_keyboards  # noqa: E402
from reader.turkey_bot.handlers import register as tr_register  # noqa: E402
from test_public_bot_handlers_check_now_ack import _Fixture as GeFixture  # noqa: E402
from test_public_bot_handlers_check_now_ack import _FakeTelethonClient  # noqa: E402
from test_turkey_bot_handlers_check_callback import _Fixture as TrFixture  # noqa: E402

GE_KEY = "ge-bot-key-0123456789abcdef"
ENV_ON = {"GESHTRAFBOT_ESIM_ENABLED": "true", "GESHTRAFBOT_ESIM_API_KEY": GE_KEY,
          "TURKEYBOT_ESIM_ENABLED": "1", "TURKEYBOT_ESIM_API_KEY": "tr-bot-key-0123456789abcdef"}
USER = 5550001
DEMO_CODE = "LPA:1$demo-smdp.invalid$DEMO-NOT-ACTIVATABLE-ABC123"


@pytest.fixture(autouse=True)
def _reset_menu_labels():
    yield
    ge_keyboards.ESIM_MENU_LABEL = None
    tr_keyboards.ESIM_MENU_LABEL = None


class FakeOrders:
    """Сервис заказов на httpx.MockTransport: записывает запросы, отвечает экранами/outbox."""

    def __init__(self, *, down: bool = False):
        self.down = down
        self.requests: list[tuple[str, dict, str]] = []
        self.outbox: list[dict] = []
        self.acked: list[int] = []
        self.failed: list[tuple[int, str, bool]] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("order service down", request=request)
        body = json.loads(request.content or b"{}")
        self.requests.append((request.url.path, body, request.headers.get("x-api-key", "")))
        path = request.url.path
        if path == "/v1/ui/action":
            action = body["action"]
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
        return httpx.Response(404)


class FakeMessageEvent:
    def __init__(self, text: str, sender_id: int = USER):
        self.raw_text = text
        self.text = text
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.is_private = True
        self.calls: list[tuple] = []

    async def get_sender(self):
        return type("Sender", (), {"username": "client_demo", "first_name": "К", "last_name": None})()

    async def respond(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.calls.append(("respond", text, buttons, parse_mode))


class FakeCallbackEvent(FakeMessageEvent):
    def __init__(self, data: bytes, sender_id: int = USER):
        super().__init__("", sender_id)
        self.data = data

    async def answer(self, *args, **kwargs):
        self.calls.append(("answer", args, kwargs))

    async def edit(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.calls.append(("edit", text, buttons, parse_mode))


def _labels(rows) -> list[str]:
    # Button.text(..., resize=True) returns a wrapper; the TL button with .text is in .button.
    return [getattr(b, "button", b).text for row in rows for b in row]


def _shop(bot: str, orders: FakeOrders, resets: list | None = None):
    keyboards = ge_keyboards if bot == "GE" else tr_keyboards
    shop = build_esim_shop(bot, ENV_ON, main_menu=lambda trusted: keyboards.main_menu_keyboard(is_trusted=trusted),
                           main_menu_text="MAIN", http=orders.http,
                           reset_conversation=(resets.append if resets is not None else None))
    keyboards.ESIM_MENU_LABEL = shop.label
    return shop


# --- 8. Раздел выключен: меню и поведение как раньше ---------------------------------------------


def test_flag_is_off_by_default_and_misconfiguration_disables_only_the_section():
    assert load_esim_shop_settings("GE", {}) is None
    assert load_esim_shop_settings("TR", {"TURKEYBOT_ESIM_ENABLED": "false"}) is None
    assert load_esim_shop_settings("GE", {"GESHTRAFBOT_ESIM_ENABLED": "on", "GESHTRAFBOT_ESIM_API_KEY": "short"}) is None
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_URL": "https://esim.example.com"}) is None
    settings = load_esim_shop_settings("GE", ENV_ON)
    assert settings.label == "📶 Интернет в Грузии" and GE_KEY not in repr(settings)
    assert settings.timeout_seconds == 8.0
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_TIMEOUT_SECONDS": "30"}).timeout_seconds == 30.0
    assert load_esim_shop_settings("GE", {**ENV_ON, "ESIM_ORDERS_TIMEOUT_SECONDS": "999"}).timeout_seconds == 60.0
    assert load_esim_shop_settings("TR", ENV_ON).label == "📶 Интернет в Турции"
    assert build_esim_shop("GE", {}, main_menu=lambda t: None, main_menu_text="") is None


@pytest.mark.parametrize("trusted", [False, True])
def test_menus_are_identical_when_off_and_gain_one_button_when_on(trusted):
    ge_before = _labels(ge_keyboards.main_menu_keyboard(is_trusted=trusted))
    tr_before = _labels(tr_keyboards.main_menu_keyboard(is_trusted=trusted, is_admin=trusted))
    assert not any("📶" in label for label in ge_before + tr_before)
    ge_keyboards.ESIM_MENU_LABEL = "📶 Интернет в Грузии"
    tr_keyboards.ESIM_MENU_LABEL = "📶 Интернет в Турции"
    ge_after = _labels(ge_keyboards.main_menu_keyboard(is_trusted=trusted))
    tr_after = _labels(tr_keyboards.main_menu_keyboard(is_trusted=trusted, is_admin=trusted))
    assert [x for x in ge_after if x != "📶 Интернет в Грузии"] == ge_before and ge_after.count("📶 Интернет в Грузии") == 1
    assert [x for x in tr_after if x != "📶 Интернет в Турции"] == tr_before and tr_after.count("📶 Интернет в Турции") == 1


async def test_ge_off_label_text_goes_to_the_fines_controller_as_before(tmp_path):
    fx = GeFixture(tmp_path)
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository)
        event = FakeMessageEvent("📶 Интернет в Грузии")
        await client.message_handler(event)
        assert event.calls and "экран" not in event.calls[0][1]          # the usual fines-bot reply
    finally:
        fx.close()


# --- включён: пункт меню и esim:-кнопки -> сервис заказов ------------------------------------------


async def test_ge_on_menu_label_opens_the_section_without_a_car_number(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()
    resets: list = []
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository,
                    esim=_shop("GE", orders, resets))
        event = FakeMessageEvent("📶 Интернет в Грузии")
        await client.message_handler(event)
        path, body, key = orders.requests[0]
        assert path == "/v1/ui/action" and body["action"] == "esim:m" and body["user_id"] == USER and key == GE_KEY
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
        assert back.calls[-1][1] == "MAIN" and "📶 Интернет в Грузии" in _labels(back.calls[-1][2])
    finally:
        fx.close()


async def test_ge_start_claim_link_binds_through_the_service(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders()
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        await client.message_handler(FakeMessageEvent("/start esim_AbC123xyz"))
        assert orders.requests[0][1]["action"] == "esim:claim:AbC123xyz"
        plain = FakeMessageEvent("/start")
        await client.message_handler(plain)                              # ordinary /start unchanged
        assert len(orders.requests) == 1 and plain.calls
    finally:
        fx.close()


async def test_tr_on_label_and_callbacks_reach_the_service():
    fx = TrFixture()
    orders = FakeOrders()
    client = _FakeTelethonClient()
    tr_register(client, fx.controller, known_users_repository=None, esim=_shop("TR", orders))
    await client.message_handler(FakeMessageEvent("📶 Интернет в Турции"))
    await client.callback_handler(FakeCallbackEvent(b"esim:h:m"))
    assert [r[1]["action"] for r in orders.requests] == ["esim:m", "esim:h:m"]
    assert all(r[2] == ENV_ON["TURKEYBOT_ESIM_API_KEY"] for r in orders.requests)


# --- изоляция сбоев в обе стороны -------------------------------------------------------------------


async def test_order_service_down_shows_short_notice_and_fines_keep_working(tmp_path):
    fx = GeFixture(tmp_path)
    orders = FakeOrders(down=True)
    try:
        client = _FakeTelethonClient()
        ge_register(client, fx.controller, known_users_repository=fx.known_users_repository, esim=_shop("GE", orders))
        event = FakeMessageEvent("📶 Интернет в Грузии")
        await client.message_handler(event)                              # must not raise
        assert event.calls[0][1] == UNAVAILABLE_TEXT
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
        event = FakeMessageEvent("📶 Интернет в Грузии")
        await client.message_handler(event)
        assert "экран" in event.calls[0][1]
    finally:
        fx.close()


# --- outbox -------------------------------------------------------------------------------------------


class FakeTelegram:
    def __init__(self, fail_with: Exception | None = None):
        self.sent: list[tuple] = []
        self.fail_with = fail_with

    async def send_file(self, chat_id, file, *, caption=None, **_):
        if self.fail_with:
            raise self.fail_with
        self.sent.append(("photo", chat_id, file.read()[:8], caption))

    async def send_message(self, chat_id, text, *, parse_mode=None, buttons=None, link_preview=True, **_):
        if self.fail_with:
            raise self.fail_with
        self.sent.append(("text", chat_id, text, parse_mode))


def _install_item(delivery_id=7):
    png = b"\x89PNG\r\n\x1a\nDEMO"
    return {"delivery_id": delivery_id, "chat_id": USER, "kind": "install",
            "photo_b64": base64.b64encode(png).decode(), "caption": "📲 QR для УСТАНОВКИ eSIM — ДЕМО",
            "text": f"ДЕМО <code>{DEMO_CODE}</code>", "buttons": [[["🍎 iPhone", "esim:ii"]]]}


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
    assert orders.acked == [7, 8] and orders.failed == []
    assert DEMO_CODE not in caplog.text and "DEMO-NOT-ACTIVATABLE" not in caplog.text


async def test_outbox_telegram_errors_are_returned_for_retry_or_marked_permanent():
    class UserIsBlockedError(Exception):
        pass

    orders = FakeOrders()
    orders.outbox = [_install_item(9)]
    await _shop("GE", orders).deliver_pending(FakeTelegram(fail_with=TimeoutError("flood")))
    orders.outbox = [_install_item(10)]
    await _shop("GE", orders).deliver_pending(FakeTelegram(fail_with=UserIsBlockedError()))
    assert orders.failed == [(9, "TimeoutError", False), (10, "UserIsBlockedError", True)] and orders.acked == []


async def test_poller_is_a_noop_when_off_and_never_raises_when_on():
    await run_esim_delivery_poller(None, FakeTelegram())                 # returns at once
    import asyncio
    orders = FakeOrders(down=True)
    shop = _shop("GE", orders)
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(0.05)
        stop.set()

    shop.settings = type(shop.settings)(**{**shop.settings.__dict__, "poll_interval_seconds": 0.01})
    await asyncio.gather(run_esim_delivery_poller(shop, FakeTelegram(), stop=stop), stopper())
