"""Единая лента (решение владельца 29.12): обсуждения Threads приходят от
пользовательского аккаунта ai-lead-radar в те же личные диалоги, что и
Telegram-лиды, — номер, источник, география, давность и ссылка «🔗 Открыть
карточку» на существующий админ-бот; бот проверяет Telegram id, роль и
состояние карточки. Без сети: Telegram подменён, БД — временные."""

import sqlite3
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.threads_demo import DENIED_TEXT, ThreadsDemoUI
from reader.threads_monitor import health
from reader.threads_monitor import lead_feed as lf
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import ThreadsConfigError, load_threads_config
from reader.threads_monitor.demo_mode import DemoMode
from reader.threads_monitor.storage import ThreadsRepository
from reader.threads_monitor.token_store import TokenStore

CONFIG = PROJECT_ROOT / "config" / "threads_directions.yaml"
NOW = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
ADMIN, OP1, OP2, NO_ROLE, STRANGER = 1000, 1001, 1002, 1003, 4242
BOT = "lead_radar_test_bot"
D = "medicine_tbilisi"


def link(n: int) -> str:
    return f"https://threads.demo.invalid/post/DEMO-{n:04d}"


@pytest.fixture(scope="module")
def base_cfg():
    return load_threads_config(CONFIG, root=PROJECT_ROOT)


@pytest.fixture
def qcfg(base_cfg):
    return replace(base_cfg.operator_queue, enabled=True, delivery="user_account", deep_link_bot="",
                   operators=((ADMIN, "Админ"), (OP1, "Оператор 1"), (OP2, "Оператор 2")), admins=(ADMIN,))


class _Bot:
    """Админ-бот: карточки (send/edit с кнопками)."""

    def __init__(self):
        self.next_id = 100
        self.messages: dict[tuple[int, int], tuple[str, list]] = {}

    async def send(self, chat_id, text, rows):
        self.next_id += 1
        self.messages[(chat_id, self.next_id)] = (text, rows)
        return self.next_id

    async def edit(self, chat_id, message_id, text, rows):
        self.messages[(chat_id, message_id)] = (text, rows)

    def of(self, chat_id):
        return [v for (c, _m), v in sorted(self.messages.items()) if c == chat_id]


class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


class PeerFloodError(Exception):
    pass


class _Account:
    """Пользовательский аккаунт ai-lead-radar: send(entity, html) → id."""

    def __init__(self):
        self.sent: list[tuple[int, str]] = []
        self.fail: dict[int, Exception] = {}
        self.next_id = 7000

    async def send(self, entity, text):
        uid = entity if isinstance(entity, int) else entity.id
        if uid in self.fail:
            raise self.fail[uid]
        self.next_id += 1
        self.sent.append((uid, text))
        return self.next_id

    def to(self, uid):
        return [t for u, t in self.sent if u == uid]


class _Env:
    def __init__(self, tmp_path, qcfg):
        self.repo = ThreadsRepository(tmp_path / "threads.db")
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)
        self.cfg = qcfg
        self.bot = _Bot()
        self.account = _Account()
        self.now = NOW
        self.dispatcher = oq.OperatorQueueDispatcher(self.store, qcfg, self.bot.send, self.bot.edit,
                                                     clock=lambda: self.now)
        self.store.set_meta(lf.META_BOT_USERNAME, BOT)
        self.feed = lf.ThreadsLeadFeed(self.store, qcfg, self.account.send, clock=lambda: self.now, gap_seconds=0)
        # Получатели LEAD_FORWARD_TO: у NO_ROLE роли в направлении нет; ADMIN
        # в LEAD_FORWARD_TO не входит (как Владимир и Автострахование).
        self.feed.set_targets({OP1: OP1, OP2: OP2, NO_ROLE: NO_ROLE})

    def add(self, n: int, *, minutes_ago=5) -> int:
        item_id = self.store.enqueue(
            direction=D, post_fp=f"{n:064x}", category="PURCHASE_REQUEST", geo="TBILISI_CONFIRMED",
            posted_at=self.now - timedelta(minutes=minutes_ago), now=self.now, permalink=link(n),
        )
        assert item_id is not None
        return item_id

    async def press(self, action, item_id, user, message_id=None):
        return await self.dispatcher.handle_callback(oq.callback(action, item_id), user, message_id=message_id)


@pytest.fixture
def env(tmp_path, qcfg):
    e = _Env(tmp_path, qcfg)
    yield e
    e.repo.close()


def _labels(rows):
    return [label for row in rows for label, _ in row]


