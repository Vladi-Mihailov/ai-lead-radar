"""Отдельный eSIM-бот (reader/esim_bot, @eSIM_AM_GE_TR_bot), его systemd-юнит и scripts/esim_bot_profile.py.

Проверяет: куда уходит каждое сообщение (команды, страна из ссылки, заказ менеджера, e-mail для чека, вопрос, длинный
вопрос); два быстрых сообщения и двойное нажатие не дают двух запросов и двух заказов, и ни одно сообщение не пропадает
молча; сбой сервиса; закрытый бот и группы; выдачу и ответ оператора; запуск, остановку и неверные настройки; журнал без
токена, слов клиента, e-mail и кодов. Реальный Telegram, сервис заказов и токены не используются.
"""

import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from telethon.errors import AccessTokenInvalidError, ApiIdInvalidError
from telethon.tl import types

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import esim_bot_profile as profile  # noqa: E402
from reader.esim_bot import main as main_module  # noqa: E402
from reader.esim_bot.shop import (  # noqa: E402
    CLOSED_TEXT,
    CUT_TEXT,
    FILE_DROPPED_TEXT,
    LINE,
    MAX_LINES,
    NOT_TAKEN_TEXT,
    TOO_FAST_TEXT,
    UNAVAILABLE_TEXT,
    WORDS_ONLY_TEXT,
    build_esim_bot,
    register,
)
from reader.esim_shop.shop import BUSY_TOAST, NOT_AVAILABLE_TOAST  # noqa: E402
from reader.settings import ConfigError  # noqa: E402
from test_esim_shop import (  # noqa: E402
    CLAIM_CODE,
    DEMO_CODE,
    STRANGER,
    USER,
    FakeCallbackEvent,
    FakeMessageEvent,
    FakeOrders,
    FakeTelegram,
)

KEY = "es-bot-key-0123456789abcdef"
TOKEN = "1234567890" + ":" + "AbCdE-_" * 5              # выдуманный; собран из частей, чтобы в файле не было похожего на токен
ENV = {"ESIMBOT_ESIM_ENABLED": "1", "ESIMBOT_ESIM_PUBLIC": "1", "ESIMBOT_ESIM_API_KEY": KEY,
       "ESIM_ORDERS_URL": "http://127.0.0.1:18190"}
SECRETS = {"ESIMBOT_TOKEN": TOKEN, "TELEGRAM_API_ID": "12345", "TELEGRAM_API_HASH": "0123456789abcdef-hash"}
ORDER = "0" * 32
BUY, EMAIL_TO = "esim:@GE:c:1_7:269", f"esim:em:@GE:{ORDER}"
QUESTION = "Можно ли раздать интернет на ноутбук?"
LONG = " ".join(f"Слово{n}" for n in range(60))         # 3 строки


