"""Очередь обсуждений для операторов: допуск в очередь (только спрос в
Тбилиси), атомарное взятие, несколько операторов, личный пропуск, возврат
(в т. ч. автоматический с предупреждением и продлением), истечение,
уведомления по сотрудникам, история, статистика, стирание ссылок, доступ,
восстановление после перезапуска. Только синтетика: ссылки — домен
.invalid, Telegram не используется."""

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
    # Режим bot: карточки присылает сам админ-бот (режим user_account —
    # tests/test_threads_lead_feed.py).
    return replace(base_cfg.operator_queue, enabled=True, operators=((OP1, "Оператор 1"), (OP2, "Оператор 2")),
                   delivery="bot")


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
        mark = oq.card_number(number) + "\n"
        found = [v for (c, _m), v in self.messages.items() if c == chat_id and mark in v[0]]
        assert len(found) == 1, (chat_id, number, found)
        return found[0]

    def card_id(self, chat_id, number):
        mark = oq.card_number(number) + "\n"
        found = [m for (c, m), v in self.messages.items() if c == chat_id and mark in v[0]]
        assert len(found) == 1, (chat_id, number, found)
        return found[0]

    def plain(self, chat_id):
        """Сообщения сотруднику, не являющиеся карточками (предупреждения, уведомления)."""
        return [v for (c, _m), v in sorted(self.messages.items()) if c == chat_id and "\n📍 " not in v[0]]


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

    async def press(self, action, item_id, user, message_id=None):
        return await self.dispatcher.handle_callback(oq.callback(action, item_id), user, message_id=message_id)

    async def take(self, item_id, user):
        result = await self.press(oq.ACTION_TAKE, item_id, user)
        assert result.ok, result
        return result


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
    ("    410811386: {name: Алёна, role: operator}", "    410811386: {name: Алёна, role: root}"),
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


def _with_operators(tmp_path, operators_yaml: str, *, enable=True):
    raw = CONFIG.read_text(encoding="utf-8")
    if enable:
        raw = raw.replace("  enabled: false\n  direction: medicine_tbilisi",
                          "  enabled: true\n  direction: medicine_tbilisi", 1)
    start = raw.index("  operators:")
    end = raw.index("  categories:", start)
    raw = raw[:start] + operators_yaml + raw[end:]
    path = tmp_path / "threads.yaml"
    path.write_text(raw, encoding="utf-8")
    return path


def test_queue_config_enabled_with_operators(tmp_path):
    good = _with_operators(tmp_path, "  operators: {1001: Оператор 1, 1002: Оператор 2}\n")
    q = load_threads_config(good, root=PROJECT_ROOT).operator_queue
    assert q.enabled and q.operator_ids() == (OP1, OP2)
    assert q.operator_label(OP2) == "Оператор 2"
    assert q.role(OP1) == "operator" and q.role(STRANGER) is None


def test_queue_enabled_needs_operators(tmp_path):
    with pytest.raises(ThreadsConfigError):
        load_threads_config(_with_operators(tmp_path, "  operators: {}\n"), root=PROJECT_ROOT)


def test_committed_config_has_owner_roles(base_cfg):
    """Роли из решений владельца 28.12 и 29.12: Владимир и Автострахование —
    ADMIN, подтверждённые получатели Telegram-лидов (LEAD_FORWARD_TO) — OPERATOR
    только в направлении; первичные уведомления — от аккаунта ai-lead-radar.
    @ao777oa777 (6557324579) — только после подтверждения личности."""
    q = base_cfg.operator_queue
    assert q.operator_ids() == (685137235, 7603387662, 8779341985, 410811386, 8847286898)
    assert 6557324579 not in q.operator_ids()
    assert [q.role(uid) for uid in q.operator_ids()] == ["admin", "admin"] + ["operator"] * 3
    assert q.admins == (685137235, 7603387662)
    assert q.operator_label(410811386) == "Алёна"
    assert q.delivery == "user_account" and q.notify_on_return is True and q.deep_link_bot == ""
    assert q.enabled is False and base_cfg.admin_panel_enabled is True and base_cfg.admin_panel_demo is True
    assert 0 < q.warn_before_minutes < q.take_timeout_minutes


