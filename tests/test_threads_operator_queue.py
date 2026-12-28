"""Очередь обсуждений для операторов: допуск в очередь (только спрос в
Тбилиси), атомарное взятие, несколько операторов, личный пропуск, возврат
по таймауту, истечение, статистика сотрудников, стирание ссылок, доступ.
Только синтетика: ссылки — домен .invalid, Telegram не используется."""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
import pytest

from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.api_client import ThreadsApiClient
from reader.threads_monitor.config import ThreadsConfigError, load_threads_config
from reader.threads_monitor.factory import build_classifier
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost
from reader.threads_monitor.storage import ThreadsRepository

CONFIG = PROJECT_ROOT / "config" / "threads_directions.yaml"
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
OP1, OP2, STRANGER = 1001, 1002, 4242


def link(n: int) -> str:
    return f"https://threads.demo.invalid/post/DEMO-{n:04d}"


@pytest.fixture(scope="module")
def base_cfg():
    return load_threads_config(CONFIG, root=PROJECT_ROOT)


@pytest.fixture
def qcfg(base_cfg):
    return replace(base_cfg.operator_queue, enabled=True, operators=((OP1, "Оператор 1"), (OP2, "Оператор 2")))


class _Telegram:
    """Подделка отправки/редактирования: хранит последнюю версию каждой копии."""

    def __init__(self):
        self.next_id = 100
        self.messages: dict[tuple[int, int], tuple[str, list]] = {}
        self.fail_for: set[int] = set()

    async def send(self, chat_id, text, rows):
        if chat_id in self.fail_for:
            raise RuntimeError("bot not started")
        self.next_id += 1
        self.messages[(chat_id, self.next_id)] = (text, rows)
        return self.next_id

    async def edit(self, chat_id, message_id, text, rows):
        self.messages[(chat_id, message_id)] = (text, rows)

    def card(self, chat_id, number):
        found = [v for (c, _m), v in self.messages.items() if c == chat_id and f"№{number}\n" in v[0]]
        assert len(found) == 1, (chat_id, number, found)
        return found[0]


class _Env:
    def __init__(self, tmp_path, qcfg):
        self.repo = ThreadsRepository(tmp_path / "threads.db")
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)
        self.cfg = qcfg
        self.tg = _Telegram()
        self.now = NOW
        self.dispatcher = oq.OperatorQueueDispatcher(
            self.store, qcfg, self.tg.send, self.tg.edit, clock=lambda: self.now,
        )

    def add(self, n: int, *, category="PURCHASE_REQUEST", minutes_ago=5) -> int:
        item_id = self.store.enqueue(
            direction="medicine_tbilisi", post_fp=f"{n:064x}", category=category, geo="TBILISI_CONFIRMED",
            posted_at=self.now - timedelta(minutes=minutes_ago), now=self.now, permalink=link(n),
        )
        assert item_id is not None
        return item_id

    async def press(self, action, item_id, user):
        return await self.dispatcher.handle_callback(oq.callback(action, item_id), user)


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

def test_queue_disabled_by_default(base_cfg):
    q = base_cfg.operator_queue
    assert q.enabled is False
    assert q.geo == ("TBILISI_CONFIRMED",)
    assert "SELLER_AD" not in q.categories


@pytest.mark.parametrize(("old", "new"), [
    ("  enabled: false\n  direction: medicine_tbilisi", "  enabled: true\n  direction: medicine_tbilisi"),  # без операторов
    ("  geo: [TBILISI_CONFIRMED]", "  geo: [TBILISI_CONFIRMED, TBILISI_POSSIBLE]"),
    ("  categories: [PURCHASE_REQUEST,", "  categories: [SELLER_AD, PURCHASE_REQUEST,"),
    ("  link_ttl_hours: 72", "  link_ttl_hours: 1000"),
    ('  reply_account: "@pharmmosttbilisi"', '  reply_account: "https://evil.example"'),
])
def test_queue_config_validation(tmp_path, old, new):
    raw = CONFIG.read_text(encoding="utf-8")
    assert old in raw
    bad = tmp_path / "threads.yaml"
    bad.write_text(raw.replace(old, new, 1), encoding="utf-8")
    with pytest.raises(ThreadsConfigError):
        load_threads_config(bad, root=PROJECT_ROOT)


