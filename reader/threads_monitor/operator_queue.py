"""Очередь публичных обсуждений для операторов (режим «обсуждения → оператор»).

Сценарий: монитор находит публичное обсуждение спроса в Тбилиси → карточка
приходит авторизованным операторам в админ-бот → оператор открывает
публикацию по ссылке и ВРУЧНУЮ отвечает публично от аккаунта бренда →
отмечает результат кнопкой. Автоматических сообщений авторам нет: бот не
пишет в Threads и не пишет авторам — только операторам.

Что хранится (thr_opq_*):
- номер карточки, HMAC-отпечаток id публикации (тот же, что в дедупликации),
  направление, категория спроса, класс географии, время публикации и
  постановки в очередь, статус, оператор (numeric Telegram id сотрудника),
  отметки времени — для статистики сотрудников;
- ссылка на публикацию — ТОЛЬКО пока карточка открыта: при закрытии
  (ответ / неактуально / пропущено всеми) и по сроку link_ttl_hours она
  стирается (NULL), а копии карточек у операторов редактируются — кнопка
  со ссылкой исчезает.

Что НЕ хранится: текст публикации, названия препаратов рядом со ссылкой
(пара «аккаунт + препарат» не создаётся даже временно — препарат оператор
видит, открыв публикацию), username/имя/id автора (ссылку не разбираем),
контакты, диагнозы. Нет таблиц «по человеку»: строка — это рабочая задача
по одной публичной публикации, а не профиль.

Ответ оператора — только справочный (рецепт, врач, лицензированные
аптеки): предлагать в Threads найти/привезти/продать рецептурный препарат
нельзя (Community Standards «Restricted goods», закон Грузии о лекарствах,
ст. 11³ и 16) — см. docs/threads/OPERATOR_QUEUE.md.

Защита от повторной обработки: взятие — условный UPDATE … WHERE
status='new' (атомарно и между процессами SQLite); закрыть может только
взявший оператор (или любой — если карточка ещё свободна, тогда это
«взял и сразу закрыл»). Копии у остальных операторов сразу показывают,
кто взял, и теряют кнопки.
"""

import asyncio
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median

from reader.threads_monitor.config import OperatorQueueConfig

logger = logging.getLogger(__name__)

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"

NEW = "new"
TAKEN = "taken"
ANSWERED = "answered"
IRRELEVANT = "irrelevant"
SKIPPED = "skipped"      # пропущено всеми операторами
EXPIRED = "expired"
OPEN_STATUSES = (NEW, TAKEN)
CLOSED_STATUSES = (ANSWERED, IRRELEVANT, SKIPPED, EXPIRED)

# Только канонические адреса публикаций Threads; всё остальное — не ссылка
# для оператора (карточка без ссылки не создаётся).
PERMALINK_RE = re.compile(r"^https://www\.threads\.(?:com|net)/@[A-Za-z0-9._]{1,30}/post/[A-Za-z0-9_-]{5,64}/?$")

