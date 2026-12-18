"""Ядро MAX-ботов (reader/max_bot/): HTTP-клиент Bot API на mock-ответах,
разбор апдейтов, клавиатуры, перевод разметки, дедуп повторной доставки
webhook, настройки и выключатель из окружения, список допуска, изоляция
MAX от процесса Telegram-бота (перезапуск, проверка webhook-подписки).

Сеть не используется: httpx.MockTransport и aiohttp TestServer."""

import asyncio
import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from reader.max_bot import keyboards  # noqa: E402
from reader.max_bot.api import MaxApi, MaxApiError, MaxRateLimitedError  # noqa: E402
from reader.max_bot.formatting import split_text, telethon_md_to_html  # noqa: E402
from reader.max_bot.runtime import (  # noqa: E402
    SECRET_HEADER,
    MaxDispatcher,
    MaxResponder,
    Reply,
    build_webhook_app,
    embedded_max_bot_config,
    run_embedded_max_bot,
    run_supervised,
    watch_webhook_subscription,
)
from reader.max_bot.settings import MaxConfigError, load_max_bot_config, max_bot_enabled  # noqa: E402
from reader.max_bot.storage import MaxBotStorage  # noqa: E402
from reader.max_bot.updates import MaxUser, parse_update  # noqa: E402

_TOKEN = "test-token-not-real"
_USER = 7001


async def _no_sleep(_seconds):
    pass


def _api(handler) -> MaxApi:
    client = httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=httpx.MockTransport(handler))
    return MaxApi(_TOKEN, client=client, sleep=_no_sleep)


def _message_update(text, *, mid="mid-1", user_id=_USER, chat_type="dialog"):
    return {
        "update_type": "message_created", "timestamp": 1764000000000,
        "message": {
            "sender": {"user_id": user_id, "first_name": "Анна", "username": "anna"},
            "recipient": {"chat_id": 555, "chat_type": chat_type},
            "body": {"mid": mid, "text": text},
        },
    }


def _callback_update(payload, *, callback_id="cb-1", user_id=_USER):
    return {
        "update_type": "message_callback", "timestamp": 1764000000001,
        "callback": {"callback_id": callback_id, "payload": payload, "user": {"user_id": user_id}},
        "message": {"recipient": {"chat_id": 555, "chat_type": "dialog"}, "body": {"mid": "mid-kb"}},
    }


# ---- HTTP-клиент ----


async def test_token_goes_only_to_the_authorization_header_and_text_is_sent_as_html():
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers.get("Authorization")
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"body": {"mid": "m-77"}}})

    api = _api(handler)
    keyboard = keyboards.attachments([[keyboards.callback("OK", "ge:menu")]])
    mid = await api.send_message(user_id=_USER, text="<b>x</b>", attachments=keyboard)

    assert mid == "m-77"
    assert seen["auth"] == _TOKEN
    assert _TOKEN not in seen["url"] and "access_token" not in seen["url"]
    assert "user_id=7001" in seen["url"]
    assert seen["body"]["format"] == "html"
    assert seen["body"]["attachments"][0]["type"] == "inline_keyboard"
    assert _TOKEN not in repr(api)


async def test_rate_limit_is_retried_and_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, json={"code": "too.many.requests", "message": "slow down"})
        return httpx.Response(200, json={"message": {"body": {"mid": "ok"}}})

    assert await _api(handler).send_message(user_id=_USER, text="hi") == "ok"
    assert len(calls) == 3


async def test_persistent_rate_limit_raises_without_endless_retries():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"code": "too.many.requests"})

    with pytest.raises(MaxRateLimitedError):
        await _api(handler).send_message(user_id=_USER, text="hi")
    assert len(calls) == 3


async def test_server_error_is_not_retried_because_sending_is_not_idempotent():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(MaxApiError) as raised:
        await _api(handler).send_message(user_id=_USER, text="hi")
    assert raised.value.status == 500
    assert len(calls) == 1