def screen(text: str, kind: str | None = None, action: str = "") -> dict:
    return {"text": text, "buttons": [], "input": {"kind": kind, "action": action} if kind else None}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Orders(FakeOrders):
    """Запрос оператору ведёт себя как в сервисе: «op:1» и строки запроса отвечают экраном запроса №7."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.gate = asyncio.Event()
        self.gate.set()
        self.running = self.peak = 0
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._gated))
        for action in ("esim:em:op:1", "esim:em:a:7"):
            self.screens[action] = screen("Запрос №7 у оператора", "text", "esim:em:a:7")
        self.screens["esim:op"] = screen("Напишите вопрос", "text", "esim:em:op:1")
        self.screens[BUY] = screen("Куда прислать чек?", "email", EMAIL_TO)

    async def _gated(self, request):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await self.gate.wait()
            await asyncio.sleep(0)
            return self._handle(request)
        finally:
            self.running -= 1

    def said(self) -> list[tuple[str, str | None]]:
        return [(b["action"], b.get("text")) for p, b, _ in self.requests if p == "/v1/ui/action"]


def make(env=None, **kw):
    orders, clock = Orders(**kw), Clock()
    return build_esim_bot(env or ENV, http=orders.http, clock=clock), orders, clock


async def say(shop, text="", *, user=USER, media=None):
    event = FakeMessageEvent(text, user)
    event.message = SimpleNamespace(media=media)
    await shop.handle_message(event)
    return event


async def press(shop, data: str, *, user=USER):
    event = FakeCallbackEvent(data.encode(), user)
    await shop.handle_callback(event)
    return event


def texts(event) -> list[str]:
    return [c[1] for c in event.calls if c[0] in ("respond", "edit")]


def toasts(event) -> list[str]:
    return [c[1][0] for c in event.calls if c[0] == "answer"]


async def settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


# --- настройки ------------------------------------------------------------------------------------


async def test_the_service_gets_our_key_and_features():
    shop, orders, _ = make()
    await say(shop, "/start")
    path, body, headers = orders.requests[0]
    assert headers["x-api-key"] == KEY and headers["host"] == "127.0.0.1:18190"
    assert body == {"user_id": USER, "chat_id": USER, "username": "client_demo", "action": "esim:m",
                    "features": ["url_buttons", "text_input", "free_text"]}


@pytest.mark.parametrize("change", [
    {"ESIMBOT_ESIM_ENABLED": ""}, {"ESIMBOT_ESIM_PUBLIC": ""}, {"ESIMBOT_ESIM_API_KEY": "short-key"},
    {"ESIMBOT_ESIM_API_KEY": ""}, {"ESIM_ORDERS_URL": "https://orders.example.com"},
    {"ESIMBOT_ESIM_ALLOWED_IDS": "12, abc"}, {"ESIMBOT_ESIM_STARS": "1"}])
def test_wrong_settings_stop_the_bot(change):
    with pytest.raises(ConfigError) as caught:
        build_esim_bot({**ENV, **change})
    assert KEY not in str(caught.value) and "short-key" not in str(caught.value)


def test_settings_of_the_fines_bots_do_not_open_this_one():
    with pytest.raises(ConfigError):
        build_esim_bot({"GESHTRAFBOT_ESIM_ENABLED": "1", "GESHTRAFBOT_ESIM_PUBLIC": "1", "GESHTRAFBOT_ESIM_API_KEY": KEY})


# --- куда уходит сообщение --------------------------------------------------------------------------


@pytest.mark.parametrize("text, action", [
    ("/start", "esim:m"), ("/start ge", "esim:@GE:m"), ("/start AM", "esim:@AM:m"), ("/start tr", "esim:@TR:m"),
    ("/start ge_3_15", "esim:@GE:p:3_15"), ("/start TR_20_30", "esim:@TR:p:20_30"), ("/start am_10_30", "esim:@AM:p:10_30"),
    ("/start@eSIM_AM_GE_TR_bot ge_1_7", "esim:@GE:p:1_7"),
    ("/start ge_3", "esim:m"), ("/start ge_3_", "esim:m"), ("/start ge_3_15_9", "esim:m"), ("/start ge_1000_7", "esim:m"),
    ("/start ge_a_7", "esim:m"), ("/start us_3_15", "esim:m"), ("/start 3_15", "esim:m"), ("/start ge_3_15 x", "esim:m"),
    ("/start@eSIM_AM_GE_TR_bot", "esim:m"), ("/start promo", "esim:m"), (f"/start esim_{CLAIM_CODE}", f"esim:claim:{CLAIM_CODE}"),
    ("/my", "esim:my"), ("/help", "esim:info"), ("/HELP", "esim:info"), ("/operator", "esim:op"), ("/support", "esim:op"),
    ("/privacy", "esim:info"), ("/unknown", "esim:m")])
async def test_commands(text, action):
    shop, orders, _ = make()
    event = await say(shop, text)
    assert orders.said() == [(action, None)] and len(texts(event)) == 1


@pytest.mark.parametrize("text", ["Армения", QUESTION, "AA123BB", "34 ABC 123", "ℹ️ Помощь", "📶 Интернет в Грузии", "buyer@example.com", "👍"])
async def test_any_other_text_is_for_the_service(text):
    shop, orders, _ = make()
    event = await say(shop, text)
    assert orders.said() == [("esim:em:op", text)] and len(texts(event)) == 1


async def test_a_question_and_its_continuation_are_one_request():
    shop, orders, _ = make()
    for text in ("/operator", QUESTION, "И на телевизор?"):
        await say(shop, text)
    assert orders.said() == [("esim:op", None), ("esim:em:op:1", QUESTION), ("esim:em:a:7", "И на телевизор?")]


@pytest.mark.parametrize("text", ["/operator Не приходит код", "/support\nНе приходит код", "/operator@eSIM_AM_GE_TR_bot  Не приходит код"])
async def test_a_question_typed_right_after_the_command(text):
    shop, orders, _ = make()
    await say(shop, text)
    assert orders.said() == [("esim:em:op:1", "Не приходит код")]


async def test_a_button_ends_the_wait_for_a_question():
    shop, orders, _ = make()
    await say(shop, "/operator")
    await press(shop, "esim:my")
    await say(shop, "Грузия")
    assert orders.said()[-1] == ("esim:em:op", "Грузия")


@pytest.mark.parametrize("typed", ["buyer@example.com", "buyer@examplecom", "buyer.example.com", "buyer @ example.com", "+7 999 123-45-67"])
async def test_an_address_goes_to_the_order_even_mistyped(typed):
    shop, orders, _ = make()
    await press(shop, BUY)
    await say(shop, typed)
    assert orders.said() == [(BUY, None), (EMAIL_TO, typed)]


async def test_after_a_mistake_the_order_still_waits_and_then_does_not():
    shop, orders, _ = make()
    await press(shop, BUY)
    orders.screens[EMAIL_TO] = screen("Проверьте адрес", "email", EMAIL_TO)
    await say(shop, "buyer@")
    orders.screens[EMAIL_TO] = screen("Счёт")
    await say(shop, "buyer@example.com")
    await say(shop, "second@example.com")
    assert [a for a, _ in orders.said()] == [BUY, EMAIL_TO, EMAIL_TO, "esim:em:op"]


async def test_a_question_in_between_does_not_lose_the_order():
    shop, orders, _ = make()
    await press(shop, BUY)
    await say(shop, "А можно без чека?")
    await say(shop, "/help")
    await say(shop, "buyer@example.com")
    assert orders.said()[1:] == [("esim:em:op", "А можно без чека?"), ("esim:info", None), (EMAIL_TO, "buyer@example.com")]


async def test_the_order_waits_for_an_hour():
    shop, orders, clock = make()
    await press(shop, BUY)
    clock.now += 3601
    await say(shop, "buyer@example.com")
    assert orders.said()[-1][0] == "esim:em:op"


# --- длинный вопрос -----------------------------------------------------------------------------------


async def test_a_long_question_reaches_the_operator_whole():
    shop, orders, _ = make()
    event = await say(shop, LONG)
    assert [a for a, _ in orders.said()] == ["esim:em:op:1", "esim:em:a:7", "esim:em:a:7"]
    assert " ".join(t for _, t in orders.said()) == LONG and all(len(t) <= LINE for _, t in orders.said())
    assert texts(event) == ["Запрос №7 у оператора"]


async def test_a_long_answer_keeps_its_topic_or_goes_to_a_person():
    shop, orders, _ = make()
    topic = f"esim:em:@AM:q:pay:o:{ORDER}"
    orders.screens["esim:my"] = screen("Что случилось?", "text", topic)
    orders.screens[topic] = screen("Запрос №8", "text", "esim:em:@AM:a:8")
    orders.screens["esim:em:@AM:a:8"] = orders.screens[topic]
    await say(shop, "/my")
    await say(shop, LONG)
    assert [a for a, _ in orders.said()[1:]] == [topic, "esim:em:@AM:a:8", "esim:em:@AM:a:8"]
    orders.requests.clear()
    orders.screens[topic] = screen("Подсказка", "text", "esim:em:q:other:m")      # не запрос: сказано одно начало
    await say(shop, "/my")
    await say(shop, LONG)
    assert [a for a, _ in orders.said()[1:]] == [topic, "esim:em:op:1", "esim:em:a:7", "esim:em:a:7"]
    assert " ".join(t for _, t in orders.said()[2:]) == LONG


async def test_too_long_is_said_so():
    shop, orders, _ = make()
    event = await say(shop, "слово " * 400)
    assert len(orders.said()) == MAX_LINES and texts(event) == ["Запрос №7 у оператора", CUT_TEXT]


async def test_the_service_falls_in_the_middle_of_a_long_question():
    shop, orders, _ = make()
    orders.screens["esim:em:a:7"] = {"text": None}                                 # ответ не по контракту = сбой
    event = await say(shop, LONG)
    assert len(orders.said()) == 2 and texts(event) == ["Запрос №7 у оператора", CUT_TEXT]


# --- без слов ------------------------------------------------------------------------------------------


async def test_an_album_gets_one_request_to_write_in_words():
    shop, orders, clock = make()
    photo = types.MessageMediaPhoto()
    album = [await say(shop, media=photo) for _ in range(5)]
    assert [texts(e) for e in album] == [[WORDS_ONLY_TEXT], [], [], [], []]
    assert texts(await say(shop, media=photo, user=STRANGER)) == [WORDS_ONLY_TEXT]
    clock.now += 11
    assert texts(await say(shop, media=photo)) == [WORDS_ONLY_TEXT] and not orders.requests


async def test_words_under_a_photo_are_passed_on():
    shop, orders, _ = make()
    event = await say(shop, "Вот такая ошибка", media=types.MessageMediaPhoto())
    assert orders.said() == [("esim:em:op", "Вот такая ошибка")] and texts(event)[-1] == FILE_DROPPED_TEXT
    link = await say(shop, "https://example.com что это?", media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)))
    assert FILE_DROPPED_TEXT not in texts(link)


# --- быстрые сообщения и двойные нажатия ------------------------------------------------------------------


async def test_two_quick_messages_are_one_request_in_the_right_order():
    shop, orders, _ = make()
    await say(shop, "/operator")
    first, second = await asyncio.gather(say(shop, QUESTION), say(shop, "Ответьте, пожалуйста"))
    assert orders.said()[1:] == [("esim:em:op:1", QUESTION), ("esim:em:a:7", "Ответьте, пожалуйста")]
    assert orders.peak == 1 and texts(first) and texts(second)


async def test_a_double_tap_is_one_order():
    shop, orders, _ = make()
    first, second = await asyncio.gather(press(shop, BUY), press(shop, BUY))
    assert orders.said() == [(BUY, None)] and toasts(second) == [BUSY_TOAST] and texts(first) and not texts(second)
    await press(shop, BUY)
    assert len(orders.said()) == 2                                                  # а не заблокирован навсегда


async def test_a_button_while_a_message_is_in_work():
    shop, orders, _ = make()
    orders.gate.clear()
    typing = asyncio.create_task(say(shop, QUESTION))
    await settle()
    tap = await press(shop, BUY)
    assert toasts(tap) == [BUSY_TOAST]
    other = asyncio.create_task(say(shop, "/start", user=STRANGER))                  # другой клиент не ждёт
    await settle()
    assert orders.peak == 2
    orders.gate.set()
    await asyncio.gather(typing, other)
    assert sorted(a for a, _ in orders.said()) == ["esim:em:op", "esim:m"]


async def test_nothing_is_lost_silently():
    shop, orders, _ = make()
    events = await asyncio.gather(*(say(shop, f"вопрос {n}") for n in range(6)))
    taken = [t for _, t in orders.said()]
    assert taken == [f"вопрос {n}" for n in range(4)]
    assert [texts(e) == [TOO_FAST_TEXT] for e in events] == [False] * 4 + [True] * 2
    await say(shop, "вопрос 7")
    assert orders.said()[-1][1] == "вопрос 7" and not shop._turns.active


# --- сбой, закрытый бот, чужие чаты -------------------------------------------------------------------------


async def test_the_service_is_down():
    shop, orders, _ = make(down=True)
    for event in (await say(shop, "/start"), await press(shop, "esim:my")):
        kind, text, buttons, _ = event.calls[-1]
        assert text == UNAVAILABLE_TEXT and buttons[0][0].data == b"esim:m"
    assert texts(await say(shop, QUESTION)) == [NOT_TAKEN_TEXT] == texts(await say(shop, LONG))


async def test_a_failure_keeps_the_order_waiting():
    shop, orders, _ = make()
    await press(shop, BUY)
    orders.down = True
    assert texts(await say(shop, "buyer@example.com")) == [NOT_TAKEN_TEXT]
    orders.down = False
    await say(shop, "buyer@example.com")
    assert orders.said()[-1] == (EMAIL_TO, "buyer@example.com")


async def test_a_closed_bot():
    shop, orders, _ = make({**ENV, "ESIMBOT_ESIM_PUBLIC": "", "ESIMBOT_ESIM_ALLOWED_IDS": str(USER)})
    assert texts(await say(shop, "/start", user=STRANGER)) == [CLOSED_TEXT]
    assert toasts(await press(shop, BUY, user=STRANGER)) == [NOT_AVAILABLE_TOAST] and not orders.requests
    assert texts(await say(shop, "/start")) != [CLOSED_TEXT]
    orders.screens["esim:m"] = {**screen("Раздел пока недоступен."), "hidden": True}
    assert texts(await say(shop, "/start")) == [CLOSED_TEXT] == texts(await say(shop, "/my"))


def test_our_texts_do_not_talk_about_fines():
    for text in (UNAVAILABLE_TEXT, NOT_TAKEN_TEXT, CLOSED_TEXT, WORDS_ONLY_TEXT, FILE_DROPPED_TEXT, CUT_TEXT, TOO_FAST_TEXT):
        assert "штраф" not in text.lower() and len(text) < 120


async def test_groups_are_ignored():
    shop, orders, _ = make()
    message, tap = FakeMessageEvent("/start"), FakeCallbackEvent(b"esim:m")
    for event in (message, tap):
        event.is_private = False
    await shop.handle_message(message)
    await shop.handle_callback(tap)
    telegram = FakeTelegram()
    register(telegram, shop)
    for _, builder in telegram.handlers:
        assert not builder.func(message) and builder.func(FakeMessageEvent("/start"))
    assert not orders.requests and not message.calls and not tap.calls


async def test_somebody_elses_button():
    shop, orders, _ = make()
    assert toasts(await press(shop, "checknow:1")) == [NOT_AVAILABLE_TOAST] and not orders.requests


# --- доставка -------------------------------------------------------------------------------------------------


async def test_the_operators_answer_and_the_reply_to_it():
    shop, orders, _ = make()
    telegram = FakeTelegram()
    orders.outbox = [{"delivery_id": 5, "chat_id": USER, "kind": "message", "text": "Да, можно.",
                      "input": {"kind": "text", "action": "esim:em:a:7"}}]
    assert await shop.deliver_pending(telegram) == 1 and orders.acked == [5]
    assert telegram.sent == [("text", USER, "Да, можно.", None)]
    await say(shop, "Спасибо, а на телевизор?")
    assert orders.said() == [("esim:em:a:7", "Спасибо, а на телевизор?")]


# --- журнал -----------------------------------------------------------------------------------------------------


async def test_nothing_private_in_the_journal(caplog):
    caplog.set_level(logging.DEBUG)
    shop, orders, _ = make()
    telegram = FakeTelegram()
    register(telegram, shop)
    (on_message, _), (on_button, _) = telegram.handlers

    class Broken(FakeCallbackEvent):
        async def respond(self, text, **_):
            raise RuntimeError(f"{DEMO_CODE} {self.raw_text}")

        edit = respond

    for text in (QUESTION, "buyer@example.com", f"/start esim_{CLAIM_CODE}"):
        event = Broken(b"esim:my")
        event.raw_text = text
        await on_message(event)
    await on_button(Broken(f"esim:claim:{CLAIM_CODE}".encode()))
    orders.down = True
    await on_message(FakeMessageEvent(QUESTION))
    logging.getLogger("reader.esim_bot.shop").warning("код %s", DEMO_CODE)
    assert caplog.text.count("не обработано (RuntimeError)") == 3 and "кнопка не обработана (RuntimeError)" in caplog.text
    for secret in (QUESTION, "buyer@", CLAIM_CODE, DEMO_CODE, KEY, "Traceback"):
        assert secret not in caplog.text


# --- запуск и остановка --------------------------------------------------------------------------------------------


def test_secrets_come_only_from_the_environment():
    assert main_module.read_secrets(SECRETS) == (TOKEN, 12345, SECRETS["TELEGRAM_API_HASH"])
    for name in SECRETS:
        with pytest.raises(ConfigError, match=name):
            main_module.read_secrets({**SECRETS, name: " "})
    for name, value in (("ESIMBOT_TOKEN", "my-secret-token"), ("TELEGRAM_API_ID", "my-secret-id")):
        with pytest.raises(ConfigError, match=name) as caught:
            main_module.read_secrets({**SECRETS, name: value})
        assert value not in str(caught.value)


class FakeClient(FakeTelegram):
    """TelegramClient процесса: start() отвечает ошибкой или успехом, связь держится, пока её не оборвут."""
    start_error: Exception | None = None
    instances: list["FakeClient"] = []

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.args, self.kwargs, self.token = args, kwargs, None
        self.gone = asyncio.Event()
        self.disconnected = False
        FakeClient.instances.append(self)

    async def start(self, *, bot_token):
        self.token = bot_token
        if self.start_error is not None:
            raise self.start_error

    async def get_me(self):
        return SimpleNamespace(username="eSIM_AM_GE_TR_bot", id=1)

    async def run_until_disconnected(self):
        await self.gone.wait()

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
def process(monkeypatch, tmp_path):
    """run() со своими Telegram и сервисом; возвращает сервис."""
    orders = Orders()
    monkeypatch.setattr(FakeClient, "instances", [])
    monkeypatch.setattr(FakeClient, "start_error", None)
    monkeypatch.setattr(main_module, "TelegramClient", FakeClient)
    monkeypatch.setattr(main_module, "SESSION_PATH", tmp_path / "sessions" / "esimbot")
    monkeypatch.setattr(main_module, "build_esim_bot", lambda env: build_esim_bot(env, http=orders.http))
    return orders


async def test_a_disconnect_is_an_error_for_systemd(process, caplog):
    caplog.set_level(logging.INFO)
    running = asyncio.create_task(main_module.run({**ENV, **SECRETS}))
    while not FakeClient.instances or FakeClient.instances[0].token is None:
        await asyncio.sleep(0)
    client = FakeClient.instances[0]
    assert client.token == TOKEN and client.kwargs == {"catch_up": True} and len(client.handlers) == 2
    await settle()
    client.gone.set()
    with pytest.raises(ConnectionError):
        await running
    assert client.disconnected and process.http.is_closed
    assert "@eSIM_AM_GE_TR_bot подключён" in caplog.text and TOKEN not in caplog.text and KEY not in caplog.text


async def test_a_stop_lets_the_answer_finish(process):
    shop, client, stop = build_esim_bot(ENV, http=process.http), FakeClient(), asyncio.Event()
    working = asyncio.create_task(main_module.work(client, shop, stop))
    await settle()
    process.gate.clear()
    answer = asyncio.create_task(say(shop, QUESTION))
    await settle()
    stop.set()
    await asyncio.sleep(0.1)
    assert not working.done()
    process.gate.set()
    await asyncio.wait_for(working, 5)
    assert texts(await answer) and not shop._turns.active


async def test_a_wrong_key_or_token_stops_the_start(process, monkeypatch):
    for error, name in ((AccessTokenInvalidError(None), "ESIMBOT_TOKEN"), (ApiIdInvalidError(None), "TELEGRAM_API_ID")):
        monkeypatch.setattr(FakeClient, "start_error", error)
        process.http = httpx.AsyncClient(transport=httpx.MockTransport(process._gated))
        with pytest.raises(ConfigError, match=name) as caught:
            await main_module.run({**ENV, **SECRETS})
        assert TOKEN not in str(caught.value) and FakeClient.instances[-1].disconnected
    process.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(401)))
    with pytest.raises(ConfigError, match="ESIMBOT_ESIM_API_KEY"):
        await main_module.run({**ENV, **SECRETS})
    assert FakeClient.instances[-1].token is None


def test_the_process_says_what_is_wrong_and_is_not_restarted(monkeypatch, capsys):
    for name in (*ENV, *SECRETS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main_module, "load_dotenv", lambda: None)
    monkeypatch.setenv("ESIMBOT_TOKEN", TOKEN)
    with pytest.raises(SystemExit) as caught:
        main_module.main()
    error = capsys.readouterr().err
    unit = (PROJECT_ROOT / "deploy" / "ai-lead-radar-esimbot.service").read_text(encoding="utf-8")
    assert caught.value.code == 78 and "RestartPreventExitStatus=78" in unit
    assert "Ошибка запуска" in error and "TELEGRAM_API_ID" in error and TOKEN not in error


def test_the_unit():
    unit = (PROJECT_ROOT / "deploy" / "ai-lead-radar-esimbot.service").read_text(encoding="utf-8")
    assert "\nEnvironmentFile=/etc/ai-lead-radar/esim-bot.env\n" in unit and "-m reader.esim_bot.main\n" in unit
    assert all(f"#   {name}=" in unit for name in (*ENV, "ESIMBOT_TOKEN"))
    assert all(name in unit for name in SECRETS)


def test_no_token_in_the_repository():
    files = [*(PROJECT_ROOT / "reader" / "esim_bot").glob("*.py"), PROJECT_ROOT / "deploy" / "ai-lead-radar-esimbot.service",
             PROJECT_ROOT / "scripts" / "esim_bot_profile.py", Path(__file__)]
    assert len(files) == 6
    for file in files:
        assert not re.search(r"\d{6,}:[A-Za-z0-9_-]{20,}", file.read_text(encoding="utf-8")), file.name


# --- профиль бота ------------------------------------------------------------------------------------------------------


class FakeBotApi:
    def __init__(self, username=profile.USERNAME, stubborn=False, **now):
        self.username, self.stubborn, self.written = username, stubborn, []
        self.now = {"name": "", "description": "", "short_description": "", "commands": [], **now}

    def __call__(self, request):
        token, method = request.url.path.removeprefix("/bot").split("/")
        assert token == TOKEN and request.url.host == "api.telegram.org"
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "username": self.username}})
        for _, getter, setter, key, _ in profile.PROFILE:
            if method == getter:
                result = self.now[key] if key == "commands" else {key: self.now[key]}
                return httpx.Response(200, json={"ok": True, "result": result})
            if method == setter:
                self.written.append(method)
                if not self.stubborn:
                    self.now.update(json.loads(request.content))
                return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, json={"ok": False, "error_code": 404, "description": "Not Found"})


@pytest.fixture
def run_profile(monkeypatch, capsys, caplog):
    def call(api, *args) -> tuple[int, str]:
        monkeypatch.setenv("ESIMBOT_TOKEN", TOKEN)
        caplog.set_level(logging.DEBUG, logger="httpx")
        code = profile.main(list(args), transport=httpx.MockTransport(api))
        shown = capsys.readouterr()
        assert TOKEN not in shown.out + shown.err + caplog.text
        return code, shown.out
    return call


def test_the_profile_changes_only_what_differs(run_profile):
    api = FakeBotApi(name=profile.NAME, commands=[{"command": "start", "description": "Старое"}])
    code, out = run_profile(api)
    assert code == 0 and api.written == ["setMyDescription", "setMyShortDescription", "setMyCommands"]
    assert api.now == {"name": profile.NAME, "description": profile.DESCRIPTION, "short_description": profile.SHORT,
                       "commands": profile.COMMANDS}
    assert "имя" not in out and run_profile(api) == (0, "всё уже так, как нужно\n") and len(api.written) == 3


def test_the_profile_can_only_be_looked_at(run_profile):
    api = FakeBotApi(name="Старое имя")
    code, out = run_profile(api, "--show")
    assert code == 0 and "Старое имя" in out and "отличается" in out and not api.written


def test_the_profile_of_another_bot_is_not_touched(run_profile):
    for args in ((), ("--show",)):
        api = FakeBotApi(username="ProtocolGEbot")
        code, out = run_profile(api, *args)
        assert code == 1 and "другого бота" in out and not api.written


def test_a_refused_name_leaves_the_rest_in_place(run_profile):
    class NameLimit(FakeBotApi):
        def __call__(self, request):
            if request.url.path.endswith("/setMyName"):
                return httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 9"})
            return super().__call__(request)
    api = NameLimit()
    assert run_profile(api) == (1, "ошибка: setMyName: 429 Too Many Requests: retry after 9\n")
    assert api.now["description"] == profile.DESCRIPTION and api.now["commands"] == profile.COMMANDS


def test_errors_of_the_profile(run_profile, tmp_path):
    assert run_profile(FakeBotApi(stubborn=True))[0] == 1

    def down(request):
        raise httpx.ConnectError(f"no route to {request.url}", request=request)
    assert run_profile(down) == (1, "ошибка: getMe: нет ответа Telegram (ConnectError)\n")
    (tmp_path / "empty.env").write_text("OTHER=1\n", encoding="utf-8")
    assert run_profile(FakeBotApi(), "--env-file", str(tmp_path / "empty.env"))[0] == 1


def test_the_profile_fits_the_limits_of_telegram():
    assert len(profile.NAME) <= 64 and len(profile.SHORT) <= 120 and len(profile.DESCRIPTION) <= 512
    assert profile.NAME == "eSIM: Грузия, Армения, Турция"
    assert [(c["command"], c["description"]) for c in profile.COMMANDS] == [
        ("start", "Выбрать страну"), ("my", "Мои eSIM"), ("help", "Справка"), ("operator", "Написать оператору")]