CATEGORY_LABELS = {
    "PURCHASE_REQUEST": "🛒 Покупка",
    "AVAILABILITY_REQUEST": "🔎 Наличие",
    "PRICE_REQUEST": "💵 Цена",
    "DELIVERY_REQUEST": "🚚 Доставка",
}
GEO_LABELS = {"TBILISI_CONFIRMED": "Тбилиси"}

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS thr_opq_items (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        direction   TEXT NOT NULL,
        post_fp     TEXT NOT NULL,
        category    TEXT NOT NULL,
        geo         TEXT NOT NULL,
        posted_at   TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'new',
        operator_id INTEGER,
        taken_at    TEXT,
        closed_at   TEXT,
        permalink   TEXT,
        UNIQUE (direction, post_fp)
    )
    """,
    "CREATE INDEX IF NOT EXISTS thr_opq_items_status ON thr_opq_items (status, created_at)",
    """
    CREATE TABLE IF NOT EXISTS thr_opq_cards (
        item_id     INTEGER NOT NULL,
        operator_id INTEGER NOT NULL,
        message_id  INTEGER NOT NULL,
        sent_at     TEXT NOT NULL,
        PRIMARY KEY (item_id, operator_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_opq_skips (
        item_id     INTEGER NOT NULL,
        operator_id INTEGER NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (item_id, operator_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_opq_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id     INTEGER NOT NULL,
        operator_id INTEGER,
        action      TEXT NOT NULL,
        at          TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS thr_opq_log_at ON thr_opq_log (at)",
)


def _fmt(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=timezone.utc)


# Демонстрация и тесты на синтетике: домен .invalid (RFC 2606) никогда не
# ведёт к реальному аккаунту. Принимается только у хранилища с demo=True.
DEMO_LINK_RE = re.compile(r"^https://threads\.demo\.invalid/post/[A-Z0-9-]{3,32}$")


def valid_permalink(value, *, demo: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    link = value.strip()
    if PERMALINK_RE.match(link) or (demo and DEMO_LINK_RE.match(link)):
        return link
    return None


@dataclass(frozen=True)
class QueueItem:
    id: int
    direction: str
    category: str
    geo: str
    posted_at: datetime
    created_at: datetime
    status: str
    operator_id: int | None
    taken_at: datetime | None
    closed_at: datetime | None
    permalink: str | None


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    toast: str
    changed: bool = False


@dataclass
class OperatorStats:
    operator_id: int
    label: str
    taken: int = 0
    answered: int = 0
    irrelevant: int = 0
    skipped: int = 0
    returned: int = 0
    auto_returned: int = 0
    minutes_to_take: float | None = None
    minutes_to_close: float | None = None


@dataclass
class QueueStats:
    created: int
    answered: int
    irrelevant: int
    skipped_all: int
    expired: int
    open_now: int
    taken_now: int
    minutes_to_take: float | None
    operators: list[OperatorStats]


class OperatorQueueStore:
    """Таблицы thr_opq_* в той же SQLite, что и монитор (WAL)."""

    def __init__(self, conn: sqlite3.Connection, *, demo: bool = False):
        self._conn = conn
        self.demo = demo
        for statement in _SCHEMA:
            self._conn.execute(statement)
        self._conn.commit()

    # ---- постановка в очередь (процесс монитора) ----

    def enqueue(self, *, direction: str, post_fp: str, category: str, geo: str, posted_at: datetime,
                now: datetime, permalink: str) -> int | None:
        link = valid_permalink(permalink, demo=self.demo)
        if link is None:
            return None
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO thr_opq_items (direction, post_fp, category, geo, posted_at, created_at, "
            "permalink) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (direction, post_fp, category, geo, _fmt(posted_at), _fmt(now), link),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            return None
        item_id = int(cur.lastrowid)
        self._log(item_id, None, "queued", now)
        return item_id

    # ---- чтение ----

    def get(self, item_id: int) -> QueueItem | None:
        row = self._conn.execute(
            "SELECT id, direction, category, geo, posted_at, created_at, status, operator_id, taken_at, "
            "closed_at, permalink FROM thr_opq_items WHERE id = ?", (item_id,),
        ).fetchone()
        return _item(row) if row else None

    def to_deliver(self, operator_ids: tuple[int, ...], *, limit: int = 20) -> list[tuple[QueueItem, int]]:
        """(карточка, оператор): открытые свободные карточки, которых у
        оператора ещё нет и которые он не пропускал."""
        out: list[tuple[QueueItem, int]] = []
        if not operator_ids:
            return out
        rows = self._conn.execute(
            "SELECT id, direction, category, geo, posted_at, created_at, status, operator_id, taken_at, "
            "closed_at, permalink FROM thr_opq_items WHERE status = 'new' ORDER BY id LIMIT 200",
        ).fetchall()
        for row in rows:
            item = _item(row)
            have = {r[0] for r in self._conn.execute(
                "SELECT operator_id FROM thr_opq_cards WHERE item_id = ? UNION "
                "SELECT operator_id FROM thr_opq_skips WHERE item_id = ?", (item.id, item.id),
            )}
            for oid in operator_ids:
                if oid not in have:
                    out.append((item, oid))
                    if len(out) >= limit:
                        return out
        return out

    def record_card(self, item_id: int, operator_id: int, message_id: int, now: datetime) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO thr_opq_cards (item_id, operator_id, message_id, sent_at) VALUES (?, ?, ?, ?)",
            (item_id, operator_id, int(message_id), _fmt(now)),
        )
        self._conn.commit()

    def cards(self, item_id: int) -> list[tuple[int, int]]:
        return [(int(r[0]), int(r[1])) for r in self._conn.execute(
            "SELECT operator_id, message_id FROM thr_opq_cards WHERE item_id = ? ORDER BY operator_id", (item_id,),
        )]

    def skipped_by(self, item_id: int) -> set[int]:
        return {int(r[0]) for r in self._conn.execute(
            "SELECT operator_id FROM thr_opq_skips WHERE item_id = ?", (item_id,),
        )}

    # ---- действия операторов (атомарные условные UPDATE) ----

    def claim(self, item_id: int, operator_id: int, now: datetime) -> bool:
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = 'taken', operator_id = ?, taken_at = ? "
            "WHERE id = ? AND status = 'new'",
            (operator_id, _fmt(now), item_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "take", now)
            return True
        return False

    def close(self, item_id: int, operator_id: int, outcome: str, now: datetime) -> bool:
        """Закрыть: свою взятую карточку или свободную («взял и закрыл»)."""
        if outcome not in (ANSWERED, IRRELEVANT):
            raise ValueError(outcome)
        stamp = _fmt(now)
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = ?, closed_at = ?, operator_id = ?, "
            "taken_at = COALESCE(taken_at, ?), permalink = NULL "
            "WHERE id = ? AND (status = 'new' OR (status = 'taken' AND operator_id = ?))",
            (outcome, stamp, operator_id, stamp, item_id, operator_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, outcome, now)
            return True
        return False

    def release(self, item_id: int, operator_id: int, now: datetime) -> bool:
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = 'new', operator_id = NULL, taken_at = NULL "
            "WHERE id = ? AND status = 'taken' AND operator_id = ?",
            (item_id, operator_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "return", now)
            return True
        return False

    def skip(self, item_id: int, operator_id: int, now: datetime, *, all_operators: tuple[int, ...]) -> bool:
        """Пропуск — личный: карточка остаётся другим. Пропустили все — закрыта."""
        item = self.get(item_id)
        if item is None or item.status != NEW:
            return False
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO thr_opq_skips (item_id, operator_id, at) VALUES (?, ?, ?)",
            (item_id, operator_id, _fmt(now)),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "skip", now)
        if set(all_operators) <= self.skipped_by(item_id):
            done = self._conn.execute(
                "UPDATE thr_opq_items SET status = 'skipped', closed_at = ?, permalink = NULL "
                "WHERE id = ? AND status = 'new'", (_fmt(now), item_id),
            )
            self._conn.commit()
            if done.rowcount == 1:
                self._log(item_id, None, "skipped_all", now)
        return True

    # ---- сроки ----

    def auto_return(self, now: datetime, timeout: timedelta) -> list[int]:
        rows = self._conn.execute(
            "SELECT id, operator_id FROM thr_opq_items WHERE status = 'taken' AND taken_at < ?",
            (_fmt(now - timeout),),
        ).fetchall()
        returned = []
        for item_id, operator_id in rows:
            cur = self._conn.execute(
                "UPDATE thr_opq_items SET status = 'new', operator_id = NULL, taken_at = NULL "
                "WHERE id = ? AND status = 'taken' AND operator_id = ?", (item_id, operator_id),
            )
            if cur.rowcount == 1:
                self._log(item_id, operator_id, "auto_return", now, commit=False)
                returned.append(int(item_id))
        self._conn.commit()
        return returned

    def expire(self, now: datetime, ttl: timedelta) -> list[int]:
        rows = self._conn.execute(
            "SELECT id FROM thr_opq_items WHERE status IN ('new', 'taken') AND created_at < ?",
            (_fmt(now - ttl),),
        ).fetchall()
        expired = []
        for (item_id,) in rows:
            cur = self._conn.execute(
                "UPDATE thr_opq_items SET status = 'expired', closed_at = ?, permalink = NULL "
                "WHERE id = ? AND status IN ('new', 'taken')", (_fmt(now), item_id),
            )
            if cur.rowcount == 1:
                self._log(item_id, None, "expire", now, commit=False)
                expired.append(int(item_id))
        self._conn.commit()
        return expired

    def purge_closed_links(self) -> int:
        """Страховка: у закрытых карточек ссылок нет никогда."""
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET permalink = NULL WHERE status NOT IN ('new', 'taken') AND permalink IS NOT NULL",
        )
        self._conn.commit()
        return cur.rowcount

    def purge_old(self, now: datetime, retention: timedelta) -> int:
        cutoff = _fmt(now - retention)
        ids = [r[0] for r in self._conn.execute(
            "SELECT id FROM thr_opq_items WHERE status NOT IN ('new', 'taken') AND closed_at < ?", (cutoff,),
        )]
        for item_id in ids:
            for table in ("thr_opq_cards", "thr_opq_skips", "thr_opq_log"):
                self._conn.execute(f"DELETE FROM {table} WHERE item_id = ?", (item_id,))
            self._conn.execute("DELETE FROM thr_opq_items WHERE id = ?", (item_id,))
        self._conn.commit()
        return len(ids)

    # ---- статистика сотрудников ----

    def stats(self, start: datetime, end: datetime, operators: tuple[tuple[int, str], ...]) -> QueueStats:
        lo, hi = _fmt(start), _fmt(end)
        log = self._conn.execute(
            "SELECT item_id, operator_id, action, at FROM thr_opq_log WHERE at >= ? AND at < ? ORDER BY id",
            (lo, hi),
        ).fetchall()
        by_op: dict[int, OperatorStats] = {uid: OperatorStats(uid, label) for uid, label in operators}
        field_for = {"take": "taken", ANSWERED: "answered", IRRELEVANT: "irrelevant", "skip": "skipped",
                     "return": "returned", "auto_return": "auto_returned"}
        totals = {"queued": 0, ANSWERED: 0, IRRELEVANT: 0, "skipped_all": 0, "expire": 0}
        take_minutes: dict[int, list[float]] = {}
        close_minutes: dict[int, list[float]] = {}
        all_take: list[float] = []
        for item_id, operator_id, action, at in log:
            if action in totals:
                totals[action] += 1
            if operator_id is None:
                continue
            st = by_op.setdefault(int(operator_id), OperatorStats(int(operator_id), f"id {operator_id}"))
            name = field_for.get(action)
            if name:
                setattr(st, name, getattr(st, name) + 1)
            item = self._conn.execute(
                "SELECT created_at, taken_at FROM thr_opq_items WHERE id = ?", (item_id,),
            ).fetchone()
            if item is None:
                continue
            at_dt = _parse(at)
            if action == "take":
                minutes = (at_dt - _parse(item[0])).total_seconds() / 60
                take_minutes.setdefault(st.operator_id, []).append(minutes)
                all_take.append(minutes)
            elif action in (ANSWERED, IRRELEVANT) and item[1]:
                minutes = (at_dt - _parse(item[1])).total_seconds() / 60
                close_minutes.setdefault(st.operator_id, []).append(minutes)
        for uid, st in by_op.items():
            if take_minutes.get(uid):
                st.minutes_to_take = round(median(take_minutes[uid]), 1)
            if close_minutes.get(uid):
                st.minutes_to_close = round(median(close_minutes[uid]), 1)
        open_now = self._conn.execute("SELECT COUNT(*) FROM thr_opq_items WHERE status = 'new'").fetchone()[0]
        taken_now = self._conn.execute("SELECT COUNT(*) FROM thr_opq_items WHERE status = 'taken'").fetchone()[0]
        return QueueStats(
            created=totals["queued"], answered=totals[ANSWERED], irrelevant=totals[IRRELEVANT],
            skipped_all=totals["skipped_all"], expired=totals["expire"], open_now=int(open_now),
            taken_now=int(taken_now), minutes_to_take=round(median(all_take), 1) if all_take else None,
            operators=list(by_op.values()),
        )

    def _log(self, item_id: int, operator_id: int | None, action: str, now: datetime, *, commit: bool = True) -> None:
        self._conn.execute(
            "INSERT INTO thr_opq_log (item_id, operator_id, action, at) VALUES (?, ?, ?, ?)",
            (item_id, operator_id, action, _fmt(now)),
        )
        if commit:
            self._conn.commit()


def _item(row) -> QueueItem:
    return QueueItem(
        id=int(row[0]), direction=row[1], category=row[2], geo=row[3], posted_at=_parse(row[4]),
        created_at=_parse(row[5]), status=row[6], operator_id=row[7], taken_at=_parse(row[8]),
        closed_at=_parse(row[9]), permalink=row[10],
    )


# ---------------- постановка в очередь из обработчика ----------------

class QueueIntake:
    """Фильтр процесса монитора: в очередь — только спрос в Тбилиси нужных
    категорий, свежий и с проверенной ссылкой; остальное не попадает."""

    def __init__(self, store: OperatorQueueStore, cfg: OperatorQueueConfig):
        self._store = store
        self._cfg = cfg

    def offer(self, direction: str, post_fp: str, post, result, now: datetime) -> bool:
        cfg = self._cfg
        if not cfg.enabled or direction != cfg.direction:
            return False
        if not result.counted or result.category not in cfg.categories or result.geo not in cfg.geo:
            return False
        posted = post.timestamp if post.timestamp.tzinfo else post.timestamp.replace(tzinfo=timezone.utc)
        if now - posted > timedelta(hours=cfg.max_post_age_hours):
            return False
        link = valid_permalink(getattr(post, "permalink", None), demo=self._store.demo)
        if link is None:
            return False
        return self._store.enqueue(
            direction=direction, post_fp=post_fp, category=result.category, geo=result.geo,
            posted_at=posted, now=now, permalink=link,
        ) is not None


# ---------------- карточки ----------------

ACTION_TAKE = "t"
ACTION_SKIP = "s"
ACTION_ANSWERED = "a"
ACTION_IRRELEVANT = "x"
ACTION_RETURN = "r"
_ACTIONS = (ACTION_TAKE, ACTION_SKIP, ACTION_ANSWERED, ACTION_IRRELEVANT, ACTION_RETURN)
_PREFIX = "thq_"
_CB_RE = re.compile(r"^thq_([tsaxr])_(\d{1,12})$")

Rows = list[list[tuple[str, bytes | str]]]


def callback(action: str, item_id: int) -> bytes:
    if action not in _ACTIONS:
        raise ValueError(action)
    return f"{_PREFIX}{action}_{int(item_id)}".encode("ascii")


def is_queue_callback(data: bytes | None) -> bool:
    return bool(data) and data.startswith(_PREFIX.encode("ascii"))


def parse_callback(data: bytes | None) -> tuple[str, int] | None:
    try:
        match = _CB_RE.match((data or b"").decode("ascii"))
    except UnicodeDecodeError:
        return None
    return (match.group(1), int(match.group(2))) if match else None


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def ago(moment: datetime, now: datetime) -> str:
    seconds = max(0, int((now - moment).total_seconds()))
    if seconds < 60:
        return "только что"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} {_plural(minutes, 'минуту', 'минуты', 'минут')} назад"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} {_plural(hours, 'час', 'часа', 'часов')} назад"
    days = hours // 24
    return f"{days} {_plural(days, 'день', 'дня', 'дней')} назад"


RULES = ("Ответ — вручную, публично от {account}, только справка: нужен рецепт, врач, лицензированные "
         "аптеки. Не предлагайте найти/привезти/продать препарат, не пишите в личные сообщения.")


def render_card(item: QueueItem, viewer_id: int, cfg: OperatorQueueConfig, now: datetime,
                *, skipped_by_viewer: bool = False) -> tuple[str, Rows]:
    """Текст и кнопки карточки для конкретного оператора."""
    head = "💊 Новое обсуждение" if item.status in OPEN_STATUSES else "💊 Обсуждение"
    what = CATEGORY_LABELS.get(item.category, item.category)
    lines = [
        f"{head} №{item.id}",
        f"📍 {GEO_LABELS.get(item.geo, item.geo)} · 🌐 Threads · 🕐 {ago(item.posted_at, now)}",
        what,
    ]
    rows: Rows = []
    label = cfg.operator_label(item.operator_id) if item.operator_id is not None else None
    who = label or "оператор"
    account = cfg.reply_account or "аккаунта бренда"
    open_row = [("🔗 Открыть публикацию", item.permalink)] if item.permalink else []
    if item.status == NEW and skipped_by_viewer:
        lines.append("⏭ Вы пропустили — карточка осталась другим операторам.")
    elif item.status == NEW:
        lines.append(RULES.format(account=account))
        rows = [r for r in (
            open_row,
            [("🙋 Взять в работу", callback(ACTION_TAKE, item.id)), ("⏭ Пропустить", callback(ACTION_SKIP, item.id))],
            [("✅ Ответ предоставлен", callback(ACTION_ANSWERED, item.id)),
             ("❌ Неактуально", callback(ACTION_IRRELEVANT, item.id))],
        ) if r]
    elif item.status == TAKEN and item.operator_id == viewer_id:
        lines.append("🙋 В работе у вас. " + RULES.format(account=account))
        rows = [r for r in (
            open_row,
            [("✅ Ответ предоставлен", callback(ACTION_ANSWERED, item.id)),
             ("❌ Неактуально", callback(ACTION_IRRELEVANT, item.id))],
            [("↩️ Вернуть в очередь", callback(ACTION_RETURN, item.id))],
        ) if r]
    elif item.status == TAKEN:
        lines.append(f"🔒 В работе: {who}")
    elif item.status == ANSWERED:
        lines.append(f"✅ Ответ предоставлен — {who}")
    elif item.status == IRRELEVANT:
        lines.append(f"❌ Неактуально — {who}")
    elif item.status == SKIPPED:
        lines.append("⏭ Пропущено всеми операторами")
    elif item.status == EXPIRED:
        lines.append("⌛ Истёк срок — ссылка удалена")
    return "\n".join(lines), rows


# ---------------- диспетчер (процесс админ-бота) ----------------

SendCard = Callable[[int, str, Rows], Awaitable[int]]
EditCard = Callable[[int, int, str, Rows], Awaitable[None]]

DENIED = "⛔ Очередь обсуждений доступна только операторам."
STALE = "Кнопка устарела."


class OperatorQueueDispatcher:
    def __init__(self, store: OperatorQueueStore, cfg: OperatorQueueConfig, send: SendCard, edit: EditCard,
                 *, clock: Callable[[], datetime] | None = None, per_check: int = 20):
        self._store = store
        self._cfg = cfg
        self._send = send
        self._edit = edit
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._per_check = per_check
        self._lock = asyncio.Lock()

    def is_operator(self, user_id: int) -> bool:
        return user_id in self._cfg.operator_ids()

    async def refresh(self, item_id: int) -> None:
        item = self._store.get(item_id)
        if item is None:
            return
        now = self._clock()
        skipped = self._store.skipped_by(item_id)
        for operator_id, message_id in self._store.cards(item_id):
            text, rows = render_card(item, operator_id, self._cfg, now, skipped_by_viewer=operator_id in skipped)
            try:
                await self._edit(operator_id, message_id, text, rows)
            except Exception as exc:  # noqa: BLE001 — удалённое сообщение / «не изменилось» не мешают остальным
                logger.info("очередь операторов: карточка №%s не обновлена (%s)", item_id, type(exc).__name__)

    async def check_once(self) -> int:
        async with self._lock:
            now = self._clock()
            cfg = self._cfg
            changed = self._store.expire(now, timedelta(hours=cfg.link_ttl_hours))
            changed += self._store.auto_return(now, timedelta(minutes=cfg.take_timeout_minutes))
            self._store.purge_closed_links()
            self._store.purge_old(now, timedelta(days=cfg.stats_retention_days))
            for item_id in changed:
                await self.refresh(item_id)
            sent = 0
            for item, operator_id in self._store.to_deliver(cfg.operator_ids(), limit=self._per_check):
                text, rows = render_card(item, operator_id, cfg, now)
                try:
                    message_id = await self._send(operator_id, text, rows)
                except Exception as exc:  # noqa: BLE001 — оператор не открыл бота / сеть
                    logger.warning("очередь операторов: карточка №%s не доставлена (%s)", item.id, type(exc).__name__)
                    continue
                self._store.record_card(item.id, operator_id, int(message_id), now)
                sent += 1
            return sent

    async def handle_callback(self, data: bytes | None, user_id: int) -> ActionResult:
        parsed = parse_callback(data)
        if parsed is None:
            return ActionResult(False, STALE)
        if not self.is_operator(user_id):
            return ActionResult(False, DENIED)
        action, item_id = parsed
        async with self._lock:
            now = self._clock()
            item = self._store.get(item_id)
            if item is None:
                return ActionResult(False, STALE)
            if action == ACTION_TAKE:
                ok = self._store.claim(item_id, user_id, now)
                result = ActionResult(True, f"🙋 №{item_id} — в работе у вас.", True) if ok else self._busy(item_id, user_id)
            elif action in (ACTION_ANSWERED, ACTION_IRRELEVANT):
                outcome = ANSWERED if action == ACTION_ANSWERED else IRRELEVANT
                ok = self._store.close(item_id, user_id, outcome, now)
                done = "✅ Отмечено: ответ предоставлен." if outcome == ANSWERED else "❌ Отмечено: неактуально."
                result = ActionResult(True, f"№{item_id}: {done}", True) if ok else self._busy(item_id, user_id)
            elif action == ACTION_SKIP:
                ok = self._store.skip(item_id, user_id, now, all_operators=self._cfg.operator_ids())
                result = ActionResult(True, f"⏭ №{item_id} пропущено.", True) if ok else self._busy(item_id, user_id)
            else:  # ACTION_RETURN
                ok = self._store.release(item_id, user_id, now)
                result = ActionResult(True, f"↩️ №{item_id} возвращено в очередь.", True) if ok else self._busy(item_id, user_id)
        if result.changed:
            await self.refresh(item_id)
        return result

    def _busy(self, item_id: int, user_id: int) -> ActionResult:
        item = self._store.get(item_id)
        if item is None:
            return ActionResult(False, STALE)
        if item.status == TAKEN and item.operator_id == user_id:
            return ActionResult(False, f"🙋 №{item_id} уже в работе у вас.")
        if item.status == TAKEN and item.operator_id != user_id:
            who = self._cfg.operator_label(item.operator_id) or "другой оператор"
            return ActionResult(False, f"🔒 №{item_id} уже в работе: {who}.")
        if item.status in CLOSED_STATUSES:
            return ActionResult(False, f"№{item_id} уже закрыто.")
        return ActionResult(False, STALE)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check_once()
            except Exception as exc:  # noqa: BLE001 — БД занята — попробуем в следующий раз
                logger.warning("очередь операторов: проверка не удалась (%s)", type(exc).__name__)
            await asyncio.sleep(self._cfg.poll_seconds)


def format_staff_stats(stats: QueueStats, period_label: str) -> str:
    lines = [
        f"🙋 Обсуждения для операторов — {period_label}",
        f"Поставлено в очередь: {stats.created}",
        f"Ответ предоставлен: {stats.answered} · неактуально: {stats.irrelevant}",
        f"Пропущено всеми: {stats.skipped_all} · истекло без ответа: {stats.expired}",
        f"Сейчас: ждут оператора {stats.open_now}, в работе {stats.taken_now}",
    ]
    if stats.minutes_to_take is not None:
        lines.append(f"Медиана до взятия: {stats.minutes_to_take:g} мин")
    lines.append("")
    lines.append("Сотрудники:")
    if not stats.operators:
        lines.append("— операторы не назначены")
    for st in stats.operators:
        part = (f"• {st.label}: взято {st.taken}, ответов {st.answered}, неактуально {st.irrelevant}, "
                f"пропусков {st.skipped}")
        if st.returned or st.auto_returned:
            part += f", возвратов {st.returned + st.auto_returned}"
        if st.minutes_to_take is not None:
            part += f"; до взятия ~{st.minutes_to_take:g} мин"
        if st.minutes_to_close is not None:
            part += f", до отметки ~{st.minutes_to_close:g} мин"
        lines.append(part)
    lines.append("")
    lines.append("Входящие обращения и заказы — в разделе «ФармМост» (источник «threads»).")
    return "\n".join(lines)