async def test_success_false_in_a_200_answer_is_an_error():
    def handler(request):
        return httpx.Response(200, json={"success": False, "code": "not.found", "message": "Resource not found"})

    with pytest.raises(MaxApiError) as raised:
        await _api(handler).edit_message("mid-1", text="x")
    assert raised.value.code == "not.found"
    assert not raised.value.recipient_unavailable  # сообщение не найдено — не «заблокировал бота»


async def test_platform_wide_403_or_404_does_not_mark_users_blocked():
    for status, body in ((403, {"code": "access.denied", "message": "bot disabled"}), (404, {"message": "no route"}),
                         (403, None)):
        def handler(request, status=status, body=body):
            return httpx.Response(status, json=body) if body is not None else httpx.Response(status)

        with pytest.raises(MaxApiError) as raised:
            await _api(handler).send_message(user_id=_USER, text="hi")
        assert not raised.value.recipient_unavailable


async def test_request_keeps_the_5_second_connect_timeout():
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"message": {"body": {"mid": "m"}}})

    await _api(handler).send_message(user_id=_USER, text="hi")
    assert seen[0]["connect"] == 5.0 and seen[0]["read"] == 15.0


def test_httpx_request_lines_to_max_are_hidden_from_the_log():
    from reader.max_bot.api import _HTTPX_FILTER

    MaxApi(_TOKEN, client=httpx.AsyncClient(), base_url="https://platform-api2.max.ru")

    def record(url):
        return logging.LogRecord("httpx", logging.INFO, __file__, 1, 'HTTP Request: %s %s "%s"', ("POST", url, "200"),
                                 None)

    assert not _HTTPX_FILTER.filter(record(f"https://platform-api2.max.ru/messages?user_id={_USER}"))
    assert _HTTPX_FILTER.filter(record("http://10.50.0.2:8767/kgm/submit"))