def test_queue_config_roles(tmp_path):
    good = _with_operators(tmp_path, (
        "  operators:\n"
        "    1001: {name: Владимир, role: admin}\n"
        "    1002: {name: Алёна, role: operator}\n"
        "    1003: Без роли\n"
    ))
    q = load_threads_config(good, root=PROJECT_ROOT).operator_queue
    assert q.admins == (1001,)
    assert [q.role(u) for u in (1001, 1002, 1003, 9)] == ["admin", "operator", "operator", None]
    for bad in ("    1001: {name: X, role: owner}\n", "    -5: {name: X}\n", "    abc: X\n",
                "    1001: {name: \"<b>x</b>\"}\n"):
        path = _with_operators(tmp_path, "  operators:\n" + bad)
        with pytest.raises(ThreadsConfigError):
            load_threads_config(path, root=PROJECT_ROOT)


def test_queue_config_warning_shorter_than_timeout(tmp_path):
    raw = CONFIG.read_text(encoding="utf-8")
    bad = tmp_path / "threads.yaml"
    bad.write_text(raw.replace("  warn_before_minutes: 15", "  warn_before_minutes: 120", 1), encoding="utf-8")
    assert "  warn_before_minutes: 15" in raw
    with pytest.raises(ThreadsConfigError):
        load_threads_config(bad, root=PROJECT_ROOT)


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
    for action in (oq.ACTION_EXTEND, oq.ACTION_VIEW):
        assert oq.parse_callback(oq.callback(action, 7)) == (action, 7)


# ---------------- карточки, несколько операторов, защита от двойной обработки ----------------

async def test_card_delivered_to_every_operator_in_owner_format(env):
    n = env.add(1)
    assert await env.dispatcher.check_once() == 2
    for op in (OP1, OP2):
        text, rows = env.tg.card(op, n)
        assert text == (
            f"💊 Медицина | Новое обсуждение №{n}\n\n⚫ Источник — Threads\n📍 Тбилиси\n🕐 5 минут назад"
        )
        assert rows == [[("🙋 Взять в работу", oq.callback(oq.ACTION_TAKE, n))],
                        [("⏭ Пропустить", oq.callback(oq.ACTION_SKIP, n))]]
        assert _labels(rows) == ["🙋 Взять в работу", "⏭ Пропустить"]
        assert _urls(rows) == []  # ссылка — только после взятия в работу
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
    assert "📋 Статус — 🙋 В работе у вас" in text1
    assert "только справка" in text1.lower() or "Только справка" in text1
    assert "@pharmmosttbilisi" in text1 and "вернётся в очередь через 2 ч" in text1
    assert _labels(rows1) == ["🔗 Открыть публикацию", "✅ Обработано", "↩️ Вернуть в очередь", "❌ Неактуально"]
    assert _urls(rows1) == [link(2)]
    assert "📋 Статус — 🔒 В работе: Оператор 1" in text2 and rows2 == []  # ни кнопок, ни ссылки у второго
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
        assert "📋 Статус — ✅ Обработано (Оператор 1)" in text and rows == []
    again = await env.press(oq.ACTION_ANSWERED, n, OP1)
    assert not again.ok and "уже закрыто" in again.toast


async def test_free_card_must_be_taken_before_result(env):
    n = env.add(4)
    await env.dispatcher.check_once()
    for action in (oq.ACTION_ANSWERED, oq.ACTION_IRRELEVANT, oq.ACTION_RETURN, oq.ACTION_EXTEND):
        result = await env.press(action, n, OP2)
        assert not result.ok and "сначала «🙋 Взять в работу»" in result.toast
    assert env.store.get(n).status == oq.NEW
    await env.take(n, OP2)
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
    assert "⏭ вы пропустили" in text1 and _labels(rows1) == ["🙋 Взять в работу"]
    _text2, rows2 = env.tg.card(OP2, n)
    assert "🙋 Взять в работу" in _labels(rows2)  # у второго карточка жива
    assert env.store.get(n).status == oq.NEW
    assert (await env.press(oq.ACTION_SKIP, n, OP2)).ok
    item = env.store.get(n)
    assert item.status == oq.SKIPPED and item.permalink is None
    assert "Пропущено всеми" in env.tg.card(OP2, n)[0]