def _urls(rows):
    return [data for row in rows for _, data in row if isinstance(data, str)]


# ---------------- конфигурация ----------------

def _config_with(tmp_path, old, new):
    raw = CONFIG.read_text(encoding="utf-8")
    assert old in raw
    path = tmp_path / "threads.yaml"
    path.write_text(raw.replace(old, new, 1), encoding="utf-8")
    return path


@pytest.mark.parametrize(("old", "bad"), [
    ("  delivery: user_account", "  delivery: telegram_user"),
    ("  delivery: user_account", "  delivery: user_account\n  deep_link_bot: \"t.me/x\""),
    ("  notify_on_return: true", "  notify_on_return: \"false\""),   # строка — не bool
])
def test_delivery_config_validation(tmp_path, old, bad):
    with pytest.raises(ThreadsConfigError):
        load_threads_config(_config_with(tmp_path, old, bad), root=PROJECT_ROOT)


def test_deep_link_bot_override_and_bot_mode(tmp_path):
    path = _config_with(tmp_path, "  delivery: user_account", "  delivery: user_account\n  deep_link_bot: \"@Some_Bot1\"")
    assert load_threads_config(path, root=PROJECT_ROOT).operator_queue.deep_link_bot == "Some_Bot1"
    path = _config_with(tmp_path, "  delivery: user_account", "  delivery: bot")
    assert load_threads_config(path, root=PROJECT_ROOT).operator_queue.delivery == "bot"


# ---------------- формат уведомления ----------------

def test_feed_message_is_exactly_owner_format(env):
    item = replace(env.store.get(env.add(1)), id=125)
    text = oq.render_feed(item, env.cfg, NOW, bot_username=BOT)
    assert text == ("💊 Медицина | Обсуждение №125\n"
                    "⚫ Источник — Threads\n"
                    "📍 Тбилиси\n"
                    "🕐 5 минут назад\n"
                    "\n"
                    f'<a href="https://t.me/{BOT}?start=thq_v_125">🔗 Открыть карточку</a>')
    # ни ссылки на публикацию, ни текста, ни категории
    assert "threads" not in text.lower().replace("источник — threads", "")
    returned = oq.render_feed(item, env.cfg, NOW, bot_username=BOT, feed_round=2)
    assert "🕐 5 минут назад\n↩️ Снова свободно: вернулось в очередь\n\n<a " in returned
    test = oq.render_feed(item, replace(env.cfg, test_mode=True), NOW, bot_username=BOT)
    assert test.startswith("🧪 ТЕСТ · 💊 Медицина | Обсуждение №125\n") and "start=thd_v_125" in test


def test_card_number_has_no_padding():
    assert oq.card_number(125) == "№125" and oq.card_number(1) == "№1"


def test_start_payload_namespaces():
    from reader.inviter_admin_bot.handlers import card_start_payload
    assert oq.start_payload(7) == "thq_v_7" and oq.start_payload(7, test=True) == "thd_v_7"
    assert oq.parse_start_payload("thq_v_7") == 7
    assert oq.parse_start_payload("thd_v_7") is None            # демо-ссылка в рабочей очереди
    assert oq.parse_start_payload("thq_v_7", test=True) is None  # и наоборот
    assert oq.parse_start_payload("thd_v_7", test=True) == 7
    for bad in (None, "", "thq_t_7", "thq_v_", "thq_v_x", "x" * 80, "thq_v_7;drop"):
        assert oq.parse_start_payload(bad) is None
    assert card_start_payload("/start thq_v_12") == "thq_v_12"
    assert card_start_payload("  /start   thd_v_3 ") == "thd_v_3"
    for text in ("/start", "/start thq_t_12", "/start thq_v_12 more", "thq_v_12", "/startthq_v_1", None):
        assert card_start_payload(text) is None


# ---------------- лента ----------------

async def test_feed_notifies_role_holders_once_and_bot_sends_no_primary_cards(env):
    n = env.add(1)
    assert await env.dispatcher.check_once() == 0 and env.bot.messages == {}   # бот не дублирует
    assert await env.feed.check_once() == 2
    assert [u for u, _ in env.account.sent] == [OP1, OP2]                     # NO_ROLE и ADMIN — нет
    assert env.account.to(OP1)[0].startswith(f"💊 Медицина | Обсуждение №{n}\n⚫ Источник — Threads")
    assert await env.feed.check_once() == 0                                    # повторов нет
    assert env.store.meta(lf.META_FEED_STATE) == lf.STATE_OK
    assert env.store.feed_sent(n, 1) == {OP1, OP2}
    dump = env.repo.dump_all_text()
    assert "Открыть карточку" not in dump and "t.me/" not in dump              # в БД только номера