async def test_blocked_user_and_transport_errors_are_reported():
    def blocked(request):
        return httpx.Response(403, json={"code": "chat.denied", "message": "denied"})

    with pytest.raises(MaxApiError) as raised:
        await _api(blocked).send_message(user_id=_USER, text="hi")
    assert raised.value.recipient_unavailable

    def broken(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(MaxApiError) as raised:
        await _api(broken).send_message(user_id=_USER, text="hi")
    assert raised.value.status is None and raised.value.code == "transport"


async def test_too_long_text_is_rejected_before_any_request():
    def handler(request):
        raise AssertionError("запроса быть не должно")

    with pytest.raises(ValueError):
        await _api(handler).send_message(user_id=_USER, text="x" * 4001)


async def test_callback_answer_edit_and_polling_shapes():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/updates":
            return httpx.Response(200, json={"updates": [{"update_type": "bot_started"}], "marker": 42})
        return httpx.Response(200, json={"success": True})

    api = _api(handler)
    await api.answer_callback("cb-9", message={"text": "new", "attachments": []})
    await api.edit_message("mid-5", text="edited", attachments=[])
    updates, marker = await api.get_updates(marker=41, timeout=1)

    answer, edit, poll = requests
    assert answer.url.params["callback_id"] == "cb-9"
    assert json.loads(answer.content)["message"]["text"] == "new"
    assert edit.method == "PUT" and edit.url.params["message_id"] == "mid-5"
    assert json.loads(edit.content)["attachments"] == []
    assert poll.url.params["marker"] == "41"
    assert marker == 42 and updates == [{"update_type": "bot_started"}]


# ---- апдейты ----


def test_parse_message_callback_and_start_updates():
    message = parse_update(_message_update("AA111BB"))
    assert message.kind == "message" and message.user.user_id == _USER and message.text == "AA111BB"
    assert message.dedup_key == "m:mid-1" and message.is_private

    callback = parse_update(_callback_update("ge:cars"))
    assert callback.kind == "callback" and callback.payload == "ge:cars"
    assert callback.callback_id == "cb-1" and callback.message_id == "mid-kb"
    # Ключ нажатия — callback_id + момент нажатия (см. test_second_press_of_the_same_button_is_not_dropped).
    assert callback.dedup_key == "c:cb-1:1764000000001"

    started = parse_update({"update_type": "bot_started", "timestamp": 5, "chat_id": 1, "user": {"user_id": 3},
                            "payload": "promo"})
    assert started.kind == "started" and started.payload == "promo" and started.dedup_key == "bot_started:3:5"


def test_group_messages_are_not_private_and_garbage_is_ignored():
    assert not parse_update(_message_update("hi", chat_type="chat")).is_private
    assert parse_update({"foo": 1}) is None
    assert parse_update({"update_type": "user_added", "timestamp": 1}).kind == "other"


# ---- клавиатуры и разметка ----


def test_keyboard_limits_are_enforced():
    attachment = keyboards.to_attachment([[keyboards.callback("A", "x"), keyboards.link("B", "https://t.me/x")]])
    assert attachment["payload"]["buttons"][0][1] == {"type": "link", "text": "B", "url": "https://t.me/x"}
    with pytest.raises(ValueError):
        keyboards.to_attachment([[keyboards.callback("A", "x" * 1025)]])
    with pytest.raises(ValueError):
        keyboards.to_attachment([[keyboards.link(str(i), "https://t.me/x") for i in range(4)]])
    assert keyboards.to_attachment(None) is None


def test_telethon_markdown_becomes_escaped_html():
    html = telethon_md_to_html("**AB**123 <script> & [оплата](https://t.me/x?a=1&b=2) __курсив__ `код`")
    assert html == (
        '<b>AB</b>123 &lt;script&gt; &amp; <a href="https://t.me/x?a=1&amp;b=2">оплата</a> '
        '<i>курсив</i> <code>код</code>'
    )


def test_defused_name_stays_literal():
    # escape_telethon_markdown вставляет zero-width space внутрь "**".
    assert "<b>" not in telethon_md_to_html("Иван *​*Петров")


def test_long_text_is_split_on_line_boundaries():
    text = "\n".join(f"строка {i}" for i in range(1000))
    parts = split_text(text, limit=500)
    assert all(len(part) <= 500 for part in parts)
    assert "\n".join(parts) == text


# ---- дедуп и диспетчер ----


class _RecordingHandler:
    def __init__(self):
        self.events = []

    async def handle(self, event, responder):
        self.events.append(event)


class _NullResponder:
    async def notify(self, event, text):
        pass


async def test_redelivered_update_is_processed_once(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    handler = _RecordingHandler()
    dispatcher = MaxDispatcher(storage, handler, _NullResponder(), public_access=True)

    assert dispatcher.submit(_message_update("hi", mid="same"))
    assert dispatcher.submit(_message_update("hi", mid="same"))
    assert dispatcher._queue.qsize() == 1

    # Повтор после рестарта процесса — тот же ключ уже в БД.
    restarted = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="ge"), handler, _NullResponder(), public_access=True)
    restarted.submit(_message_update("hi", mid="same"))
    assert restarted._queue.qsize() == 0

    # Другой бот (Турция) с тем же mid — свой дедуп.
    other = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="tr"), handler, _NullResponder(), public_access=True)
    other.submit(_message_update("hi", mid="same"))
    assert other._queue.qsize() == 1


