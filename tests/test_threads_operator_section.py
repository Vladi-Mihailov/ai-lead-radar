"""Рабочее место операторов в админ-боте («💊 Медицина | Тбилиси»): роли
(администратор / оператор), доступ к разделу для участников, не входящих в
доверенные администраторы бота, подразделы очереди, история, уведомления,
сводная статистика, словарь, Excel, кнопки-ссылки и правка нажатого
сообщения. Только синтетика: ссылки — домен .invalid, Telethon не нужен."""

import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.inviter.repository import (
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import InviterRuntimeStateRepository
from reader.inviter_admin_bot import handlers
from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot import threads_controller as tc
from reader.inviter_admin_bot import texts
from reader.inviter_admin_bot.conversation import AdminBotController, BotReply
from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
from reader.inviter_admin_bot.service import InviterAdminService
from reader.inviter_admin_bot.threads_controller import ThreadsController
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.panel import ThreadsPanelService
from reader.threads_monitor.storage import ThreadsRepository

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
TITLE = "💊 Медицина | Тбилиси"
D = "medicine_tbilisi"
BOT_ADMIN = 111222333          # доверенный администратор бота, не в списке операторов
VLADIMIR = 685137235           # ADMIN раздела (не доверенный в этом тесте)
AUTO = 7603387662              # ADMIN раздела
ALENA = 410811386              # OPERATOR раздела
STRANGER = 999888777


class _NoAuth:
    async def cancel(self, chat_id):
        return None


def link(n: int) -> str:
    return f"https://threads.demo.invalid/post/DEMO-{n:04d}"


class _Fx:
    def __init__(self, tmp_path, *, queue=True, inbound=None, delivery="bot"):
        cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
        token_cfg = replace(cfg.api.token, file=tmp_path / "token.json", env_var="THREADS_TEST_UNSET")
        q = replace(cfg.operator_queue, enabled=queue, delivery=delivery)
        self.cfg = replace(cfg, api=replace(cfg.api, token=token_cfg), admin_panel_enabled=True, operator_queue=q)
        db = tmp_path / "users.db"
        self.closables = [
            TelegramAccountRepository(db), InviteCampaignRepository(db), UserCampaignInviteRepository(db),
            InviterRuntimeStateRepository(db),
        ]
        self.states = AdminBotConversationStateRepository(":memory:")
        self.service = InviterAdminService(*self.closables, db_path=db, trusted_admin_user_ids=frozenset({BOT_ADMIN}))
        self.repo = ThreadsRepository(tmp_path / "threads.db", timezone_name=self.cfg.timezone)
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)
        self.now = NOW
        self.panel = ThreadsPanelService(self.cfg, self.repo, clock=lambda: self.now, inbound=inbound)
        self.threads = ThreadsController(self.panel, self.states, is_trusted=self.service.is_trusted,
                                         trusted_ids=(BOT_ADMIN,))
        self.controller = AdminBotController(self.service, _NoAuth(), self.states,
                                             sync_client_factory=lambda a: None, threads=self.threads)

    def add(self, n, minutes_ago=5, category="PURCHASE_REQUEST"):
        return self.store.enqueue(direction=D, post_fp=f"{n:064x}", category=category, geo="TBILISI_CONFIRMED",
                                  posted_at=self.now - timedelta(minutes=minutes_ago), now=self.now,
                                  permalink=link(n))

    def click(self, data, user):
        return self.controller.handle_threads_callback(data, chat_id=user, telegram_user_id=user)

    async def say(self, text, user):
        return await self.controller.handle_text(text, chat_id=user, telegram_user_id=user)

    def close(self):
        for c in self.closables + [self.states, self.repo]:
            c.close()


@pytest.fixture
def fx(tmp_path):
    f = _Fx(tmp_path)
    yield f
    f.close()


def _labels(reply):
    return [label for row in (reply.inline_rows or []) for label, _ in row]


def _data(reply, label):
    for row in reply.inline_rows or []:
        for text, data in row:
            if text == label or text.startswith(label):
                return data
    raise AssertionError(f"нет кнопки {label!r} среди {_labels(reply)}")


# ---------------- роли и доступ ----------------