async def test_feed_respects_notify_setting_and_taken_items(env):
    env.store.set_notify(OP2, False, NOW)
    n = env.add(1)
    taken = env.add(2)
    assert (await env.press(oq.ACTION_TAKE, taken, OP1)).ok
    await env.feed.check_once()
    assert env.account.sent == [(OP1, env.account.to(OP1)[0])]
    assert f"№{n}\n" in env.account.to(OP1)[0]


async def test_open_card_checks_id_role_and_state(env):
    n = env.add(1)
    for uid in (STRANGER, NO_ROLE):
        result = await env.dispatcher.open_card(f"thq_v_{n}", uid)
        assert not result.ok and result.toast == oq.DENIED
    assert env.bot.messages == {}
    assert (await env.dispatcher.open_card("thd_v_1", OP1)).toast == oq.LINK_STALE
    assert (await env.dispatcher.open_card("thq_v_999", OP1)).toast == oq.NOT_FOUND
    opened = await env.dispatcher.open_card(f"thq_v_{n}", OP1)
    assert opened.ok
    text, rows = env.bot.of(OP1)[0]
    assert text.startswith(f"💊 Медицина | Новое обсуждение №{n}\n") and _urls(rows) == []
    assert _labels(rows) == ["🙋 Взять в работу", "⏭ Пропустить"]
    assert (await env.dispatcher.open_card(f"thq_v_{n}", OP2)).ok
    # OP1 берёт — открытая у OP2 карточка обновляется, ссылка на публикацию только у взявшего
    assert (await env.press(oq.ACTION_TAKE, n, OP1)).ok
    op2_text, op2_rows = env.bot.of(OP2)[0]
    assert "📋 Статус — 🔒 В работе: Оператор 1" in op2_text and op2_rows == []
    mine = await env.dispatcher.open_card(f"thq_v_{n}", OP1)
    assert "🙋 В работе у вас" in mine.text and _urls(mine.rows) == [link(n)]
    late = await env.dispatcher.open_card(f"thq_v_{n}", OP2)
    assert late.ok and "🔒 В работе: Оператор 1" in late.text and late.rows == []
    assert (await env.press(oq.ACTION_ANSWERED, n, OP1)).ok
    closed = await env.dispatcher.open_card(f"thq_v_{n}", OP2)
    assert closed.ok and "✅" in closed.text and closed.rows == []


async def test_return_sends_second_round_except_returner_and_skippers(env, qcfg):
    n = env.add(1)
    await env.feed.check_once()
    assert (await env.press(oq.ACTION_TAKE, n, OP1)).ok
    assert (await env.press(oq.ACTION_RETURN, n, OP1)).ok
    assert env.bot.messages == {}                       # бот о возврате не рассылает
    assert await env.feed.check_once() == 1
    again = env.account.to(OP2)
    assert len(again) == 2 and "↩️ Снова свободно" in again[1] and len(env.account.to(OP1)) == 1
    # второй возврат: OP2 вернул, OP1 пропустил — уведомлять некого
    assert (await env.press(oq.ACTION_SKIP, n, OP1)).ok
    assert (await env.press(oq.ACTION_TAKE, n, OP2)).ok
    assert (await env.press(oq.ACTION_RETURN, n, OP2)).ok
    assert await env.feed.check_once() == 0
    # notify_on_return: false — только первичные уведомления
    quiet = lf.ThreadsLeadFeed(env.store, replace(qcfg, notify_on_return=False), env.account.send,
                               clock=lambda: env.now, gap_seconds=0)
    quiet.set_targets({OP1: OP1, OP2: OP2})
    m = env.add(2)
    assert (await env.press(oq.ACTION_TAKE, m, OP1)).ok and (await env.press(oq.ACTION_RETURN, m, OP1)).ok
    before = len(env.account.sent)
    assert await quiet.check_once() == 0 and len(env.account.sent) == before


async def test_auto_return_reaches_others(env):
    n = env.add(1)
    await env.feed.check_once()
    assert (await env.press(oq.ACTION_TAKE, n, OP1)).ok
    env.now = NOW + timedelta(minutes=env.cfg.take_timeout_minutes + 1)
    await env.dispatcher.check_once()                    # автовозврат (бот уведомляет взявшего)
    assert env.store.get(n).status == oq.NEW
    assert await env.feed.check_once() == 1 and "↩️ Снова свободно" in env.account.to(OP2)[-1]