async def test_return_to_queue_reposts_card_for_others(env):
    n = env.add(7)
    await env.dispatcher.check_once()
    old_op2 = env.tg.card_id(OP2, n)
    await env.take(n, OP1)
    assert (await env.press(oq.ACTION_RETURN, n, OP1)).ok
    # у второго — свежая карточка внизу чата, старая копия стала пометкой
    assert env.tg.card_id(OP2, n) != old_op2
    assert env.tg.messages[(OP2, old_op2)][0].startswith(f"↩️ №{n} вернулось в очередь")
    assert env.tg.messages[(OP2, old_op2)][1] == []
    assert _labels(env.tg.card(OP2, n)[1]) == ["🙋 Взять в работу", "⏭ Пропустить"]
    # у вернувшего — та же копия в состоянии «Новое», без ссылки
    text1, rows1 = env.tg.card(OP1, n)
    assert text1.startswith(f"💊 Медицина | Новое обсуждение №{n}") and _urls(rows1) == []
    assert env.store.cards(n) == [(OP1, env.tg.card_id(OP1, n)), (OP2, env.tg.card_id(OP2, n))]
    await env.take(n, OP2)


async def test_warning_then_automatic_return(env):
    n = env.add(8)
    await env.dispatcher.check_once()
    await env.take(n, OP1)
    timeout, warn = env.cfg.take_timeout_minutes, env.cfg.warn_before_minutes
    env.now = NOW + timedelta(minutes=timeout - warn - 1)
    await env.dispatcher.check_once()
    assert env.tg.plain(OP1) == []  # рано
    env.now = NOW + timedelta(minutes=timeout - warn + 1)
    await env.dispatcher.check_once()
    warnings = env.tg.plain(OP1)
    assert len(warnings) == 1 and f"⏳ №{n}: через 14 мин обсуждение вернётся в очередь" in warnings[0][0]
    assert _labels(warnings[0][1]) == ["⏳ Продлить на 2 ч", "✅ Обработано", "↩️ Вернуть в очередь",
                                       "❌ Неактуально"]
    assert "⏳ Продлить на 2 ч" in _labels(env.tg.card(OP1, n)[1])
    await env.dispatcher.check_once()
    assert len(env.tg.plain(OP1)) == 1  # предупреждение — один раз
    env.now = NOW + timedelta(minutes=timeout + 1)
    await env.dispatcher.check_once()
    assert env.store.get(n).status == oq.NEW
    notices = [v for v in env.tg.plain(OP1) if not v[0].startswith("⚠️")]
    assert len(notices) == 2 and notices[1][0].startswith(f"⌛ №{n} возвращено в очередь")
    assert "🙋 Взять в работу" in _labels(env.tg.card(OP1, n)[1])
    assert "🙋 Взять в работу" in _labels(env.tg.card(OP2, n)[1])  # второму — свежая карточка
    actions = [e.action for e in env.store.history(limit=10)]
    assert actions[:3] == ["auto_return", "warn", "take"]


