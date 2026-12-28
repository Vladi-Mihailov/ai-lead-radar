"""Сквозная проверка демо-бота рабочего места операторов против поддельного
Telegram Bot API (httpx.MockTransport): получение карточек, взятие, двое
операторов на одной карточке, возврат в очередь, результат, списки,
история, статистика, Excel, отсутствие дублей, восстановление после
перезапуска, доступ посторонних. Сеть и настоящий Telegram не нужны."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
import pytest

from reader.threads_monitor import demo_bot
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import load_threads_config

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
ADMIN, OPERATOR, STRANGER = 5001, 5002, 5999
TITLE = "💊 Медицина | Тбилиси"
TOKEN = "123456:TEST-DEMO-TOKEN"


class FakeTelegram:
    """Подделка Bot API: хранит актуальный вид каждого сообщения в чате."""

    def __init__(self):
        self.updates: list[dict] = []
        self.next_update = 1
        self.next_message = 1000
        self.messages: dict[tuple[int, int], dict] = {}
        self.answers: list[dict] = []
        self.documents: list[dict] = []
        self.calls: list[str] = []

    # ---- со стороны пользователей ----

    def say(self, user: int, text: str) -> None:
        self.updates.append({"update_id": self.next_update, "message": {
            "message_id": 1, "from": {"id": user}, "chat": {"id": user, "type": "private"}, "text": text}})
        self.next_update += 1

    def press(self, user: int, message_id: int, data: bytes | str) -> None:
        data = data.decode() if isinstance(data, bytes) else data
        self.updates.append({"update_id": self.next_update, "callback_query": {
            "id": f"cq{self.next_update}", "from": {"id": user}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": user, "type": "private"}}}})
        self.next_update += 1

    # ---- просмотр ----

    def chat(self, user: int) -> list[tuple[int, dict]]:
        return sorted((mid, m) for (c, mid), m in self.messages.items() if c == user)

    def card(self, user: int, number: int) -> tuple[int, dict]:
        mark = oq.card_number(number) + "\n"
        found = [(mid, m) for mid, m in self.chat(user) if mark in m["text"]]
        assert len(found) == 1, (user, number, [m["text"][:40] for _, m in found])
        return found[0]

    def last(self, user: int) -> tuple[int, dict]:
        return self.chat(user)[-1]

    @staticmethod
    def buttons(message: dict) -> list[dict]:
        markup = message.get("reply_markup") or {}
        return [b for row in markup.get("inline_keyboard", []) for b in row]

    def button(self, message: dict, label: str) -> str:
        for b in self.buttons(message):
            if b["text"].startswith(label):
                return b.get("callback_data") or b.get("url")
        raise AssertionError(f"нет кнопки {label!r}: {[b['text'] for b in self.buttons(message)]}")

    # ---- Bot API ----

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append(method)
        if method == "sendDocument":
            self.documents.append({"body": request.content})
            return self._ok({"message_id": self._mid()})
        params = json.loads(request.content or b"{}")
        if method == "getUpdates":
            offset = params.get("offset", 0)
            pending = [u for u in self.updates if u["update_id"] >= offset]
            return self._ok(pending)
        if method == "sendMessage":
            mid = self._mid()
            self.messages[(params["chat_id"], mid)] = {"text": params["text"], "reply_markup": params.get("reply_markup")}
            return self._ok({"message_id": mid})
        if method == "editMessageText":
            key = (params["chat_id"], params["message_id"])
            if key not in self.messages:
                return httpx.Response(200, json={"ok": False, "error_code": 400, "description": "message not found"})
            self.messages[key] = {"text": params["text"], "reply_markup": params.get("reply_markup")}
            return self._ok(True)
        if method == "answerCallbackQuery":
            self.answers.append(params)
            return self._ok(True)
        if method in ("deleteWebhook", "setMyCommands"):
            return self._ok(True)
        if method == "getMe":
            return self._ok({"username": "demo_test_bot"})
        return httpx.Response(200, json={"ok": False, "error_code": 404, "description": method})

    def _mid(self) -> int:
        self.next_message += 1
        return self.next_message

    @staticmethod
    def _ok(result):
        return httpx.Response(200, json={"ok": True, "result": result})


class _Env:
    def __init__(self, tmp_path):
        base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
        self.data_dir = tmp_path / "threads_operator_demo"
        self.cfg = demo_bot.demo_config(base, self.data_dir,
                                        operators=[(ADMIN, "Админ", "admin"), (OPERATOR, "Оператор", "operator")])
        self.tg = FakeTelegram()
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler))
        self.now = NOW
        self.bot = self.new_bot()

    def new_bot(self):
        return demo_bot.DemoBot(self.cfg, demo_bot.BotApi(self.http, TOKEN), self.data_dir, clock=lambda: self.now)

    async def pump(self):
        await self.bot.poll_once(timeout=0)

    async def tick(self):
        return await self.bot.dispatcher.check_once()


@pytest.fixture
async def env(tmp_path):
    e = _Env(tmp_path)
    yield e
    e.bot.close()
    await e.http.aclose()


def test_demo_posts_cover_three_languages():
    langs = {"ru": 0, "en": 0, "ka": 0}
    for text, _m in demo_bot.DEMO_POSTS:
        if any("\u10a0" <= ch <= "\u10ff" for ch in text):
            langs["ka"] += 1
        elif any("а" <= ch.lower() <= "я" for ch in text):
            langs["ru"] += 1
        else:
            langs["en"] += 1
    assert len(demo_bot.DEMO_POSTS) == 20 and all(n >= 5 for n in langs.values()), langs


async def test_full_operator_flow_through_bot_api(env):
    tg, bot = env.tg, env.bot
    await bot.start()
    assert bot.store.count_items((oq.NEW,)) == 8  # 8 карточек, шум отсечён фильтром
    assert bot.remaining() == 12
    # оба оператора открыли бота
    tg.say(ADMIN, "/start")
    tg.say(OPERATOR, "/start")
    tg.say(STRANGER, "/start")
    await env.pump()
    assert "Демо рабочего места" in tg.last(ADMIN)[1]["text"]
    assert tg.last(ADMIN)[1]["reply_markup"]["keyboard"] == [[{"text": TITLE}]]
    assert tg.last(STRANGER)[1]["text"] == "⛔ Нет доступа"
    # карточки приходят обоим, без дублей
    assert await env.tick() == 16
    assert await env.tick() == 0
    mid_a, card_a = tg.card(ADMIN, 1)
    mid_b, card_b = tg.card(OPERATOR, 1)
    assert card_a["text"].startswith("💊 Медицина | Новое обсуждение №000001\n\n⚫ Источник — Threads\n📍 Тбилиси\n🕐 4 минуты назад")
    assert [b["text"] for b in tg.buttons(card_a)] == ["🙋 Взять в работу", "⏭ Пропустить"]
    assert not any("url" in b for b in tg.buttons(card_a))
    # оба нажимают «Взять» — достаётся одному
    tg.press(ADMIN, mid_a, tg.button(card_a, "🙋 Взять в работу"))
    tg.press(OPERATOR, mid_b, tg.button(card_b, "🙋 Взять в работу"))
    await env.pump()
    assert "в работе у вас" in tg.answers[-2]["text"] and not tg.answers[-2].get("show_alert")
    assert "уже в работе: Админ" in tg.answers[-1]["text"] and tg.answers[-1]["show_alert"] is True
    card_a = tg.card(ADMIN, 1)[1]
    assert tg.button(card_a, "🔗 Открыть публикацию") == "https://www.threads.com/@pharmmosttbilisi?demo=1"
    assert "🔒 В работе: Админ" in tg.card(OPERATOR, 1)[1]["text"] and tg.buttons(tg.card(OPERATOR, 1)[1]) == []
    # возврат в очередь — второму приходит свежая карточка
    tg.press(ADMIN, mid_a, tg.button(card_a, "↩️ Вернуть в очередь"))
    await env.pump()
    assert tg.messages[(OPERATOR, mid_b)]["text"].startswith("↩️ №000001 вернулось в очередь")
    new_mid_b, card_b = tg.card(OPERATOR, 1)
    assert new_mid_b != mid_b
    # второй берёт и отмечает ответ
    tg.press(OPERATOR, new_mid_b, tg.button(card_b, "🙋 Взять в работу"))
    await env.pump()
    card_b = tg.card(OPERATOR, 1)[1]
    tg.press(OPERATOR, new_mid_b, tg.button(card_b, "✅ Обработано"))
    await env.pump()
    assert "✅ Обработано (Оператор)" in tg.card(ADMIN, 1)[1]["text"]
    assert bot.store.get(1).status == oq.ANSWERED and bot.store.get(1).permalink is None
    # пропуск — личный
    mid2, card2 = tg.card(ADMIN, 2)
    tg.press(ADMIN, mid2, tg.button(card2, "⏭ Пропустить"))
    await env.pump()
    assert "вы пропустили" in tg.card(ADMIN, 2)[1]["text"]
    assert "🙋 Взять в работу" in [b["text"] for b in tg.buttons(tg.card(OPERATOR, 2)[1])]

    # ---- раздел: меню, список, карточка из списка, история, статистика, Excel ----
    tg.say(ADMIN, TITLE)
    await env.pump()
    home_mid, home = tg.last(ADMIN)
    assert "Роль: администратор" in home["text"] and "🔥 Новых — 7" in home["text"]
    tg.press(ADMIN, home_mid, tg.button(home, "🔥 Новые обсуждения"))
    await env.pump()
    listing = tg.messages[(ADMIN, home_mid)]
    assert listing["text"].startswith(TITLE + "\n🔥 Новые обсуждения — 7")
    tg.press(ADMIN, home_mid, tg.button(listing, "№000003"))
    await env.pump()
    opened = tg.messages[(ADMIN, home_mid)]
    assert opened["text"].startswith("💊 Медицина | Новое обсуждение №000003")
    tg.press(ADMIN, home_mid, tg.button(opened, "🙋 Взять в работу"))
    await env.pump()
    opened = tg.messages[(ADMIN, home_mid)]
    assert tg.button(opened, "🔗 Открыть публикацию").endswith("demo=3")
    assert "🔒 В работе: Админ" in tg.card(OPERATOR, 3)[1]["text"]  # копия второго обновилась
    tg.press(ADMIN, home_mid, tg.button(opened, "⬅️ В раздел"))
    await env.pump()
    home = tg.messages[(ADMIN, home_mid)]
    tg.press(ADMIN, home_mid, tg.button(home, "📋 История"))
    await env.pump()
    history = tg.messages[(ADMIN, home_mid)]["text"]
    assert "№000001 · ✅ обработано — Оператор" in history and "№000003 · 🙋 взято в работу — Админ" in history
    tg.press(ADMIN, home_mid, cb_home())
    await env.pump()
    home = tg.messages[(ADMIN, home_mid)]
    tg.press(ADMIN, home_mid, tg.button(home, "📊 Статистика"))
    await env.pump()
    stats = tg.messages[(ADMIN, home_mid)]
    assert "Передано операторам — 8" in stats["text"] and "• Оператор: взято 1, ответов 1" in stats["text"]
    tg.press(ADMIN, home_mid, tg.button(stats, "📤 Выгрузить Excel"))
    await env.pump()
    assert tg.documents and b"threads_medicine_tbilisi_" in tg.documents[-1]["body"]
    # оператор не видит Excel и экраны администратора
    tg.say(OPERATOR, TITLE)
    await env.pump()
    op_home = tg.last(OPERATOR)[1]
    assert "👥 Операторы" not in [b["text"] for b in tg.buttons(op_home)]
    # ещё обсуждения по команде; 20 — предел
    tg.say(OPERATOR, "/demo_more")
    await env.pump()
    assert bot.remaining() == 9 and "Добавлено обсуждений: 3" in tg.last(OPERATOR)[1]["text"]
    tg.say(OPERATOR, "/demo_reset")
    await env.pump()
    assert "может администратор" in tg.last(OPERATOR)[1]["text"]
    # токен не попал ни в одно сообщение
    assert all(TOKEN not in m["text"] for m in tg.messages.values())


def cb_home() -> bytes:
    from reader.inviter_admin_bot import threads_callbacks as cb
    return cb.home("medicine_tbilisi")


async def test_restart_keeps_queue_and_sends_no_duplicates(env):
    tg = env.tg
    await env.bot.start()
    await env.tick()
    mid, card = tg.card(OPERATOR, 4)
    tg.press(OPERATOR, mid, tg.button(card, "🙋 Взять в работу"))
    await env.pump()
    before = len(tg.messages)
    offset = env.bot.repo.get_state(demo_bot.STATE_OFFSET)
    env.bot.close()
    env.bot = env.new_bot()  # «перезапуск» процесса: та же БД
    await env.bot.start()    # повторно не сеет обсуждения
    assert env.bot.store.count_items((oq.NEW, oq.TAKEN)) == 8
    assert await env.tick() == 0 and len(tg.messages) == before
    assert env.bot.repo.get_state(demo_bot.STATE_OFFSET) == offset
    await env.pump()  # уже обработанные обновления не повторяются
    assert len(tg.answers) == 1
    item = env.bot.store.get(4)
    assert item.status == oq.TAKEN and item.operator_id == OPERATOR
    # карточка из прошлого запуска продолжает работать
    card = tg.card(OPERATOR, 4)[1]
    tg.press(OPERATOR, mid, tg.button(card, "❌ Неактуально"))
    await env.pump()
    assert env.bot.store.get(4).status == oq.IRRELEVANT


async def test_warning_and_auto_return_in_demo_timings(env):
    tg = env.tg
    await env.bot.start()
    await env.tick()
    mid, card = tg.card(ADMIN, 5)
    tg.press(ADMIN, mid, tg.button(card, "🙋 Взять в работу"))
    await env.pump()
    env.now = NOW + timedelta(minutes=8)
    await env.tick()
    warning = [m for _mid, m in tg.chat(ADMIN) if m["text"].startswith("⏳ №000005")]
    assert warning and "⏳ Продлить на 10 мин" in [b["text"] for b in tg.buttons(warning[0])]
    env.now = NOW + timedelta(minutes=11)
    await env.tick()
    assert env.bot.store.get(5).status == oq.NEW
    assert any(m["text"].startswith("⌛ №000005 возвращено в очередь") for _mid, m in tg.chat(ADMIN))


async def test_reset_by_admin_starts_over(env):
    tg = env.tg
    await env.bot.start()
    await env.tick()
    tg.say(ADMIN, "/demo_reset")
    await env.pump()
    assert "Демо начато заново" in tg.last(ADMIN)[1]["text"]
    assert env.bot.store.count_items((oq.NEW,)) == 8 and env.bot.remaining() == 12
    assert env.bot.store.count_history() == 8 + 0  # только постановка в очередь


def test_script_refuses_production_token(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("demo_script", PROJECT_ROOT / "scripts" / "threads_operator_demo_bot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_dotenv", lambda *_a, **_k: None)
    monkeypatch.setenv("THREADS_DEMO_BOT_TOKEN", "111:SAME")
    monkeypatch.setenv("INVITER_ADMIN_BOT_TOKEN", "111:SAME")
    with pytest.raises(SystemExit) as exc:
        module._token()
    assert "INVITER_ADMIN_BOT_TOKEN" in str(exc.value) and "111:SAME" not in str(exc.value)
    monkeypatch.delenv("INVITER_ADMIN_BOT_TOKEN")
    monkeypatch.setenv("TURKEYBOT_TOKEN", "111:SAME")  # имя без суффикса _BOT_TOKEN
    with pytest.raises(SystemExit) as exc:
        module._token()
    assert "TURKEYBOT_TOKEN" in str(exc.value)
    monkeypatch.delenv("THREADS_DEMO_BOT_TOKEN")
    with pytest.raises(SystemExit) as exc:
        module._token()
    assert "BotFather" in str(exc.value)