async def test_operators_with_bot_card_are_not_duplicated(env):
    n = env.add(1)
    env.store.record_card(n, OP1, 55, NOW)               # карточка из прежнего режима bot
    await env.feed.check_once()
    assert [u for u, _ in env.account.sent] == [OP2]


async def test_flood_wait_pauses_feed(env):
    env.add(1)
    env.account.fail[OP1] = FloodWaitError(120)
    assert await env.feed.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_PAUSED
    del env.account.fail[OP1]
    env.now = NOW + timedelta(seconds=60)
    assert await env.feed.check_once() == 0
    env.now = NOW + timedelta(seconds=121)
    assert await env.feed.check_once() == 2


async def test_one_unreachable_recipient_does_not_block_others(env):
    env.add(1)
    env.account.fail[OP2] = RuntimeError("blocked")
    assert await env.feed.check_once() == 1 and env.account.to(OP1)
    del env.account.fail[OP2]
    env.now = NOW + timedelta(minutes=1)
    assert await env.feed.check_once() == 0               # повтор не раньше 5 мин
    env.now = NOW + timedelta(minutes=6)
    assert await env.feed.check_once() == 1 and env.account.to(OP2)


async def test_no_bot_username_or_recipients_is_reported(env, qcfg):
    env.add(1)
    env.store.set_meta(lf.META_BOT_USERNAME, "")
    assert await env.feed.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_NO_BOT
    override = lf.ThreadsLeadFeed(env.store, replace(qcfg, deep_link_bot="Other_Bot"), env.account.send,
                                  clock=lambda: env.now, gap_seconds=0)
    override.set_targets({NO_ROLE: NO_ROLE})
    assert await override.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_NO_RECIPIENTS
    override.set_targets({OP1: OP1})
    assert await override.check_once() == 1 and "https://t.me/Other_Bot?start=thq_v_" in env.account.sent[0][1]


async def test_run_loop_resolves_recipients_and_survives_errors(env, monkeypatch):
    import asyncio

    class _Client:
        def __init__(self):
            self.calls = []

        async def get_entity(self, target):
            self.calls.append(target)
            if target == "@gone":
                raise ValueError("no user")
            return SimpleNamespace(id={"op1": OP1, "@op1": OP1}.get(str(target).lower(), OP2))

    client = _Client()
    env.add(1)
    checks = {"n": 0}
    real = env.feed.check_once

    async def flaky():
        checks["n"] += 1
        if checks["n"] == 1:
            raise RuntimeError("database is locked")
        if checks["n"] >= 3:
            raise asyncio.CancelledError
        return await real()

    async def ready():
        return None

    monkeypatch.setattr(env.feed, "check_once", flaky)
    env.feed.set_targets({})
    with pytest.raises(asyncio.CancelledError):
        await lf.run_user_account_feed(client, ready, env.feed, ["op1", "@op1", OP2, "@gone"], poll_seconds=0)
    assert set(env.feed.targets) == {OP1, OP2} and client.calls == ["op1", "@op1", OP2, "@gone"]
    assert len(env.account.sent) == 2                     # первая ошибка не остановила ленту


async def test_all_sends_failing_is_not_reported_as_ok(env):
    env.add(1)
    env.account.fail[OP1] = RuntimeError("restricted")
    env.account.fail[OP2] = RuntimeError("restricted")
    assert await env.feed.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_FAILING
    for minutes in (6, 17, 38):                          # 5, 10, 20 мин отсрочки
        env.now = NOW + timedelta(minutes=minutes)
        await env.feed.check_once()
    assert env.store.meta(lf.META_FEED_FAILING) == "2"
    assert env.store.meta(lf.META_FEED_SENT_AT) is None


async def test_connection_error_pauses_feed_without_penalising_recipients(env):
    env.add(1)
    env.account.fail[OP1] = ConnectionError("disconnected")
    assert await env.feed.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_FAILING
    del env.account.fail[OP1]
    env.now = NOW + timedelta(seconds=30)
    assert await env.feed.check_once() == 0             # пауза минуту
    env.now = NOW + timedelta(seconds=61)
    assert await env.feed.check_once() == 2             # обоим сразу, без отсрочки 5 мин
    assert env.store.meta(lf.META_FEED_STATE) == lf.STATE_OK