async def test_extend_from_warning_postpones_return(env):
    n = env.add(81)
    await env.dispatcher.check_once()
    await env.take(n, OP1)
    timeout, warn = env.cfg.take_timeout_minutes, env.cfg.warn_before_minutes
    env.now = NOW + timedelta(minutes=timeout - warn + 1)
    await env.dispatcher.check_once()
    warning_id = max(m for (c, m), v in env.tg.messages.items() if c == OP1 and v[0].startswith("⏳"))
    assert not (await env.press(oq.ACTION_EXTEND, n, OP2)).ok  # чужое не продлить
    extended = await env.press(oq.ACTION_EXTEND, n, OP1, message_id=warning_id)
    assert extended.ok and "продлено на 2 ч" in extended.toast
    # нажатое предупреждение превращается в карточку
    assert extended.text.startswith(f"💊 Медицина | Обсуждение №{n}") and "🔗 Открыть публикацию" in _labels(extended.rows)
    env.now = NOW + timedelta(minutes=timeout + 5)
    await env.dispatcher.check_once()
    item = env.store.get(n)
    assert item.status == oq.TAKEN and item.operator_id == OP1 and item.taken_at == NOW  # статистика не сдвигается
    assert not (await env.press(oq.ACTION_EXTEND, n, OP1)).ok  # без нового предупреждения не продлить
    env.now = NOW + timedelta(minutes=2 * (timeout - warn + 1) + 1)   # до нового автовозврата
    await env.dispatcher.check_once()
    fresh = [m for (c, m), v in env.tg.messages.items() if c == OP1 and v[0].startswith("⏳") and m > warning_id]
    assert len(fresh) == 1 and env.store.get(n).warned_at is not None  # новое предупреждение после продления
    # старое предупреждение стало карточкой и обновляется вместе с ней
    assert env.tg.messages[(OP1, warning_id)][0].startswith(f"💊 Медицина | Обсуждение №{n}")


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
    first = [env.add(100 + i) for i in range(25)]   # больше, чем карточек за одну проверку
    # первая неудача — остальные карточки этому сотруднику в этой проверке не отправляются
    assert await env.dispatcher.check_once() == 10
    assert await env.dispatcher.check_once() == 15   # пауза: недоступный не занимает места в доставке
    late = env.add(11)
    assert await env.dispatcher.check_once() == 1
    assert env.tg.card(OP2, late) and env.tg.card(OP2, first[-1])
    # администраторам (здесь — второй оператор) — одно предупреждение
    notices = [v[0] for v in env.tg.plain(OP2) if "не доставляются" in v[0]]
    assert len(notices) == 1 and notices[0].startswith("⚠️ Оператор 1")
    env.tg.fail_for.clear()  # оператор открыл бота — карточки придут после паузы
    assert await env.dispatcher.check_once() == 0
    env.now = NOW + timedelta(minutes=6)
    assert await env.dispatcher.check_once() == 20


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
    await env.press(oq.ACTION_TAKE, b, OP2)
    await env.press(oq.ACTION_IRRELEVANT, b, OP2)
    await env.press(oq.ACTION_SKIP, c, OP1)
    stats = env.store.stats(NOW - timedelta(days=1), NOW + timedelta(days=1), env.cfg.operators)
    assert (stats.created, stats.answered, stats.irrelevant, stats.open_now) == (3, 1, 1, 1)
    op1 = next(s for s in stats.operators if s.operator_id == OP1)
    op2 = next(s for s in stats.operators if s.operator_id == OP2)
    assert (op1.taken, op1.answered, op1.skipped, op1.minutes_to_take, op1.minutes_to_close) == (1, 1, 1, 4.0, 6.0)
    assert (op2.irrelevant, op2.minutes_to_close) == (1, 0.0)
    assert (stats.taken, stats.processed, stats.skips, stats.minutes_to_take_mean) == (2, 2, 1, 7.0)
    assert stats.detect_minutes_median == 5.0
    assert op1.efficiency == 1.0
    text = oq.format_staff_stats(stats, "сегодня")
    assert "Оператор 1: взято 1, ответов 1" in text and "Время реакции" in text
    assert "результат по 100% взятых" in text and "Задержка обнаружения" in text


def test_old_closed_rows_purged_after_retention(env):
    n = env.add(30)
    env.store.claim(n, OP1, NOW)
    env.store.close(n, OP1, oq.ANSWERED, NOW)
    assert env.store.purge_old(NOW + timedelta(days=env.cfg.stats_retention_days + 1),
                               timedelta(days=env.cfg.stats_retention_days)) == 1
    assert env.store.get(n) is None


# ---------------- приватность ----------------

async def test_no_links_left_after_close_and_nothing_personal_stored(env):
    ids = [env.add(40 + i) for i in range(3)]
    await env.dispatcher.check_once()
    await env.take(ids[0], OP1)
    await env.press(oq.ACTION_ANSWERED, ids[0], OP1)
    await env.take(ids[1], OP2)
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
    assert "permalink" not in seen[0].split(",") and "permalink" in seen[1].split(",")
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
    repo = ThreadsRepository(tmp_path / "threads.db")
    store = oq.OperatorQueueStore(repo.conn, demo=True)
    item = store.enqueue(direction="medicine_tbilisi", post_fp="f" * 64, category="DELIVERY_REQUEST",
                         geo="TBILISI_CONFIRMED", posted_at=NOW, now=NOW, permalink=link(60))
    store.claim(item, OP2, NOW + timedelta(minutes=1))
    store.close(item, OP2, oq.ANSWERED, NOW + timedelta(minutes=3))
    states = AdminBotConversationStateRepository(":memory:")
    d = on_cfg.direction("medicine_tbilisi")
    panel = ThreadsPanelService(on_cfg, repo, clock=lambda: NOW)
    text = panel.operators_text(d, panel.period("7d"))
    assert "✅ ответ 1" in text and "Оператор 2: взято 1, ответов 1" in text
    assert "https://" not in text
    reply = ThreadsController(panel, states, is_trusted=lambda uid: True).handle_callback(
        cb.view(d.id, cb.VIEW_OPERATORS), chat_id=1, telegram_user_id=1,
    )
    assert "Работа операторов" in reply.text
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