def test_roles_resolved_from_config_and_trusted_fallback(fx):
    assert fx.threads.role(VLADIMIR) == "admin" and fx.threads.role(AUTO) == "admin"
    assert fx.threads.role(ALENA) == "operator"
    assert fx.threads.role(BOT_ADMIN) == "admin"      # доверенный администратор бота
    assert fx.threads.role(STRANGER) is None
    assert fx.threads.is_member(VLADIMIR) and not fx.threads.is_member(BOT_ADMIN)


async def test_section_member_sees_only_the_section(fx):
    start = await fx.say("/start", VLADIMIR)
    assert start.member_menu == (TITLE,) and not start.show_main_menu
    home = await fx.say(TITLE, VLADIMIR)
    assert home.text.startswith(TITLE) and "Роль: администратор" in home.text
    assert "👥 Операторы" in _labels(home)
    # остальные разделы бота недоступны: на любые их кнопки — только меню раздела
    other = await fx.say(texts.ACCOUNTS_LABEL, VLADIMIR)
    assert other.member_menu == (TITLE,) and "Аккаунт" not in other.text
    assert fx.controller.handle_account_open(1, telegram_user_id=VLADIMIR).text == texts.ACCESS_DENIED_TEXT
    # посторонний — как раньше
    assert (await fx.say(TITLE, STRANGER)).text == texts.ACCESS_DENIED_TEXT
    assert fx.click(cb.home(D), STRANGER).text == texts.ACCESS_DENIED_TEXT


async def test_operator_menu_and_admin_only_screens(fx):
    home = await fx.say(TITLE, ALENA)
    assert "Роль: оператор" in home.text and "🔔 уведомления включены" in home.text
    assert _labels(home) == ["🔥 Новые обсуждения", "🙋 В работе", "✅ Обработанные", "📋 История",
                             "📊 Статистика", "💊 Словарь препаратов", "⚙️ Настройки"]
    stats = fx.click(_data(home, "📊 Статистика"), ALENA)
    assert "📤 Выгрузить Excel" not in _labels(stats) and "📥 Входящие заявки" not in _labels(stats)
    for view in (cb.VIEW_EXCEL, cb.VIEW_INTAKE, cb.VIEW_MEMBERS, cb.VIEW_OPERATORS, cb.VIEW_NEW_TERMS):
        assert fx.click(cb.view(D, view), ALENA).text == tc.ADMIN_ONLY_TEXT, view
    assert fx.click(cb.toggle(D, False), ALENA).text == tc.ADMIN_ONLY_TEXT
    assert fx.repo.direction_override(D) is None
    settings = fx.click(cb.view(D, cb.VIEW_SETTINGS), ALENA)
    assert _labels(settings) == ["🔕 Выключить мои уведомления", texts.BACK_BUTTON_LABEL]
    assert "Бюджет API" not in settings.text
    dictionary = fx.click(cb.view(D, cb.VIEW_DICTIONARY), ALENA)
    assert "🆕 Новые названия на проверке" not in _labels(dictionary)


async def test_custom_period_for_member_returns_member_menu_on_cancel(fx):
    reply = fx.click(cb.view(D, cb.VIEW_STATS_MAIN, cb.PERIOD_CUSTOM), ALENA)
    assert reply.show_cancel_button
    ok = await fx.say("20.12.2026-27.12.2026", ALENA)
    assert "📊 Статистика" in ok.text and "20.12–27.12" in ok.text
    fx.click(cb.view(D, cb.VIEW_STATS_MAIN, cb.PERIOD_CUSTOM), ALENA)
    cancel = await fx.say(texts.CANCEL_BUTTON_LABEL, ALENA)
    assert cancel.member_menu == (TITLE,) and fx.states.get(ALENA) is None


# ---------------- подразделы очереди ----------------