async def test_peer_flood_pauses_for_half_an_hour(env):
    env.add(1)
    env.account.fail[OP1] = PeerFloodError()
    await env.feed.check_once()
    del env.account.fail[OP1]
    env.now = NOW + timedelta(minutes=29)
    assert await env.feed.check_once() == 0
    env.now = NOW + timedelta(minutes=31)
    assert await env.feed.check_once() == 2


async def test_busy_database_does_not_cause_a_resend(env, monkeypatch):
    env.add(1)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(env.store, "record_feed", locked)
    assert await env.feed.check_once() == 2             # три попытки записи на каждое, затем — в памяти
    assert await env.feed.check_once() == 0 and len(env.account.sent) == 2


async def test_skipped_by_all_feed_recipients_closes_card(env):
    n = env.add(1)
    await env.feed.check_once()
    assert env.store.meta(oq.META_FEED_RECIPIENTS) == f"{OP1},{OP2}"   # ADMIN вне LEAD_FORWARD_TO
    assert (await env.press(oq.ACTION_SKIP, n, OP1)).ok
    assert env.store.get(n).status == oq.NEW
    assert (await env.press(oq.ACTION_SKIP, n, OP2)).ok
    assert env.store.get(n).status == oq.SKIPPED


async def test_feed_stays_silent_when_admin_bot_delivers_itself(env, qcfg):
    env.add(1)
    env.store.set_meta(oq.META_DISPATCHER_DELIVERY, "bot")
    assert await env.feed.check_once() == 0 and env.store.meta(lf.META_FEED_STATE) == lf.STATE_MODE_MISMATCH
    await env.dispatcher.check_once()                    # админ-бот в режиме user_account публикует режим
    assert env.store.meta(oq.META_DISPATCHER_DELIVERY) == "user_account"
    assert await env.feed.check_once() == 2


async def test_first_enable_skips_accumulated_backlog(env):
    old = env.add(1)
    env.now = NOW + timedelta(hours=2)
    fresh = env.add(2)
    assert await env.feed.check_once() == 2
    assert all(f"№{fresh}\n" in text for _uid, text in env.account.sent)
    assert env.store.get(old).status == oq.NEW            # в очереди и в боте осталась, просто без рассылки


async def test_reopening_link_keeps_one_live_copy(env):
    n = env.add(1)
    first = await env.dispatcher.open_card(f"thq_v_{n}", OP1)
    second = await env.dispatcher.open_card(f"thq_v_{n}", OP1)
    assert first.ok and second.ok
    copies = [t for t, _ in env.bot.of(OP1)]
    assert copies[0] == f"↪️ №{n}: карточка открыта заново — актуальная ниже."
    assert copies[1].startswith(f"💊 Медицина | Новое обсуждение №{n}") and len(env.store.views(n)) == 1


async def test_switch_back_to_bot_mode_does_not_duplicate(env, qcfg):
    n = env.add(1)
    await env.feed.check_once()
    bot_mode = oq.OperatorQueueDispatcher(env.store, replace(qcfg, delivery="bot"), env.bot.send, env.bot.edit,
                                          clock=lambda: env.now)
    assert await bot_mode.check_once() == 1             # только ADMIN, у которого уведомления не было
    assert [c for c, _m in env.bot.messages] == [ADMIN] and env.store.get(n).status == oq.NEW


async def test_run_loop_survives_failing_wait_ready_and_retries_resolution(env):
    async def broken():
        raise RuntimeError("not authorised")

    await lf.run_user_account_feed(object(), broken, env.feed, [OP1], poll_seconds=0)   # возвращается, не падает

    import asyncio

    class _Cached:
        def __init__(self):
            self.calls = 0

        async def get_input_entity(self, target):
            self.calls += 1
            if self.calls == 1:
                raise ValueError("not in cache yet")
            return SimpleNamespace(user_id=OP1)

    async def ready():
        return None

    client = _Cached()
    env.feed.set_targets({})
    checks = {"n": 0}
    real = env.feed.check_once

    async def counted():
        checks["n"] += 1
        if checks["n"] >= 3:
            raise asyncio.CancelledError
        return await real()

    env.feed.check_once = counted
    with pytest.raises(asyncio.CancelledError):
        await lf.run_user_account_feed(client, ready, env.feed, ["op1"], poll_seconds=0, retry_seconds=(0,))
    assert set(env.feed.targets) == {OP1} and client.calls == 2


# ---------------- админ-бот: /start по ссылке ----------------

class _FakeClient:
    def __init__(self):
        self.handlers = []

    def on(self, _event):
        def deco(fn):
            self.handlers.append(fn)
            return fn
        return deco