# ---------------- v2: уведомления, списки, история, карточка из списка, перезапуск ----------------

async def test_operator_can_turn_notifications_off_and_on(env):
    env.store.set_notify(OP2, False, NOW)
    n = env.add(70)
    assert await env.dispatcher.check_once() == 1  # только OP1
    assert not any(c == OP2 for c, _m in env.tg.messages)
    # пропуск единственным активным оператором закрывает карточку
    assert (await env.press(oq.ACTION_SKIP, n, OP1)).ok
    assert env.store.get(n).status == oq.SKIPPED
    m = env.add(71)
    await env.dispatcher.check_once()
    env.store.set_notify(OP2, True, NOW)
    assert await env.dispatcher.check_once() == 1  # включил — получил открытую карточку
    assert env.tg.card(OP2, m)
    assert [e.action for e in env.store.history(limit=20)].count("notify_off") == 1


async def test_lists_and_history(env):
    ids = [env.add(90 + i) for i in range(4)]
    await env.take(ids[0], OP1)
    await env.take(ids[1], OP2)
    await env.press(oq.ACTION_ANSWERED, ids[1], OP2)
    assert [i.id for i in env.store.list_items((oq.NEW,))] == ids[2:]
    assert [i.id for i in env.store.list_items((oq.TAKEN,), operator_id=OP1)] == [ids[0]]
    assert env.store.count_items(oq.CLOSED_STATUSES) == 1
    assert [i.id for i in env.store.list_items(oq.CLOSED_STATUSES, newest_closed=True)] == [ids[1]]
    assert len(env.store.list_items((oq.NEW,), limit=1, offset=1)) == 1
    hist = env.store.history(limit=3)
    assert [(e.item_id, e.operator_id, e.action) for e in hist] == [
        (ids[1], OP2, oq.ANSWERED), (ids[1], OP2, "take"), (ids[0], OP1, "take"),
    ]
    assert env.store.count_history() == 4 + 3


async def test_card_opened_from_list_is_rendered_in_pressed_message(tmp_path, qcfg):
    e = _Env(tmp_path, qcfg)
    back = [("⬅️ К разделу", b"thr_h:medicine_tbilisi")]
    e.dispatcher = oq.OperatorQueueDispatcher(e.store, qcfg, e.tg.send, e.tg.edit, clock=lambda: e.now,
                                              back_row=back)
    n = e.add(95)
    viewed = await e.press(oq.ACTION_VIEW, n, OP1, message_id=555)
    assert viewed.ok and viewed.text.startswith(f"💊 Медицина | Новое обсуждение №{n}")
    assert _labels(viewed.rows) == ["🙋 Взять в работу", "⏭ Пропустить", "⬅️ К разделу"]
    taken = await e.press(oq.ACTION_TAKE, n, OP1, message_id=555)
    assert taken.ok and _urls(taken.rows) == [link(95)] and _labels(taken.rows)[-1] == "⬅️ К разделу"
    # нажатие на отслеживаемой копии — без нового вида (её правит refresh)
    await e.dispatcher.check_once()
    tracked = e.store.card_message(n, OP1)
    assert (await e.press(oq.ACTION_VIEW, n, OP1, message_id=tracked)).text is None
    # чужой не может даже открыть карточку
    assert (await e.press(oq.ACTION_VIEW, n, STRANGER, message_id=1)).toast == oq.DENIED
    e.repo.close()


async def test_backlog_alert_to_admins_once(env):
    cfg = replace(env.cfg, admins=(OP1,), backlog_alert_minutes=30)
    env.dispatcher = oq.OperatorQueueDispatcher(env.store, cfg, env.tg.send, env.tg.edit, clock=lambda: env.now)
    n = env.add(96)
    await env.dispatcher.check_once()
    env.now = NOW + timedelta(minutes=31)
    await env.dispatcher.check_once()
    alerts = [v for v in env.tg.plain(OP1) if v[0].startswith("⚠️")]
    assert len(alerts) == 1 and f"№{n}" in alerts[0][0]
    assert not [v for v in env.tg.plain(OP2) if v[0].startswith("⚠️")]  # только администраторам
    env.now = NOW + timedelta(minutes=45)
    await env.dispatcher.check_once()
    assert len([v for v in env.tg.plain(OP1) if v[0].startswith("⚠️")]) == 1