async def test_lists_open_cards_through_queue_callbacks(fx):
    a, b, c = fx.add(1), fx.add(2, category="DELIVERY_REQUEST"), fx.add(3)
    fx.store.claim(b, ALENA, NOW)
    fx.store.claim(c, AUTO, NOW)
    fx.store.close(c, AUTO, oq.ANSWERED, NOW + timedelta(minutes=4))
    home = await fx.say(TITLE, ALENA)
    assert "🔥 Новых — 1 · 🙋 В работе — 1 (у вас — 1)" in home.text
    new = fx.click(cb.view(D, cb.VIEW_NEW_LIST), ALENA)
    assert "🔥 Новые обсуждения — 1" in new.text and f"№{a} · 🛒 Покупка" in new.text
    assert _data(new, f"№{a}") == oq.callback(oq.ACTION_VIEW, a)
    work = fx.click(cb.view(D, cb.VIEW_WORK_LIST), VLADIMIR)
    assert f"№{b} · 🚚 Доставка · Алёна" in work.text
    done = fx.click(cb.view(D, cb.VIEW_DONE_LIST), ALENA)
    assert f"№{c} · ✅ Обработано · Автострахование" in done.text
    for reply in (new, work, done):
        assert "https://" not in reply.text and "invalid" not in reply.text
        assert not any(isinstance(data, str) for row in reply.inline_rows for _, data in row)


def test_list_pages(fx):
    ids = [fx.add(10 + i) for i in range(11)]
    first = fx.click(cb.view(D, cb.VIEW_NEW_LIST), ALENA)
    assert "(стр. 1 из 2)" in first.text and "▶️" in _labels(first) and "◀️" not in _labels(first)
    second = fx.click(_data(first, "▶️"), ALENA)
    assert "(стр. 2 из 2)" in second.text and f"№{ids[-1]}" in second.text
    assert "◀️" in _labels(second) and "▶️" not in _labels(second)
    assert cb.decode(b"thr_g:medicine_tbilisi:nq:9999") is None
    assert cb.decode(b"thr_g:medicine_tbilisi:xx:1") is None


def test_history_shows_staff_actions_only(fx):
    n = fx.add(30)
    fx.store.claim(n, ALENA, NOW)
    fx.store.release(n, ALENA, NOW + timedelta(minutes=1))
    reply = fx.click(cb.view(D, cb.VIEW_HISTORY), ALENA)
    assert f"№{n} · ↩️ возвращено в очередь — Алёна" in reply.text
    assert f"№{n} · 🙋 взято в работу — Алёна" in reply.text
    assert "14:01" in reply.text  # время — Тбилиси (UTC+4)
    assert "https://" not in reply.text


def test_notifications_toggle_per_operator(fx):
    settings = fx.click(cb.view(D, cb.VIEW_SETTINGS), ALENA)
    off = fx.click(_data(settings, "🔕 Выключить мои уведомления"), ALENA)
    assert "🔕 Уведомления выключены" in off.text and fx.store.notify_enabled(ALENA) is False
    assert fx.store.notify_enabled(VLADIMIR) is True  # у других не меняется
    assert "🔔 Включить мои уведомления" in _labels(off)
    on = fx.click(cb.notify(D, True), ALENA)
    assert "включены" in on.text and fx.store.notify_enabled(ALENA) is True
    # доверенный администратор бота вне списка операторов карточек не получает
    stale = fx.click(cb.notify(D, False), BOT_ADMIN)
    assert "не в списке операторов" in stale.text


def test_members_screen_for_admin(fx):
    fx.store.set_notify(ALENA, False, NOW)
    n = fx.add(40)
    fx.store.claim(n, AUTO, NOW)
    reply = fx.click(cb.view(D, cb.VIEW_MEMBERS), VLADIMIR)
    assert "• Владимир — администратор · 🔔 · в работе 0" in reply.text
    assert "• Автострахование — администратор · 🔔 · в работе 1" in reply.text
    assert "• Алёна — оператор · 🔕 · в работе 0" in reply.text
    assert "Ещё 1 доверенных администратора" in reply.text
    assert "🙋 Работа операторов" in _labels(reply)


