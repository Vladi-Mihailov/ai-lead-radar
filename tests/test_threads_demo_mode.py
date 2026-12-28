"""Демо-режим раздела «💊 Медицина | Тбилиси» в существующем админ-боте:
только администраторам, карточки «🧪 ТЕСТ» только включившим демо, своя
БД, кнопки thd_ не пересекаются с рабочими, переживает перезапуск.
Без сети: отправка в Telegram подменена."""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.threads_demo import DENIED_TEXT, ThreadsDemoUI
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.demo_mode import DEMO_POSTS, DemoMode, wipe

NOW = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)
VLADIMIR, AUTO, ALENA, BOT_ADMIN, STRANGER = 685137235, 7603387662, 410811386, 111, 999
D = "medicine_tbilisi"


class _Telegram:
    def __init__(self):
        self.next_id = 500
        self.messages: dict[tuple[int, int], tuple[str, list]] = {}

    async def send(self, chat_id, text, rows):
        self.next_id += 1
        self.messages[(chat_id, self.next_id)] = (text, rows)
        return self.next_id

    async def edit(self, chat_id, message_id, text, rows):
        self.messages[(chat_id, message_id)] = (text, rows)

    def cards(self, chat_id):
        return [(m, v) for (c, m), v in sorted(self.messages.items()) if c == chat_id and "\n⚫ " in v[0]]


class _Env:
    def __init__(self, tmp_path):
        self.base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
        self.dir = tmp_path / "threads_operator_demo"
        self.tg = _Telegram()
        self.now = NOW
        self.open()

    def open(self):
        self.demo = DemoMode(self.base, self.dir, self.tg.send, self.tg.edit, clock=lambda: self.now,
                             back_row=[("⬅️ В раздел", cb.home(D))])
        self.ui = ThreadsDemoUI(self.demo, is_trusted=lambda uid: uid == BOT_ADMIN)

    def close(self):
        self.demo.close()

    async def screen(self, action, uid):
        return await self.ui.handle_screen(cb.demo(D, action), uid)

    async def press(self, action, item_id, uid, message_id=None):
        return await self.ui.handle_card(oq.callback(action, item_id, test=True), uid, message_id=message_id)


@pytest.fixture
def env(tmp_path):
    e = _Env(tmp_path)
    yield e
    e.close()


async def test_only_admins_can_open_or_use_demo(env):
    for uid in (ALENA, STRANGER):
        reply = await env.screen("on", uid)
        assert reply.text == DENIED_TEXT
        assert not (await env.press(oq.ACTION_TAKE, 1, uid)).ok
    assert env.demo.members() == [] and env.tg.messages == {}
    reply = await env.screen("menu", BOT_ADMIN)  # доверенный администратор бота — тоже администратор
    assert reply.text.startswith("🧪 Демо-режим (ТЕСТ)") and "▶️ Включить демо" in str(reply.inline_rows)


async def test_enabled_admin_gets_test_cards_only_himself(env):
    reply = await env.screen("on", VLADIMIR)
    assert "Демо-режим включён" in reply.text and "⏹ Выключить демо" in str(reply.inline_rows)
    cards = env.tg.cards(VLADIMIR)
    assert len(cards) == 5
    text, rows = cards[0][1]
    assert text.startswith("🧪 ТЕСТ · 💊 Медицина | Новое обсуждение №000001\n\n⚫ Источник — Threads\n📍 Тбилиси")
    assert all(data.startswith(b"thd_") for row in rows for _l, data in row)
    # второй администратор демо не включал, оператор и посторонние — тем более
    assert env.tg.cards(AUTO) == [] and env.tg.cards(ALENA) == []
    # шумовые публикации (продавец, другой город, опыт, «уже нашла») не стали карточками
    assert env.demo.store.count_items(oq.OPEN_STATUSES) == 5