def test_queue_config_enabled_with_operators(tmp_path):
    raw = CONFIG.read_text(encoding="utf-8")
    raw = raw.replace("  enabled: false\n  direction: medicine_tbilisi", "  enabled: true\n  direction: medicine_tbilisi", 1)
    raw = raw.replace("  operators: {}", "  operators: {1001: Оператор 1, 1002: Оператор 2}", 1)
    good = tmp_path / "threads.yaml"
    good.write_text(raw, encoding="utf-8")
    q = load_threads_config(good, root=PROJECT_ROOT).operator_queue
    assert q.enabled and q.operator_ids() == (OP1, OP2)
    assert q.operator_label(OP2) == "Оператор 2"


def test_permalink_validation():
    assert oq.valid_permalink("https://www.threads.com/@brand.page/post/DAbc12345") is not None
    assert oq.valid_permalink("https://www.threads.net/@brand_page/post/DAbc12345/") is not None
    for bad in ("http://www.threads.com/@a/post/DAbc12345", "https://evil.example/@a/post/DAbc12345",
                "https://www.threads.com/@a/post/DAbc12345?x=1", "javascript:alert(1)", None, 42,
                link(1)):
        assert oq.valid_permalink(bad) is None
    assert oq.valid_permalink(link(1), demo=True) == link(1)


def test_callback_data_short_and_strict():
    data = oq.callback(oq.ACTION_TAKE, 999_999_999_999)
    assert len(data) <= 64
    assert oq.parse_callback(data) == ("t", 999_999_999_999)
    for bad in (b"thq_z_1", b"thq_t_", b"thq_t_1;drop", b"thr_t_1", "thq_t_١".encode("utf-8"), None):
        assert oq.parse_callback(bad) is None


# ---------------- карточки, несколько операторов, защита от двойной обработки ----------------

async def test_card_delivered_to_every_operator_with_mockup_buttons(env):
    n = env.add(1)
    assert await env.dispatcher.check_once() == 2
    for op in (OP1, OP2):
        text, rows = env.tg.card(op, n)
        assert text.startswith(f"💊 Новое обсуждение №{n}\n📍 Тбилиси · 🌐 Threads · 🕐 5 минут назад")
        assert "🛒 Покупка" in text
        assert "только справка" in text and "@pharmmosttbilisi" in text
        assert _labels(rows) == ["🔗 Открыть публикацию", "🙋 Взять в работу", "⏭ Пропустить",
                                 "✅ Ответ предоставлен", "❌ Неактуально"]
        assert _urls(rows) == [link(1)]
    # повторная проверка не шлёт дубликаты
    assert await env.dispatcher.check_once() == 0


async def test_claim_is_exclusive_and_other_copies_lock(env):
    n = env.add(2)
    await env.dispatcher.check_once()
    first = await env.press(oq.ACTION_TAKE, n, OP1)
    second = await env.press(oq.ACTION_TAKE, n, OP2)
    assert first.ok and "в работе у вас" in first.toast
    assert not second.ok and "уже в работе: Оператор 1" in second.toast
    text1, rows1 = env.tg.card(OP1, n)
    text2, rows2 = env.tg.card(OP2, n)
    assert "🙋 В работе у вас" in text1
    assert _labels(rows1) == ["🔗 Открыть публикацию", "✅ Ответ предоставлен", "❌ Неактуально", "↩️ Вернуть в очередь"]
    assert "🔒 В работе: Оператор 1" in text2 and rows2 == []  # ни кнопок, ни ссылки у второго
    # второй не может закрыть чужую карточку ни одним способом
    assert not (await env.press(oq.ACTION_ANSWERED, n, OP2)).ok
    assert not (await env.press(oq.ACTION_IRRELEVANT, n, OP2)).ok
    assert not (await env.press(oq.ACTION_RETURN, n, OP2)).ok
    assert env.store.get(n).status == oq.TAKEN and env.store.get(n).operator_id == OP1