def test_stats_main_has_queue_metrics_inbound_and_no_conversion_yet(tmp_path):
    f = _Fx(tmp_path, inbound=lambda start, end: {"surveys": 3, "contacts": 2, "answered": 1})
    try:
        a, b = f.add(50, minutes_ago=12), f.add(51)
        f.now = NOW + timedelta(minutes=6)
        f.store.claim(a, ALENA, f.now)
        f.store.close(a, ALENA, oq.ANSWERED, f.now)
        f.store.skip(b, VLADIMIR, f.now, all_operators=f.cfg.operator_queue.operator_ids())
        reply = f.click(cb.view(D, cb.VIEW_STATS_MAIN, "today"), VLADIMIR)
        text = reply.text
        assert "📊 Статистика — сегодня" in text.lower() or "📊 Статистика — Сегодня" in text
        assert "Передано операторам — 2" in text
        assert "Взято в работу — 1 · обработано — 1 (✅ ответ 1, ❌ неактуально 0) · пропусков — 1" in text
        assert "Среднее время реакции — 6 мин" in text
        assert "Задержка обнаружения — медиана" in text
        assert "Добровольные обращения (ФармМост, переход из Threads) — 2" in text
        assert "Конверсия обращений в заказы — появится после запуска заказов" in text
        assert "• Алёна: взято 1, ответов 1" in text and "результат по 100% взятых" in text
        assert "не считаются, пока публичный поиск не подтверждён" in text  # рынок — только при доступе
        for key in ("yesterday", "7d", "30d"):
            assert f"• {dict(tc.PERIOD_BUTTONS)[key]}" in _labels(f.click(cb.view(D, cb.VIEW_STATS_MAIN, key),
                                                                         VLADIMIR))
    finally:
        f.close()


def test_dictionary_lists_owner_priority_drugs(fx):
    reply = fx.click(cb.view(D, cb.VIEW_DICTIONARY), VLADIMIR)
    for name in ("Тирзетта", "Седжаро", "Мунджаро", "Оземпик", "Семавик", "Квинсента", "Вегови", "Саксенда",
                 "Тирзепатид", "Семаглутид"):
        assert f"• {name}" in reply.text, name
    assert "Мунджаро — тирзепатид" in reply.text
    assert "Седжаро — вещество не подтверждено" in reply.text
    assert "нет в словаре" not in reply.text
    assert "🆕 Новые названия на проверке" in _labels(reply)


def test_excel_has_queue_sheets_without_market_access(fx):
    import io
    import re
    import zipfile
    n = fx.add(60)
    fx.store.claim(n, ALENA, NOW)
    reply = fx.click(cb.view(D, cb.VIEW_EXCEL, "7d"), VLADIMIR)
    with zipfile.ZipFile(io.BytesIO(reply.document[1])) as z:
        names = re.findall(r'<sheet name="([^"]+)"', z.read("xl/workbook.xml").decode("utf-8"))
        blob = b"".join(z.read(n) for n in z.namelist()).decode("utf-8", "ignore")
    assert names == ["Источник", "Очередь", "Операторы"]
    assert "Алёна" in blob and "https://" not in blob.replace("http://schemas", "")


def test_queue_off_screens_explain_state(tmp_path):
    f = _Fx(tmp_path, queue=False)
    try:
        reply = f.click(cb.view(D, cb.VIEW_NEW_LIST), VLADIMIR)
        assert "Очередь обсуждений выключена" in reply.text
        assert "Очередь операторов выключена" in f.click(cb.view(D, cb.VIEW_STATS_MAIN), VLADIMIR).text
        assert f.threads.is_member(VLADIMIR)  # роль есть и при выключенной очереди
    finally:
        f.close()


# ---------------- handlers: клавиатура участника, ссылки, правка нажатого сообщения ----------------

class _Event:
    def __init__(self, data=None, sender_id=ALENA, message_id=None):
        self.data = data
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.message_id = message_id
        self.calls = []

    async def respond(self, text, *, buttons=None, file=None, force_document=False):
        self.calls.append(("respond", text, buttons))

    async def edit(self, text, *, buttons=None, link_preview=None):
        self.calls.append(("edit", text, buttons))

    async def answer(self, text=None, alert=False):
        self.calls.append(("answer", text, alert))


async def test_member_keyboard_and_url_buttons():
    event = _Event()
    await handlers._send_reply(event, BotReply(text="x", member_menu=(TITLE,)))
    labels = [getattr(b, "button", b).text for row in event.calls[0][2] for b in row]
    assert labels == [TITLE]
    event = _Event()
    await handlers._send_reply(event, BotReply(text="x", inline_rows=[[("🔗 Открыть публикацию", link(1))],
                                                                    [("⬅️ Назад", b"thr_h:medicine_tbilisi")]]))
    buttons = event.calls[0][2]
    assert getattr(buttons[0][0], "url", None) == link(1) and buttons[1][0].data == b"thr_h:medicine_tbilisi"