async def test_dispatcher_ignores_groups_records_users_and_marks_blocked(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    handler = _RecordingHandler()
    dispatcher = MaxDispatcher(storage, handler, _NullResponder(), public_access=True)

    await dispatcher.process(parse_update(_message_update("hi", chat_type="channel")))
    assert handler.events == [] and storage.get_user(_USER) is None

    await dispatcher.process(parse_update(_message_update("hi")))
    assert len(handler.events) == 1
    assert storage.get_user(_USER).first_name == "Анна"

    await dispatcher.process(parse_update({"update_type": "bot_stopped", "timestamp": 9, "user": {"user_id": _USER}}))
    assert storage.get_user(_USER).blocked_at is not None
    assert len(handler.events) == 1

    await dispatcher.process(parse_update(_message_update("again", mid="m2")))
    assert storage.get_user(_USER).blocked_at is None


async def test_handler_error_is_reported_to_the_user_and_does_not_crash(tmp_path):
    class _Broken:
        async def handle(self, event, responder):
            raise RuntimeError("boom")

    class _Responder:
        def __init__(self):
            self.notified = []

        async def notify(self, event, text):
            self.notified.append(text)

    responder = _Responder()
    dispatcher = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="ge"), _Broken(), responder, public_access=True)
    await dispatcher.process(parse_update(_message_update("hi")))
    assert responder.notified and "Не удалось" in responder.notified[0]