class _Controller:
    """Записывает, что дошло до обычной обработки текста (доверенные
    администраторы / участники раздела / отказ)."""

    def __init__(self):
        self.calls = []

    def main_menu_extra_labels(self):
        return []

    async def handle_text(self, text, *, chat_id, telegram_user_id):
        from reader.inviter_admin_bot.conversation import BotReply
        from reader.inviter_admin_bot.handlers import ACCESS_DENIED_TEXT
        self.calls.append((text, telegram_user_id))
        return BotReply(text=ACCESS_DENIED_TEXT)


class _MessageEvent:
    def __init__(self, text, sender_id):
        self.raw_text = text
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.responses = []

    async def respond(self, text, **_kwargs):
        self.responses.append(text)


async def test_admin_bot_opens_card_from_start_link(env):
    from reader.inviter_admin_bot import handlers
    client = _FakeClient()
    controller = _Controller()
    handlers.register(client, controller, operator_queue=env.dispatcher)
    on_message = client.handlers[0]
    n = env.add(1)
    ok = _MessageEvent(f"/start thq_v_{n}", OP1)
    await on_message(ok)
    # оператор — до проверки доверенных администраторов, карточку шлёт диспетчер
    assert ok.responses == [] and controller.calls == []
    assert env.bot.of(OP1)[0][0].startswith(f"💊 Медицина | Новое обсуждение №{n}")
    gone = _MessageEvent("/start thq_v_999", OP1)
    await on_message(gone)
    assert gone.responses == [oq.NOT_FOUND]
    # без роли / посторонний / демо-ссылка без демо / очередь выключена —
    # обычный /start контроллера, о разделе ничего не сообщается
    for text, uid in ((f"/start thq_v_{n}", STRANGER), (f"/start thq_v_{n}", NO_ROLE), ("/start thd_v_1", OP1)):
        event = _MessageEvent(text, uid)
        await on_message(event)
        assert controller.calls[-1] == ("/start", uid) and event.responses == [handlers.ACCESS_DENIED_TEXT]
    assert env.bot.of(STRANGER) == [] and env.bot.of(NO_ROLE) == []
    client_off = _FakeClient()
    controller_off = _Controller()
    handlers.register(client_off, controller_off, operator_queue=None)
    await client_off.handlers[0](_MessageEvent(f"/start thq_v_{n}", OP1))
    assert controller_off.calls == [("/start", OP1)]


async def test_admin_bot_routes_demo_links_to_demo():
    from reader.inviter_admin_bot import handlers

    class _Demo:
        def __init__(self):
            self.opened = []

        def allowed(self, uid):
            return uid == ADMIN

        async def open_card(self, payload, uid):
            self.opened.append((payload, uid))
            return oq.ActionResult(False, "🧪 Демо-режим выключен — включите его в «⚙️ Настройки».")

    demo, controller, client = _Demo(), _Controller(), _FakeClient()
    handlers.register(client, controller, operator_queue=None, threads_demo=demo)
    event = _MessageEvent("/start thd_v_3", ADMIN)
    await client.handlers[0](event)
    assert demo.opened == [("thd_v_3", ADMIN)] and controller.calls == [] and "выключен" in event.responses[0]
    await client.handlers[0](_MessageEvent("/start thd_v_3", OP1))      # не администратор
    assert demo.opened == [("thd_v_3", ADMIN)] and controller.calls == [("/start", OP1)]


async def test_admin_bot_publishes_username_for_links(env):
    from reader.inviter_admin_bot import main as bot_main

    class _Me:
        username = "Real_Admin_Bot"

    class _Client:
        async def get_me(self):
            return _Me()

    demo = SimpleNamespace(demo=SimpleNamespace(bot_username=None))
    await bot_main._publish_bot_username(_Client(), env.store, demo)
    assert env.store.meta(lf.META_BOT_USERNAME) == "Real_Admin_Bot" and demo.demo.bot_username == "Real_Admin_Bot"

    class _Broken:
        async def get_me(self):
            raise ConnectionError("offline")

    await bot_main._publish_bot_username(_Broken(), env.store, None)   # не падает


# ---------------- демо-режим ----------------

VLADIMIR, AUTO, ALENA = 685137235, 7603387662, 410811386