async def test_answer_closes_purges_link_and_updates_all_copies(env):
    n = env.add(3)
    await env.dispatcher.check_once()
    await env.press(oq.ACTION_TAKE, n, OP1)
    done = await env.press(oq.ACTION_ANSWERED, n, OP1)
    assert done.ok
    item = env.store.get(n)
    assert item.status == oq.ANSWERED and item.permalink is None and item.closed_at == NOW
    for op in (OP1, OP2):
        text, rows = env.tg.card(op, n)
        assert "✅ Ответ предоставлен — Оператор 1" in text and rows == []
    again = await env.press(oq.ACTION_ANSWERED, n, OP1)
    assert not again.ok and "уже закрыто" in again.toast


async def test_answer_on_free_card_is_take_and_close_in_one_step(env):
    n = env.add(4)
    await env.dispatcher.check_once()
    assert (await env.press(oq.ACTION_IRRELEVANT, n, OP2)).ok
    item = env.store.get(n)
    assert item.status == oq.IRRELEVANT and item.operator_id == OP2 and item.permalink is None
    assert not (await env.press(oq.ACTION_TAKE, n, OP1)).ok


async def test_double_take_by_same_operator_is_harmless(env):
    n = env.add(5)
    await env.press(oq.ACTION_TAKE, n, OP1)
    again = await env.press(oq.ACTION_TAKE, n, OP1)
    assert not again.ok and "уже в работе у вас" in again.toast


async def test_skip_is_personal_then_closed_when_everyone_skipped(env):
    n = env.add(6)
    await env.dispatcher.check_once()
    assert (await env.press(oq.ACTION_SKIP, n, OP1)).ok
    text1, rows1 = env.tg.card(OP1, n)
    assert "Вы пропустили" in text1 and rows1 == []
    _text2, rows2 = env.tg.card(OP2, n)
    assert "🙋 Взять в работу" in _labels(rows2)  # у второго карточка жива
    assert env.store.get(n).status == oq.NEW
    assert (await env.press(oq.ACTION_SKIP, n, OP2)).ok
    item = env.store.get(n)
    assert item.status == oq.SKIPPED and item.permalink is None
    assert "Пропущено всеми" in env.tg.card(OP2, n)[0]


async def test_return_to_queue_reopens_for_everyone(env):
    n = env.add(7)
    await env.dispatcher.check_once()
    await env.press(oq.ACTION_TAKE, n, OP1)
    assert (await env.press(oq.ACTION_RETURN, n, OP1)).ok
    _t, rows2 = env.tg.card(OP2, n)
    assert "🙋 Взять в работу" in _labels(rows2)
    assert (await env.press(oq.ACTION_TAKE, n, OP2)).ok


async def test_taken_too_long_returns_to_queue_automatically(env):
    n = env.add(8)
    await env.dispatcher.check_once()
    await env.press(oq.ACTION_TAKE, n, OP1)
    env.now = NOW + timedelta(minutes=env.cfg.take_timeout_minutes + 1)
    await env.dispatcher.check_once()
    assert env.store.get(n).status == oq.NEW
    assert "🙋 Взять в работу" in _labels(env.tg.card(OP1, n)[1])


async def test_unclosed_card_expires_and_link_is_erased(env):
    n = env.add(9)
    await env.dispatcher.check_once()
    env.now = NOW + timedelta(hours=env.cfg.link_ttl_hours, minutes=1)
    await env.dispatcher.check_once()
    item = env.store.get(n)
    assert item.status == oq.EXPIRED and item.permalink is None
    for op in (OP1, OP2):
        text, rows = env.tg.card(op, n)
        assert "Истёк срок" in text and rows == []


async def test_stranger_and_stale_buttons_change_nothing(env):
    n = env.add(10)
    denied = await env.press(oq.ACTION_TAKE, n, STRANGER)
    assert not denied.ok and denied.toast == oq.DENIED
    assert env.store.get(n).status == oq.NEW
    stale = await env.dispatcher.handle_callback(b"thq_t_99999", OP1)
    assert not stale.ok and stale.toast == oq.STALE
    assert not (await env.dispatcher.handle_callback(b"thq_garbage", OP1)).ok