async def test_queue_button_edits_pressed_list_message(fx):
    class _Client:
        def __init__(self):
            self.handlers = []

        def on(self, _event):
            def deco(fn):
                self.handlers.append(fn)
                return fn
            return deco

    sent = {}

    async def send(chat, text, rows):
        sent[chat] = (text, rows)
        return 500 + len(sent)

    async def edit(chat, mid, text, rows):
        sent[(chat, mid)] = (text, rows)

    dispatcher = oq.OperatorQueueDispatcher(fx.store, fx.cfg.operator_queue, send, edit, clock=lambda: NOW,
                                            back_row=[("⬅️ В раздел", cb.home(D))])
    client = _Client()
    handlers.register(client, fx.controller, operator_queue=dispatcher)
    n = fx.add(70)
    view = _Event(oq.callback(oq.ACTION_VIEW, n), ALENA, message_id=42)
    await client.handlers[1](view)
    kind, text, buttons = view.calls[-1]
    assert kind == "edit" and text.startswith(f"💊 Медицина | Новое обсуждение №{n}")
    take = _Event(oq.callback(oq.ACTION_TAKE, n), ALENA, message_id=42)
    await client.handlers[1](take)
    assert take.calls[0][0] == "answer" and "в работе у вас" in take.calls[0][1]
    kind, text, buttons = take.calls[-1]
    urls = [getattr(b, "url", None) for row in buttons for b in row]
    assert kind == "edit" and link(70) in urls
    assert fx.store.get(n).status == oq.TAKEN and fx.store.get(n).operator_id == ALENA


async def test_section_roles_apply_only_to_queue_direction(tmp_path):
    """Роли operator_queue действуют только в направлении очереди: если очередь
    настроена на другое направление, участник раздела «Медицина» не видит и не
    открывает его, а доверенный администратор бота — видит."""
    f = _Fx(tmp_path)
    f.panel._cfg = replace(f.cfg, operator_queue=replace(f.cfg.operator_queue, direction="other_direction"))
    reply = await f.say("/start", ALENA)
    assert "⛔" in reply.text or TITLE not in (reply.member_menu or ())
    assert "⛔" in f.click(cb.home(D), ALENA).text
    assert "⛔" in f.click(cb.home(D), VLADIMIR).text
    assert "⛔" not in f.click(cb.home(D), BOT_ADMIN).text
    f.close()


def test_stats_source_filter_threads_telegram_all(fx, tmp_path):
    """«📊 Статистика»: фильтр «Все источники / ⚫ Threads / 🔵 Telegram»,
    период сохраняется. По медицине в Telegram-поиске нет сценария —
    это сказано прямо, а не «0»."""
    a = fx.add(1)
    fx.store.enqueue(direction=D, post_fp="f" * 64, category="PRICE_REQUEST", geo="TBILISI_CONFIRMED",
                     posted_at=fx.now, now=fx.now, permalink=link(2), source=oq.SOURCE_TELEGRAM)
    fx.store.claim(a, ALENA, fx.now)
    fx.store.close(a, ALENA, oq.ANSWERED, fx.now)
    main = fx.click(cb.view(D, cb.VIEW_STATS_MAIN, "today"), VLADIMIR)
    assert "Источник — Все источники" in main.text and "⚫ Threads" in main.text and "🔵 Telegram" in main.text
    assert "Передано операторам — 2" in main.text
    labels = [label for row in main.inline_rows for label, _d in row]
    assert labels[:3] == ["• Все источники", "⚫ Threads", "🔵 Telegram"]
    threads = fx.click(cb.stats_source(D, cb.SOURCE_THREADS, "7d"), ALENA)
    assert "Источник — ⚫ Threads" in threads.text and "Передано операторам — 1" in threads.text
    assert "обработано — 1" in threads.text and "• 7 дн" in str(threads.inline_rows)
    telegram = fx.click(cb.stats_source(D, cb.SOURCE_TELEGRAM, "today"), ALENA)
    assert "Источник — 🔵 Telegram" in telegram.text and "Передано операторам — 1" in telegram.text
    assert "нет сценария этого направления" in telegram.text
    assert "ФармМост" not in telegram.text  # обращения считаются по метке Threads
    assert cb.decode(cb.stats_source(D, cb.SOURCE_TELEGRAM, "today")).kind == "source"
    assert cb.decode(b"thr_f:medicine_tbilisi:vk:today") is None