async def test_demo_shows_notification_then_card_by_link(tmp_path, base_cfg):
    bot, account = _Bot(), _Account()

    async def send_html(chat_id, text):
        return await account.send(chat_id, text)

    demo = DemoMode(base_cfg, tmp_path / "threads_operator_demo", bot.send, bot.edit, clock=lambda: NOW,
                    back_row=[("⬅️ В раздел", cb.home(D))], send_html=send_html)
    demo.bot_username = BOT
    ui = ThreadsDemoUI(demo, is_trusted=lambda uid: False)
    try:
        assert demo.feed_mode
        reply = await ui.handle_screen(cb.demo(D, "on"), VLADIMIR)
        assert "🔗 Открыть карточку" in reply.text
        notes = account.to(VLADIMIR)
        assert notes and notes[0].startswith("🧪 ТЕСТ · 💊 Медицина | Обсуждение №1\n⚫ Источник — Threads\n📍 Тбилиси")
        assert f'href="https://t.me/{BOT}?start=thd_v_1"' in notes[0]
        assert bot.of(VLADIMIR) == [] or all("Новое обсуждение" not in t for t, _ in bot.of(VLADIMIR))
        assert account.to(AUTO) == [] and account.to(ALENA) == []            # только включившему
        opened = await ui.open_card("thd_v_1", VLADIMIR)
        assert opened.ok and opened.text.startswith("🧪 ТЕСТ · 💊 Медицина | Новое обсуждение №1\n")
        assert ["🙋 Взять в работу", "⏭ Пропустить", "⬅️ В раздел"] == _labels(opened.rows)
        assert (await ui.open_card("thd_v_1", ALENA)).toast == DENIED_TEXT
        assert "выключен" in (await ui.open_card("thd_v_1", AUTO)).toast     # админ, но демо не включал
        assert (await ui.open_card("thq_v_1", VLADIMIR)).toast == oq.LINK_STALE
        took = await ui.handle_card(oq.callback(oq.ACTION_TAKE, 1, test=True), VLADIMIR)
        assert took.ok
    finally:
        demo.close()


@pytest.mark.parametrize("with_sender", [False, True])
async def test_demo_without_link_target_keeps_bot_cards(tmp_path, base_cfg, with_sender):
    """Нет отправителя уведомлений или неизвестен username бота (get_me не
    удался) — демо не молчит: карточки присылает сам бот."""
    bot, account = _Bot(), _Account()

    async def send_html(chat_id, text):
        return await account.send(chat_id, text)

    demo = DemoMode(base_cfg, tmp_path / "threads_operator_demo", bot.send, bot.edit, clock=lambda: NOW,
                    send_html=send_html if with_sender else None)
    try:
        assert not demo.feed_mode and demo.feed is None
        await demo.enable(VLADIMIR, "Владимир")
        assert any("Новое обсуждение №1\n" in t for t, _ in bot.of(VLADIMIR)) and account.sent == []
    finally:
        demo.close()


# ---------------- контроль работоспособности ----------------

def _health(tmp_path, base_cfg, store_setup):
    cfg = replace(base_cfg, api=replace(base_cfg.api, token=replace(base_cfg.api.token, file=tmp_path / "t.json",
                                                                       env_var="THREADS_TEST_UNSET")),
                  operator_queue=replace(base_cfg.operator_queue, enabled=True))
    repo = ThreadsRepository(tmp_path / "threads.db")
    try:
        store = oq.OperatorQueueStore(repo.conn, demo=True)
        store.heartbeat(NOW)
        store_setup(store)
        return {c.key: c for c in health.evaluate(cfg, repo, TokenStore(tmp_path / "t.json"), NOW)}
    finally:
        repo.close()


def test_health_watches_user_account_feed(tmp_path, base_cfg):
    checks = _health(tmp_path, base_cfg, lambda s: None)
    assert checks["feed"].level == health.CRITICAL and "не запускалась" in checks["feed"].text
    assert checks["dispatcher"].text == "карточки обрабатываются"

    def fresh(state):
        def setup(store):
            store.set_meta(lf.META_FEED_AT, oq._fmt(NOW - timedelta(minutes=1)))
            store.set_meta(lf.META_FEED_STATE, state)
        return setup

    assert _health(tmp_path, base_cfg, fresh(lf.STATE_OK))["feed"].level == health.OK
    assert _health(tmp_path, base_cfg, fresh(lf.STATE_PAUSED))["feed"].level == health.WARN
    no_bot = _health(tmp_path, base_cfg, fresh(lf.STATE_NO_BOT))["feed"]
    assert no_bot.level == health.CRITICAL and "username админ-бота" in no_bot.text

    def stale(store):
        store.set_meta(lf.META_FEED_AT, oq._fmt(NOW - timedelta(minutes=30)))
        store.set_meta(lf.META_FEED_STATE, lf.STATE_OK)

    assert "молчит 30 мин" in _health(tmp_path, base_cfg, stale)["feed"].text
    assert _health(tmp_path, base_cfg, fresh(lf.STATE_FAILING))["feed"].level == health.CRITICAL
    assert _health(tmp_path, base_cfg, fresh(lf.STATE_MODE_MISMATCH))["feed"].level == health.CRITICAL

    def extras(store):
        fresh(lf.STATE_OK)(store)
        store.set_meta(lf.META_FEED_FAILING, "1")
        store.set_meta(lf.META_FEED_WITHOUT_ROLE, "1")
        store.set_meta(oq.META_DISPATCHER_DELIVERY, "bot")

    checks = _health(tmp_path, base_cfg, extras)
    assert checks["feed_recipients"].level == health.WARN and checks["feed_roles"].level == health.WARN
    assert checks["delivery"].level == health.CRITICAL and "«bot»" in checks["delivery"].text