def test_old_update_keys_are_purged(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    old = datetime.now(timezone.utc) - timedelta(days=4)
    storage.claim_update("old", now=old)
    storage.claim_update("fresh")
    assert storage.purge_processed_updates() == 1
    assert not storage.claim_update("fresh")
    assert storage.claim_update("old")


# ---- webhook ----


async def test_webhook_checks_secret_and_accepts_duplicates_with_200(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    dispatcher = MaxDispatcher(storage, _RecordingHandler(), _NullResponder(), public_access=True)
    app = build_webhook_app(dispatcher, secret="s3cret_value", path="/max/ge/webhook")
    async with TestClient(TestServer(app)) as client:
        denied = await client.post("/max/ge/webhook", json=_message_update("hi"))
        assert denied.status == 401
        wrong = await client.post("/max/ge/webhook", json=_message_update("hi"), headers={SECRET_HEADER: "nope"})
        assert wrong.status == 401
        assert dispatcher._queue.qsize() == 0

        headers = {SECRET_HEADER: "s3cret_value"}
        first = await client.post("/max/ge/webhook", json=_message_update("hi"), headers=headers)
        again = await client.post("/max/ge/webhook", json=_message_update("hi"), headers=headers)
        assert first.status == 200 and again.status == 200
        assert dispatcher._queue.qsize() == 1

        bad = await client.post("/max/ge/webhook", data="not json", headers=headers)
        assert bad.status == 400


async def test_webhook_returns_503_when_queue_is_full_and_does_not_claim(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    dispatcher = MaxDispatcher(storage, _RecordingHandler(), _NullResponder(), queue_size=1, public_access=True)
    app = build_webhook_app(dispatcher, secret="s3cret_value", path="/hook")
    headers = {SECRET_HEADER: "s3cret_value"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/hook", json=_message_update("a", mid="1"), headers=headers)).status == 200
        assert (await client.post("/hook", json=_message_update("b", mid="2"), headers=headers)).status == 503
    # Апдейт, на который ответили 503, MAX пришлёт снова — он не помечен принятым.
    assert storage.claim_update("m:2")


# ---- ответы ----


class _FakeApi:
    def __init__(self, *, fail_edit=False):
        self.calls = []
        self.fail_edit = fail_edit

    async def send_message(self, **kwargs):
        self.calls.append(("send", kwargs))
        return f"mid-{len(self.calls)}"

    async def answer_callback(self, callback_id, **kwargs):
        self.calls.append(("answer", callback_id, kwargs))

    async def edit_message(self, message_id, **kwargs):
        if self.fail_edit:
            raise MaxApiError(method="PUT", path="/messages", status=400, code="bad", message="x")
        self.calls.append(("edit", message_id, kwargs))


async def test_callback_reply_edits_in_place_and_long_reply_is_split():
    api = _FakeApi()
    responder = MaxResponder(api)
    event = parse_update(_callback_update("ge:cars"))

    await responder.answer(event, Reply(text="**Мои авто**", keyboard=[[keyboards.callback("A", "ge:menu")]]))
    kind, callback_id, kwargs = api.calls[0]
    assert kind == "answer" and callback_id == "cb-1"
    assert kwargs["message"]["text"] == "<b>Мои авто</b>"
    assert kwargs["message"]["attachments"][0]["type"] == "inline_keyboard"

    api.calls.clear()
    long_text = "\n".join("x" * 100 for _ in range(60))
    keyboard = [[keyboards.callback("A", "ge:menu")]]
    await responder.answer(event, Reply(text=long_text, keyboard=keyboard, markdown=False))
    assert api.calls[0][0] == "answer" and api.calls[0][2]["message"]["attachments"] == []
    assert api.calls[-1][0] == "send" and api.calls[-1][1]["attachments"]


async def test_slow_work_shows_progress_then_result_with_fallback_to_new_message():
    api = _FakeApi()
    responder = MaxResponder(api)
    event = parse_update(_message_update("AA111BB"))

    async def work():
        return Reply(text="готово", markdown=False)

    await responder.run_slow(event, "⏳", work)
    assert [call[0] for call in api.calls] == ["send", "edit"]
    assert api.calls[1][1] == "mid-1"

    failing = _FakeApi(fail_edit=True)
    await MaxResponder(failing).run_slow(event, "⏳", work)
    assert [call[0] for call in failing.calls] == ["send", "send"]


# ---- настройки ----


def test_settings_require_token_and_valid_webhook_secret():
    with pytest.raises(MaxConfigError):
        load_max_bot_config("ge", {})
    with pytest.raises(MaxConfigError):
        load_max_bot_config("ge", {"MAX_GE_BOT_TOKEN": "t", "MAX_GE_WEBHOOK_SECRET": "bad secret value!!"})
    with pytest.raises(MaxConfigError):
        load_max_bot_config("ge", {"MAX_GE_BOT_TOKEN": "t", "MAX_GE_WEBHOOK_SECRET": "short"})
    with pytest.raises(MaxConfigError):
        load_max_bot_config("tr", {"MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
                                   "MAX_TR_WEBHOOK_URL": "http://insecure/max/tr/webhook"})
    with pytest.raises(MaxConfigError):
        load_max_bot_config("tr", {"MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
                                   "MAX_TR_ACCESS": "everyone"})

    config = load_max_bot_config("tr", {
        "MAX_TR_BOT_TOKEN": "secret-token", "MAX_TR_WEBHOOK_SECRET": "abcDEF-1234567890",
        "MAX_TR_WEBHOOK_URL": "https://example.test/max/tr/webhook",
    })
    assert config.webhook_port == 8782 and config.webhook_path == "/max/tr/webhook"
    assert config.webhook_host == "127.0.0.1" and config.access == "allowlist" and not config.public_access
    assert config.api_base_url == "https://platform-api2.max.ru"
    assert "secret-token" not in repr(config) and "abcDEF-1234567890" not in repr(config)

    polling = load_max_bot_config("ge", {"MAX_GE_BOT_TOKEN": "t", "MAX_GE_MODE": "polling"})
    assert polling.mode == "polling" and polling.webhook_secret is None


def test_switch_is_off_by_default_and_only_on_enables(caplog):
    caplog.set_level(logging.INFO)
    assert not max_bot_enabled("tr", {})
    assert not max_bot_enabled("tr", {"MAX_TR_ENABLED": "off"})
    assert not max_bot_enabled("tr", {"MAX_TR_ENABLED": "yes"})
    assert not max_bot_enabled("tr", {"MAX_GE_ENABLED": "on"})
    assert max_bot_enabled("tr", {"MAX_TR_ENABLED": " ON "})
    assert max_bot_enabled("ge", {"MAX_GE_ENABLED": "on"})
    assert "yes" not in caplog.text


# ---- список допуска ----


class _AnsweringResponder:
    def __init__(self):
        self.answers = []
        self.notified = []

    async def answer(self, event, reply):
        self.answers.append(reply.text)

    async def notify(self, event, text):
        self.notified.append(text)


async def test_only_allowlisted_users_are_served_others_get_their_id_once(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="tr")
    handler = _RecordingHandler()
    responder = _AnsweringResponder()
    now = [1000.0]
    dispatcher = MaxDispatcher(storage, handler, responder, clock=lambda: now[0])

    await dispatcher.process(parse_update(_message_update("34ABC123", mid="m1")))
    await dispatcher.process(parse_update(_message_update("34ABC123", mid="m2")))
    await dispatcher.process(parse_update(_callback_update("tr:cars", callback_id="x")))
    assert handler.events == []
    assert storage.get_user(_USER) is None
    assert len(responder.answers) == 1 and str(_USER) in responder.answers[0]
    assert "закрытом тестировании" in responder.answers[0]

    now[0] += 601
    await dispatcher.process(parse_update(_message_update("hi", mid="m3")))
    assert len(responder.answers) == 2

    # Добавление в список — сразу, без перезапуска.
    assert storage.allow(_USER) and not storage.allow(_USER)
    await dispatcher.process(parse_update(_message_update("hi", mid="m4")))
    assert len(handler.events) == 1 and storage.get_user(_USER) is not None
    assert storage.list_allowed() == [_USER]

    # Список у каждого бота свой.
    assert not MaxBotStorage(tmp_path / "users.db", bot="ge").is_allowed(_USER)

    assert storage.revoke(_USER) and not storage.revoke(_USER)
    await dispatcher.process(parse_update(_message_update("hi", mid="m5")))
    assert len(handler.events) == 1


async def test_paused_bot_ignores_events_until_resumed(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="tr")
    handler = _RecordingHandler()
    responder = _AnsweringResponder()
    dispatcher = MaxDispatcher(storage, handler, responder, public_access=True)
    storage.set_paused(True)
    assert storage.is_paused() and not MaxBotStorage(tmp_path / "users.db", bot="ge").is_paused()
    await dispatcher.process(parse_update(_message_update("hi", mid="p1")))
    assert handler.events == [] and responder.answers == [] and storage.get_user(_USER) is None
    storage.set_paused(False)
    await dispatcher.process(parse_update(_message_update("hi", mid="p2")))
    assert len(handler.events) == 1


async def test_second_press_of_the_same_button_is_not_dropped(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="tr")
    dispatcher = MaxDispatcher(storage, _RecordingHandler(), _NullResponder(), public_access=True)
    first = _callback_update("tr:cars", callback_id="kb-1")
    second = _callback_update("tr:cars", callback_id="kb-1")
    second["timestamp"] += 5000
    assert dispatcher.submit(first) and dispatcher.submit(second)
    assert dispatcher._queue.qsize() == 2
    # Повторная доставка того же нажатия — один раз.
    assert dispatcher.submit(json.loads(json.dumps(first)))
    assert dispatcher._queue.qsize() == 2


# ---- изоляция от Telegram-бота ----


async def test_supervisor_restarts_after_errors_and_never_raises():
    runs, sleeps = [], []

    async def run_once():
        runs.append(1)
        if len(runs) < 3:
            raise RuntimeError("MAX недоступен")
        raise asyncio.CancelledError

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with pytest.raises(asyncio.CancelledError):
        await run_supervised("MAX TR", run_once, delay=10, max_delay=15, sleep=fake_sleep, clock=lambda: 0.0)
    assert len(runs) == 3 and sleeps == [10, 15]


async def test_embedded_bot_disabled_or_misconfigured_returns_without_running(caplog):
    built = []

    def build(config, api):
        built.append(config)
        raise AssertionError("не должен запускаться")

    caplog.set_level(logging.INFO)
    await run_embedded_max_bot("tr", {}, build)
    await run_embedded_max_bot("tr", {"MAX_TR_ENABLED": "on"}, build)
    await run_embedded_max_bot("tr", {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t",
                                      "MAX_TR_WEBHOOK_SECRET": "a" * 32}, build)
    await run_embedded_max_bot("tr", {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t",
                                      "MAX_TR_WEBHOOK_SECRET": "a" * 32, "MAX_CA_BUNDLE": "/nonexistent.pem"}, build)
    assert built == []
    assert "MAX_CA_BUNDLE не задан" in caplog.text and "файл не найден" in caplog.text
    assert "'t'" not in caplog.text


def test_embedded_config_one_decision_for_runtime_and_monitoring_hook(tmp_path, caplog):
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM", encoding="utf-8")
    valid = {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
             "MAX_CA_BUNDLE": str(ca)}
    caplog.set_level(logging.INFO)
    # log=False (хук планового прохода): ни строки лога, то же решение.
    assert embedded_max_bot_config("tr", {}, log=False) is None
    assert embedded_max_bot_config("tr", {**valid, "MAX_TR_ENABLED": "On "}, log=False) is not None
    assert embedded_max_bot_config("tr", {**valid, "MAX_TR_ENABLED": "1"}, log=False) is None
    assert embedded_max_bot_config("tr", {**valid, "MAX_TR_WEBHOOK_SECRET": "short"}, log=False) is None
    assert embedded_max_bot_config("tr", {**valid, "MAX_CA_BUNDLE": str(tmp_path / "x.pem")}, log=False) is None
    assert caplog.text == ""
    config = embedded_max_bot_config("tr", valid)
    assert config is not None and config.ca_bundle == str(ca) and not config.public_access
    assert "включён" in caplog.text


async def test_missing_webhook_subscription_is_logged_as_error(caplog):
    answers = iter([
        {"subscriptions": [{"url": "https://example.test/max/tr/webhook"}]},
        {"subscriptions": []},
    ])

    def handler(request):
        assert request.url.path == "/subscriptions" and request.method == "GET"
        return httpx.Response(200, json=next(answers))

    config = load_max_bot_config("tr", {
        "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
        "MAX_TR_WEBHOOK_URL": "https://example.test/max/tr/webhook",
    })
    ticks = []

    async def fake_sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 2:
            raise asyncio.CancelledError

    caplog.set_level(logging.INFO)
    with pytest.raises(asyncio.CancelledError):
        await watch_webhook_subscription(_api(handler), config, sleep=fake_sleep)
    assert "webhook-подписка активна" in caplog.text
    error = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(error) == 1 and "8 часов" in error[0].getMessage()
    assert "example.test" not in caplog.text


def test_record_user_keeps_names_when_event_has_none(tmp_path):
    storage = MaxBotStorage(tmp_path / "users.db", bot="ge")
    assert storage.record_user(MaxUser(user_id=1, first_name="Анна"), chat_id=10)
    assert not storage.record_user(MaxUser(user_id=1), chat_id=None)
    user = storage.get_user(1)
    assert user.first_name == "Анна" and user.chat_id == 10


async def test_second_tap_while_busy_gets_busy_notice_and_no_second_run(tmp_path):
    import asyncio

    release = asyncio.Event()
    started = []

    class _Slow:
        async def handle(self, event, responder):
            started.append(event.payload)
            await release.wait()

    class _Responder:
        def __init__(self):
            self.notified = []

        async def notify(self, event, text):
            self.notified.append(text)

    responder = _Responder()
    dispatcher = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="ge"), _Slow(), responder, public_access=True)
    first = asyncio.create_task(dispatcher.process(parse_update(_callback_update("ge:chk:1", callback_id="a"))))
    await asyncio.sleep(0)
    await dispatcher.process(parse_update(_callback_update("ge:chk:1", callback_id="b")))
    assert started == ["ge:chk:1"] and responder.notified and responder.notified[0].startswith("⏳")
    release.set()
    await first
    assert dispatcher._user_locks == {}


async def test_texts_while_busy_wait_at_most_one_others_get_busy_notice(tmp_path):
    release = asyncio.Event()
    handled = []

    class _Slow:
        async def handle(self, event, responder):
            handled.append(event.text)
            if event.text == "first":
                await release.wait()

    class _Responder:
        def __init__(self):
            self.notified = []

        async def notify(self, event, text):
            self.notified.append(text)

    responder = _Responder()
    dispatcher = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="tr"), _Slow(), responder, public_access=True)
    first = asyncio.create_task(dispatcher.process(parse_update(_message_update("first", mid="1"))))
    await asyncio.sleep(0)
    second = asyncio.create_task(dispatcher.process(parse_update(_message_update("second", mid="2"))))
    await asyncio.sleep(0)
    await dispatcher.process(parse_update(_message_update("third", mid="3")))
    assert handled == ["first"] and len(responder.notified) == 1 and responder.notified[0].startswith("⏳")
    release.set()
    await asyncio.gather(first, second)
    assert handled == ["first", "second"] and dispatcher._user_locks == {}