async def test_undeliverable_operator_does_not_block_others(env):
    env.tg.fail_for.add(OP1)
    n = env.add(11)
    assert await env.dispatcher.check_once() == 1
    assert env.tg.card(OP2, n)
    env.tg.fail_for.clear()  # оператор открыл бота — карточка придёт в следующий раз
    assert await env.dispatcher.check_once() == 1


def test_same_post_queued_once(env):
    env.add(12)
    again = env.store.enqueue(
        direction="medicine_tbilisi", post_fp=f"{12:064x}", category="PURCHASE_REQUEST", geo="TBILISI_CONFIRMED",
        posted_at=NOW, now=NOW, permalink=link(12),
    )
    assert again is None


# ---------------- статистика сотрудников ----------------

async def test_staff_stats(env):
    a, b, c = env.add(21), env.add(22), env.add(23)
    await env.dispatcher.check_once()
    env.now = NOW + timedelta(minutes=4)
    await env.press(oq.ACTION_TAKE, a, OP1)
    env.now = NOW + timedelta(minutes=10)
    await env.press(oq.ACTION_ANSWERED, a, OP1)
    await env.press(oq.ACTION_IRRELEVANT, b, OP2)
    await env.press(oq.ACTION_SKIP, c, OP1)
    stats = env.store.stats(NOW - timedelta(days=1), NOW + timedelta(days=1), env.cfg.operators)
    assert (stats.created, stats.answered, stats.irrelevant, stats.open_now) == (3, 1, 1, 1)
    op1 = next(s for s in stats.operators if s.operator_id == OP1)
    op2 = next(s for s in stats.operators if s.operator_id == OP2)
    assert (op1.taken, op1.answered, op1.skipped, op1.minutes_to_take, op1.minutes_to_close) == (1, 1, 1, 4.0, 6.0)
    assert (op2.irrelevant, op2.minutes_to_close) == (1, 0.0)
    text = oq.format_staff_stats(stats, "сегодня")
    assert "Оператор 1: взято 1, ответов 1" in text and "Медиана до взятия" in text


def test_old_closed_rows_purged_after_retention(env):
    n = env.add(30)
    env.store.close(n, OP1, oq.ANSWERED, NOW)
    assert env.store.purge_old(NOW + timedelta(days=env.cfg.stats_retention_days + 1),
                               timedelta(days=env.cfg.stats_retention_days)) == 1
    assert env.store.get(n) is None


# ---------------- приватность ----------------

async def test_no_links_left_after_close_and_nothing_personal_stored(env):
    ids = [env.add(40 + i) for i in range(3)]
    await env.dispatcher.check_once()
    await env.press(oq.ACTION_ANSWERED, ids[0], OP1)
    await env.press(oq.ACTION_IRRELEVANT, ids[1], OP2)
    env.now = NOW + timedelta(hours=env.cfg.link_ttl_hours + 1)
    await env.dispatcher.check_once()
    dump = env.repo.dump_all_text()
    assert "https://" not in dump and "invalid" not in dump
    columns = env.repo.table_columns()["thr_opq_items"]
    for forbidden in ("text", "username", "author", "products", "contact"):
        assert not any(forbidden in c for c in columns)


# ---------------- монитор: что попадает в очередь ----------------