def test_health_feed_threshold_follows_poll_interval(tmp_path, base_cfg):
    def twelve_minutes_ago(store):
        store.set_meta(lf.META_FEED_AT, oq._fmt(NOW - timedelta(minutes=12)))
        store.set_meta(lf.META_FEED_STATE, lf.STATE_OK)

    assert _health(tmp_path, base_cfg, twelve_minutes_ago)["feed"].level == health.CRITICAL   # poll 20 с
    slow = replace(base_cfg, operator_queue=replace(base_cfg.operator_queue, poll_seconds=300))
    assert _health(tmp_path, slow, twelve_minutes_ago)["feed"].level == health.OK             # 3 × 5 мин


# ---------------- reader/main.py ----------------

def test_reader_builds_feed_only_when_enabled(tmp_path):
    import reader.main as reader_main

    source = SimpleNamespace(client=object(), wait_until_ready=None)
    with_targets = SimpleNamespace(app=SimpleNamespace(lead_forward_to=[OP1]))
    # выключено в конфигурации (как в репозитории) / нет получателей / сломанный файл
    assert reader_main.build_threads_feed(with_targets, source, config_path=CONFIG) == (None, None)
    empty = SimpleNamespace(app=SimpleNamespace(lead_forward_to=[]))
    assert reader_main.build_threads_feed(empty, source, config_path=CONFIG) == (None, None)
    broken = tmp_path / "broken.yaml"
    broken.write_text("operator_queue: [", encoding="utf-8")
    assert reader_main.build_threads_feed(with_targets, source, config_path=broken) == (None, None)
    raw = CONFIG.read_text(encoding="utf-8")
    raw = raw.replace("  enabled: false\n  direction: medicine_tbilisi", "  enabled: true\n  direction: medicine_tbilisi", 1)
    raw = raw.replace("  db_file: data/threads_monitor.db", f"  db_file: {(tmp_path / 'q.db').as_posix()}", 1)
    enabled = tmp_path / "enabled.yaml"
    enabled.write_text(raw, encoding="utf-8")
    coroutine, repository = reader_main.build_threads_feed(with_targets, source, config_path=enabled)
    try:
        assert coroutine is not None and repository is not None
    finally:
        coroutine.close()
        repository.close()
    bot_mode = tmp_path / "bot.yaml"
    bot_mode.write_text(raw.replace("  delivery: user_account", "  delivery: bot", 1), encoding="utf-8")
    assert reader_main.build_threads_feed(with_targets, source, config_path=bot_mode) == (None, None)


# ---------------- Telegram-лиды: только строка источника ----------------

def test_telegram_lead_gets_source_line_only():
    from reader.core.models import LeadEvent, Message, ScenarioMatch
    from reader.sinks import telegram_lead_delivery as tld

    message = Message(id=1, chat_id=-100999, chat_title="Test group", sender_id=111, sender_username="ivan",
                      sender_name=None, text="нужна страховка", date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                      link="https://t.me/testgroup/1")
    event = LeadEvent(message=message, matches=[ScenarioMatch(scenario_name="osago", matched_keywords=["страховка"])])
    assert tld._format_context(event) == ("🔵 Источник — Telegram\n"
                                          "📍 **Test group**\n"
                                          "👤 @ivan\n"
                                          "🎯 Совпадения: страховка\n"
                                          "🔗 [Открыть оригинал](https://t.me/testgroup/1)")
    assert tld._format(event).startswith("🔵 Источник — Telegram\nГруппа: Test group\nАвтор: ivan\n\nнужна страховка")