async def test_demo_card_workflow_and_isolation(env):
    await env.screen("on", VLADIMIR)
    await env.screen("on", AUTO)
    await env.demo.check_once()
    message_id, (text, rows) = env.tg.cards(AUTO)[0]
    item = 1
    taken = await env.press(oq.ACTION_TAKE, item, VLADIMIR)
    assert taken.ok
    assert not (await env.press(oq.ACTION_TAKE, item, AUTO)).ok        # уже в работе
    # рабочий диспетчер тестовую кнопку не принимает
    prod = oq.OperatorQueueDispatcher(env.demo.store, env.base.operator_queue, env.tg.send, env.tg.edit)
    assert not (await prod.handle_callback(oq.callback(oq.ACTION_ANSWERED, item, test=True), VLADIMIR)).ok
    mine = [v for _m, v in env.tg.cards(VLADIMIR) if "№000001\n" in v[0]][0]
    assert "🔗 Открыть публикацию" in str(mine[1]) and "pharmmosttbilisi?demo=" in str(mine[1])
    done = await env.press(oq.ACTION_ANSWERED, item, VLADIMIR)
    assert done.ok and env.demo.store.get(item).status == oq.ANSWERED
    assert env.tg.messages[(AUTO, message_id)][0].startswith("🧪 ТЕСТ · 💊 Медицина | Обсуждение №000001")
    # отдельная БД демо
    assert (env.dir / "demo.db").exists()


async def test_more_reset_off_and_restart(env):
    await env.screen("on", VLADIMIR)
    reply = await env.screen("more", VLADIMIR)
    assert "Добавлено тестовых обсуждений: 5" in reply.text
    assert len(env.tg.cards(VLADIMIR)) == 10
    # перезапуск процесса: участники и очередь сохранены, дублей нет
    sent_before = len(env.tg.messages)
    env.close()
    env.open()
    assert env.demo.is_on(VLADIMIR)
    await env.demo.check_once()
    assert len(env.tg.messages) == sent_before
    for _ in range(3):
        await env.screen("more", VLADIMIR)
    assert env.demo.remaining() == 0 and len(env.tg.cards(VLADIMIR)) == len(DEMO_POSTS)
    assert "исчерпан" in (await env.screen("more", VLADIMIR)).text
    reply = await env.screen("reset", VLADIMIR)
    assert "начато заново: 5" in reply.text and env.demo.remaining() == len(DEMO_POSTS) - 5
    reply = await env.screen("off", VLADIMIR)
    assert "выключен" in reply.text and not env.demo.is_on(VLADIMIR)
    before = len(env.tg.messages)
    env.now = NOW + timedelta(minutes=30)
    assert await env.demo.check_once() == 0 and len(env.tg.messages) == before
    assert not (await env.press(oq.ACTION_TAKE, 1, VLADIMIR)).ok   # выключено — кнопки не работают


async def test_demo_auto_return_uses_short_timings(env):
    await env.screen("on", VLADIMIR)
    await env.screen("on", AUTO)
    await env.press(oq.ACTION_TAKE, 1, VLADIMIR)
    env.now = NOW + timedelta(minutes=8)   # 10 мин − 3 мин предупреждение
    await env.demo.check_once()
    warnings = [v for (c, _m), v in env.tg.messages.items() if c == VLADIMIR and v[0].startswith("🧪 ТЕСТ · ⏳")]
    assert len(warnings) == 1
    env.now = NOW + timedelta(minutes=11)
    await env.demo.check_once()
    assert env.demo.store.get(1).status == oq.NEW


def test_demo_data_dir_is_guarded(tmp_path):
    base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    with pytest.raises(ValueError):
        DemoMode(base, tmp_path / "data", None, None)
    with pytest.raises(ValueError):
        wipe(tmp_path / "data")


def test_settings_show_demo_entry_only_to_admins(tmp_path):
    from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
    from reader.inviter_admin_bot.threads_controller import ThreadsController
    from reader.threads_monitor.panel import ThreadsPanelService
    from reader.threads_monitor.storage import ThreadsRepository
    base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    cfg = replace(base, admin_panel_enabled=True)
    repo = ThreadsRepository(tmp_path / "threads.db", timezone_name=cfg.timezone)
    states = AdminBotConversationStateRepository(":memory:")
    try:
        controller = ThreadsController(ThreadsPanelService(cfg, repo), states, is_trusted=lambda _u: False,
                                       demo_available=True)
        settings = cb.view(D, cb.VIEW_SETTINGS, cb.NO_PERIOD)
        admin = controller.handle_callback(settings, chat_id=VLADIMIR, telegram_user_id=VLADIMIR)
        operator = controller.handle_callback(settings, chat_id=ALENA, telegram_user_id=ALENA)
        assert "🧪 Демо-режим (ТЕСТ)" in str(admin.inline_rows)
        assert "🧪 Демо-режим" not in str(operator.inline_rows)
        denied = controller.handle_callback(cb.demo(D, "on"), chat_id=ALENA, telegram_user_id=ALENA)
        assert "администраторам" in denied.text
    finally:
        states.close()
        repo.close()