async def test_bot_stopped_of_a_busy_user_is_still_processed(tmp_path):
    release = asyncio.Event()

    class _Slow:
        async def handle(self, event, responder):
            if event.text == "first":
                await release.wait()

    class _Responder:
        def __init__(self):
            self.notified = []

        async def notify(self, event, text):
            self.notified.append(event.kind)

    storage = MaxBotStorage(tmp_path / "users.db", bot="tr")
    responder = _Responder()
    dispatcher = MaxDispatcher(storage, _Slow(), responder, public_access=True)
    first = asyncio.create_task(dispatcher.process(parse_update(_message_update("first", mid="1"))))
    await asyncio.sleep(0)
    second = asyncio.create_task(dispatcher.process(parse_update(_message_update("second", mid="2"))))
    await asyncio.sleep(0)
    stopped = asyncio.create_task(dispatcher.process(parse_update(
        {"update_type": "bot_stopped", "timestamp": 9, "user": {"user_id": _USER}})))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second, stopped)
    assert responder.notified == [] and storage.get_user(_USER).blocked_at is not None


async def test_one_failing_event_does_not_stop_the_worker(tmp_path):
    handler = _RecordingHandler()
    storage = MaxBotStorage(tmp_path / "users.db", bot="tr")
    dispatcher = MaxDispatcher(storage, handler, _NullResponder(), public_access=True)
    real = storage.is_paused
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real()

    storage.is_paused = flaky
    worker = asyncio.create_task(dispatcher._worker())
    assert dispatcher.submit(_message_update("one", mid="w1"))
    assert dispatcher.submit(_message_update("two", mid="w2"))
    await asyncio.wait_for(dispatcher._queue.join(), 2)
    worker.cancel()
    assert [event.text for event in handler.events] == ["two"]