async def test_processor_queues_only_fresh_tbilisi_demand_with_link(tmp_path, base_cfg, qcfg):
    repo = ThreadsRepository(tmp_path / "threads.db")
    store = oq.OperatorQueueStore(repo.conn, demo=True)
    d = base_cfg.direction("medicine_tbilisi")
    processor = DirectionProcessor(
        d.id, build_classifier(base_cfg, d), repo, b"salt", queue_intake=oq.QueueIntake(store, qcfg),
    )
    fresh = NOW - timedelta(minutes=10)
    posts = [
        ThreadsPost(id="p1", text="Где купить Седжаро в Тбилиси?", timestamp=fresh, permalink=link(1)),
        ThreadsPost(id="p2", text="Ищу Мунджаро в Тбилиси.", timestamp=fresh, permalink=link(2)),
        ThreadsPost(id="p3", text="Где купить Седжаро?", timestamp=fresh, permalink=link(3)),           # город не указан
        ThreadsPost(id="p4", text="Продаю Мунджаро, Тбилиси, пишите в лс", timestamp=fresh, permalink=link(4)),
        ThreadsPost(id="p5", text="Ищу оземпик в Батуми", timestamp=fresh, permalink=link(5)),
        ThreadsPost(id="p6", text="Колю Семавик месяц, минус 4 кг", timestamp=fresh, permalink=link(6)),
        ThreadsPost(id="p7", text="Сколько стоит Тирзетта в Тбилиси?", timestamp=NOW - timedelta(days=3),
                    permalink=link(7)),                                                                # старое
        ThreadsPost(id="p8", text="Нужна доставка лекарств из России в Тбилиси", timestamp=fresh, permalink=None),
        ThreadsPost(id="p9", text="Где найти Тирзетту в Тбилиси?", timestamp=fresh,
                    permalink="https://evil.example/x"),                                               # чужой домен
    ]
    stats = await processor.process(posts, query_key="q", now=NOW)
    assert stats.queued == 2
    queued = [store.get(i) for i in (1, 2)]
    assert [q.category for q in queued] == ["PURCHASE_REQUEST", "AVAILABILITY_REQUEST"]
    assert store.get(3) is None
    # повторная выдача тех же публикаций не создаёт новых карточек
    assert (await processor.process(posts, query_key="q", now=NOW)).queued == 0
    repo.close()


def test_processor_without_queue_never_needs_links(tmp_path, base_cfg):
    repo = ThreadsRepository(tmp_path / "threads.db")
    d = base_cfg.direction("medicine_tbilisi")
    processor = DirectionProcessor(d.id, build_classifier(base_cfg, d), repo, b"salt")
    assert processor._queue is None
    repo.close()