async def test_state_survives_restart_without_duplicates(tmp_path, qcfg):
    db = tmp_path / "threads.db"
    e = _Env(tmp_path, qcfg)
    a, b = e.add(97), e.add(98)
    await e.dispatcher.check_once()
    await e.take(a, OP1)
    sent_before = len(e.tg.messages)
    e.repo.close()
    # «перезапуск» админ-бота: новое соединение, новый диспетчер, та же БД
    repo = ThreadsRepository(db)
    store = oq.OperatorQueueStore(repo.conn, demo=True)
    dispatcher = oq.OperatorQueueDispatcher(store, qcfg, e.tg.send, e.tg.edit, clock=lambda: NOW)
    assert await dispatcher.check_once() == 0
    assert len(e.tg.messages) == sent_before
    assert store.get(a).status == oq.TAKEN and store.get(a).operator_id == OP1
    busy = await dispatcher.handle_callback(oq.callback(oq.ACTION_TAKE, a), OP2)
    assert not busy.ok and "Оператор 1" in busy.toast
    assert (await dispatcher.handle_callback(oq.callback(oq.ACTION_TAKE, b), OP2)).ok
    repo.close()


def test_v2_columns_added_to_existing_table(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute(oq._SCHEMA[0])
    conn.execute(
        "INSERT INTO thr_opq_items (direction, post_fp, category, geo, posted_at, created_at, status, operator_id, "
        "taken_at) VALUES ('medicine_tbilisi', 'f', 'PURCHASE_REQUEST', 'TBILISI_CONFIRMED', "
        "'2026-12-28T11:00:00', '2026-12-28T11:01:00', 'taken', 1001, '2026-12-28T11:02:00')"
    )
    conn.commit()
    store = oq.OperatorQueueStore(conn)
    item = store.get(1)
    assert item.status == oq.TAKEN and item.touched_at is None
    assert store.auto_return(datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc), timedelta(minutes=120)) == [(1, 1001)]
    conn.close()


# ---------------- исправления по независимому ревью ----------------

async def test_extend_needs_a_pending_warning(env):
    """«Продлить» — только после предупреждения: подделанная кнопка сразу
    после взятия и повторное нажатие старого предупреждения не работают."""
    n = env.add(120)
    await env.dispatcher.check_once()
    await env.take(n, OP1)
    assert not (await env.press(oq.ACTION_EXTEND, n, OP1)).ok
    assert env.store.get(n).touched_at == NOW


async def test_link_disappears_from_card_opened_from_list(tmp_path, qcfg):
    """Карточка, взятая из списка (не основная копия), после автовозврата и
    после закрытия больше не показывает ссылку."""
    e = _Env(tmp_path, qcfg)
    n = e.add(121)
    viewed = await e.press(oq.ACTION_VIEW, n, OP1, message_id=555)
    e.tg.messages[(OP1, 555)] = (viewed.text, viewed.rows)
    taken = await e.press(oq.ACTION_TAKE, n, OP1, message_id=555)
    e.tg.messages[(OP1, 555)] = (taken.text, taken.rows)
    assert _urls(taken.rows) == [link(121)]
    e.now = NOW + timedelta(minutes=qcfg.take_timeout_minutes + 1)
    await e.dispatcher.check_once()       # автовозврат
    text, rows = e.tg.messages[(OP1, 555)]
    assert _urls(rows) == [] and text.startswith(f"💊 Медицина | Новое обсуждение №{n}")
    await e.take(n, OP2)
    await e.press(oq.ACTION_ANSWERED, n, OP2)
    text, rows = e.tg.messages[(OP1, 555)]
    assert _urls(rows) == [] and "✅ Обработано (Оператор 2)" in text
    assert e.store.views(n) == []         # закрытая карточка больше не отслеживается
    e.repo.close()


async def test_failed_resend_after_return_keeps_old_copy_working(env):
    n = env.add(122)
    await env.dispatcher.check_once()
    old_op2 = env.tg.card_id(OP2, n)
    await env.take(n, OP1)
    env.tg.fail_for.add(OP2)
    await env.press(oq.ACTION_RETURN, n, OP1)
    text, rows = env.tg.messages[(OP2, old_op2)]
    assert text.startswith(f"💊 Медицина | Новое обсуждение №{n}")   # не «актуальная карточка ниже»
    assert _labels(rows) == ["🙋 Взять в работу", "⏭ Пропустить"]
    assert env.store.card_message(n, OP2) == old_op2