async def test_failed_slow_work_replaces_the_progress_message():
    api = _FakeApi()
    menu = [[keyboards.callback("Меню", "ge:menu")]]
    responder = MaxResponder(api, error_keyboard=menu)

    async def broken():
        raise RuntimeError("boom")

    await responder.run_slow(parse_update(_callback_update("ge:chk:1")), "⏳", broken)
    kind, message_id, kwargs = api.calls[-1]
    assert kind == "edit" and message_id == "mid-kb"
    assert "Не удалось" in kwargs["text"] and kwargs["attachments"][0]["type"] == "inline_keyboard"


async def test_messages_from_bots_are_ignored(tmp_path):
    handler = _RecordingHandler()
    dispatcher = MaxDispatcher(MaxBotStorage(tmp_path / "users.db", bot="ge"), handler, _NullResponder(), public_access=True)
    raw = _message_update("hi")
    raw["message"]["sender"]["is_bot"] = True
    await dispatcher.process(parse_update(raw))
    assert handler.events == []


def test_markup_does_not_touch_link_addresses_or_span_lines():
    assert telethon_md_to_html("[x](https://x.com/a__b__c)") == '<a href="https://x.com/a__b__c">x</a>'
    assert "<b>" not in telethon_md_to_html("**строка\nдругая**")