async def test_permalink_requested_only_in_queue_mode(base_cfg):
    seen = []

    def handler(request):
        seen.append(request.url.params["fields"])
        return httpx.Response(200, json={"data": [{
            "id": "1", "text": "t", "timestamp": "2026-12-28T11:00:00+0000",
            "permalink": "https://www.threads.com/@x/post/DAbc12345",
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        plain = ThreadsApiClient(http, base_cfg.api, lambda: "tok")
        queue = ThreadsApiClient(http, base_cfg.api, lambda: "tok", with_permalink=True)
        r1 = await plain.keyword_search("q")
        r2 = await queue.keyword_search("q")
    assert "permalink" not in seen[0] and seen[1].endswith(",permalink")
    assert r1.posts[0].permalink is None
    assert r2.posts[0].permalink == "https://www.threads.com/@x/post/DAbc12345"
    assert "permalink" not in repr(r2.posts[0])


# ---------------- админ-бот: маршрутизация кнопок и экран «🙋 Операторы» ----------------

class _FakeClient:
    def __init__(self):
        self.handlers = []

    def on(self, _event):
        def deco(fn):
            self.handlers.append(fn)
            return fn
        return deco


class _FakeController:
    def main_menu_extra_labels(self):
        return []


class _CallbackEvent:
    def __init__(self, data, sender_id):
        self.data = data
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.answers = []

    async def answer(self, text=None, alert=False):
        self.answers.append((text, alert))


async def test_admin_bot_routes_queue_buttons_to_dispatcher(env):
    from reader.inviter_admin_bot import handlers
    client = _FakeClient()
    handlers.register(client, _FakeController(), operator_queue=env.dispatcher)
    on_callback = client.handlers[1]
    n = env.add(50)
    ok = _CallbackEvent(oq.callback(oq.ACTION_TAKE, n), OP1)
    await on_callback(ok)
    busy = _CallbackEvent(oq.callback(oq.ACTION_TAKE, n), OP2)
    await on_callback(busy)
    assert ok.answers[0][1] is False and "в работе у вас" in ok.answers[0][0]
    assert busy.answers[0][1] is True and "Оператор 1" in busy.answers[0][0]
    # режим выключен — устаревшая кнопка получает понятный ответ, а не молчание
    client_off = _FakeClient()
    handlers.register(client_off, _FakeController(), operator_queue=None)
    stale = _CallbackEvent(oq.callback(oq.ACTION_TAKE, n), OP1)
    await client_off.handlers[1](stale)
    assert stale.answers == [(handlers.QUEUE_DISABLED_TEXT, False)]


def test_admin_bot_builds_url_button_only_for_links():
    from reader.inviter_admin_bot import main as bot_main
    rows = bot_main._inline_buttons([[("🔗 Открыть публикацию", link(1))], [("🙋 Взять в работу", b"thq_t_1")]])
    url_button, inline_button = rows[0][0], rows[1][0]
    assert getattr(url_button, "url", None) == link(1)
    assert getattr(inline_button, "data", None) == b"thq_t_1"
    assert bot_main._inline_buttons([]) is None  # закрытая карточка — без кнопок


def test_operator_queue_store_not_built_when_disabled():
    from reader.inviter_admin_bot import main as bot_main
    assert bot_main._build_operator_queue_store() == (None, None, None)


async def test_panel_operators_screen(tmp_path, base_cfg, qcfg):
    from reader.inviter_admin_bot import threads_callbacks as cb
    from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
    from reader.inviter_admin_bot.threads_controller import ThreadsController
    from reader.threads_monitor.panel import ThreadsPanelService

    token_cfg = replace(base_cfg.api.token, file=tmp_path / "token.json", env_var="THREADS_TEST_UNSET")
    on_cfg = replace(base_cfg, api=replace(base_cfg.api, token=token_cfg), admin_panel_enabled=True,
                     operator_queue=qcfg)
    off_cfg = replace(on_cfg, operator_queue=base_cfg.operator_queue)
    repo = ThreadsRepository(tmp_path / "threads.db")
    store = oq.OperatorQueueStore(repo.conn, demo=True)
    item = store.enqueue(direction="medicine_tbilisi", post_fp="f" * 64, category="DELIVERY_REQUEST",
                         geo="TBILISI_CONFIRMED", posted_at=NOW, now=NOW, permalink=link(60))
    store.close(item, OP2, oq.ANSWERED, NOW + timedelta(minutes=3))
    states = AdminBotConversationStateRepository(":memory:")
    d = on_cfg.direction("medicine_tbilisi")

    def home_labels(cfg):
        panel = ThreadsPanelService(cfg, repo, clock=lambda: NOW)
        reply = ThreadsController(panel, states, is_trusted=lambda uid: True).handle_callback(
            cb.home(d.id), chat_id=1, telegram_user_id=1,
        )
        return [label for row in reply.inline_rows for label, _ in row], panel

    labels_off, _ = home_labels(off_cfg)
    labels_on, panel = home_labels(on_cfg)
    assert "🙋 Операторы" not in labels_off and "🙋 Операторы" in labels_on
    text = panel.operators_text(d, panel.period("7d"))
    assert "Ответ предоставлен: 1" in text and "Оператор 2: взято 0, ответов 1" in text
    assert "https://" not in text
    reply = ThreadsController(panel, states, is_trusted=lambda uid: True).handle_callback(
        cb.view(d.id, cb.VIEW_OPERATORS), chat_id=1, telegram_user_id=1,
    )
    assert "Обсуждения для операторов" in reply.text
    repo.close()
    states.close()


async def test_queue_failure_does_not_break_analytics(tmp_path, base_cfg):
    class _Broken:
        def offer(self, *args):
            raise RuntimeError("database is locked")

    repo = ThreadsRepository(tmp_path / "threads.db")
    d = base_cfg.direction("medicine_tbilisi")
    processor = DirectionProcessor(d.id, build_classifier(base_cfg, d), repo, b"salt", queue_intake=_Broken())
    post = ThreadsPost(id="b1", text="Где купить Седжаро в Тбилиси?", timestamp=NOW, permalink=link(1))
    stats = await processor.process([post], query_key="q", now=NOW)
    assert stats.counted == 1 and stats.queued == 0
    repo.close()