async def test_backlog_alert_counts_from_return_not_creation(env):
    cfg = replace(env.cfg, admins=(OP1,), backlog_alert_minutes=30)
    env.dispatcher = oq.OperatorQueueDispatcher(env.store, cfg, env.tg.send, env.tg.edit, clock=lambda: env.now)
    n = env.add(123)
    await env.dispatcher.check_once()
    await env.take(n, OP2)
    env.now = NOW + timedelta(minutes=60)
    await env.press(oq.ACTION_RETURN, n, OP2)
    await env.dispatcher.check_once()
    assert not [v for v in env.tg.plain(OP1) if v[0].startswith("⚠️ Ждут")]   # только что освободилась
    env.now = NOW + timedelta(minutes=91)
    await env.dispatcher.check_once()
    assert len([v for v in env.tg.plain(OP1) if v[0].startswith("⚠️ Ждут")]) == 1


def test_link_ttl_must_outlast_take_timeout(base_cfg, tmp_path):
    import yaml
    raw = yaml.safe_load((PROJECT_ROOT / "config" / "threads_directions.yaml").read_text(encoding="utf-8"))
    raw["operator_queue"]["link_ttl_hours"] = 3
    raw["operator_queue"]["take_timeout_minutes"] = 120
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ThreadsConfigError, match="link_ttl_hours"):
        load_threads_config(path, root=PROJECT_ROOT)


async def test_test_mode_cards_are_marked_and_isolated(tmp_path, qcfg):
    """Демо-режим: «🧪 ТЕСТ» в заголовке, кнопки thd_; рабочий диспетчер их не
    принимает, тестовый — не принимает рабочие."""
    e = _Env(tmp_path, replace(qcfg, test_mode=True))
    e.dispatcher = oq.OperatorQueueDispatcher(e.store, e.cfg, e.tg.send, e.tg.edit, clock=lambda: e.now)
    n = e.add(124)
    await e.dispatcher.check_once()
    text, rows = e.tg.card(OP1, n)
    assert text.startswith(f"🧪 ТЕСТ · 💊 Медицина | Новое обсуждение №{n}")
    assert all(data.startswith(b"thd_") for row in rows for _l, data in row)
    assert not (await e.dispatcher.handle_callback(oq.callback(oq.ACTION_TAKE, n), OP1)).ok
    assert (await e.dispatcher.handle_callback(oq.callback(oq.ACTION_TAKE, n, test=True), OP1)).ok
    prod = oq.OperatorQueueDispatcher(e.store, qcfg, e.tg.send, e.tg.edit, clock=lambda: e.now)
    assert not (await prod.handle_callback(oq.callback(oq.ACTION_ANSWERED, n, test=True), OP1)).ok
    e.repo.close()


async def test_stats_filter_by_source(env):
    a = env.add(125)
    b = env.store.enqueue(direction="medicine_tbilisi", post_fp="f" * 64, category="PRICE_REQUEST",
                          geo="TBILISI_CONFIRMED", posted_at=NOW, now=NOW, permalink=link(126),
                          source=oq.SOURCE_TELEGRAM)
    await env.dispatcher.check_once()
    await env.take(a, OP1)
    await env.press(oq.ACTION_ANSWERED, a, OP1)
    start, end = NOW - timedelta(hours=1), NOW + timedelta(hours=1)
    ops = env.cfg.operators
    assert env.store.stats(start, end, ops).created == 2
    threads = env.store.stats(start, end, ops, source=oq.SOURCE_THREADS)
    telegram = env.store.stats(start, end, ops, source=oq.SOURCE_TELEGRAM)
    assert (threads.created, threads.answered, threads.open_now) == (1, 1, 0)
    assert (telegram.created, telegram.answered, telegram.open_now) == (1, 0, 1)
    assert "🔵 Источник — Telegram" in env.tg.card(OP1, b)[0]
    assert env.store.enqueue(direction="medicine_tbilisi", post_fp="e" * 64, category="PRICE_REQUEST",
                             geo="TBILISI_CONFIRMED", posted_at=NOW, now=NOW, permalink=link(127),
                             source="vk") is None
