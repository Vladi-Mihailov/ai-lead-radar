"""Очередь публичных обсуждений для операторов (режим «обсуждения → оператор»).

Сценарий: монитор находит публичное обсуждение спроса в Тбилиси → карточка
приходит авторизованным операторам в админ-бот → оператор берёт её в работу,
открывает публикацию по ссылке и ВРУЧНУЮ отвечает публично от аккаунта
бренда → отмечает результат кнопкой. Автоматических сообщений авторам нет:
бот не пишет в Threads и не пишет авторам — только операторам.

Что хранится (thr_opq_*):
- номер карточки, HMAC-отпечаток id публикации (тот же, что в дедупликации),
  направление, категория спроса, класс географии, время публикации и
  постановки в очередь, статус, оператор (numeric Telegram id сотрудника),
  отметки времени — для статистики сотрудников;
- ссылка на публикацию — ТОЛЬКО пока карточка открыта: при закрытии
  (ответ / неактуально / пропущено всеми) и по сроку link_ttl_hours она
  стирается (NULL). Ссылку видит только взявший карточку оператор (кнопка
  «🔗 Открыть публикацию» появляется после «🙋 Взять в работу»);
- настройка уведомлений сотрудника (вкл/выкл) и журнал действий сотрудников.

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
взявший оператор. Копии у остальных операторов сразу показывают, кто взял,
и теряют кнопки. Взятая и не закрытая карточка за warn_before_minutes до
take_timeout_minutes даёт взявшему предупреждение (⏳ Продлить), затем
возвращается в очередь — остальным операторам приходит свежая карточка.
"""

import asyncio
import html
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import mean, median

from reader.threads_monitor.config import DELIVERY_USER_ACCOUNT, ROLE_ADMIN, OperatorQueueConfig

logger = logging.getLogger(__name__)

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"

NEW = "new"
TAKEN = "taken"
ANSWERED = "answered"
IRRELEVANT = "irrelevant"
SKIPPED = "skipped"      # пропущено всеми операторами
EXPIRED = "expired"
OPEN_STATUSES = (NEW, TAKEN)

# Источник обсуждения (визуальная метка карточки и фильтр статистики).
SOURCE_THREADS = "threads"
SOURCE_TELEGRAM = "telegram"
SOURCE_LABELS = {SOURCE_THREADS: "⚫ Threads", SOURCE_TELEGRAM: "🔵 Telegram"}
SOURCE_LINES = {SOURCE_THREADS: "⚫ Источник — Threads", SOURCE_TELEGRAM: "🔵 Источник — Telegram"}
TEST_MARK = "🧪 ТЕСТ"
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
STATUS_LABELS = {
    NEW: "Новое",
    TAKEN: "В работе",
    ANSWERED: "✅ Обработано",
    IRRELEVANT: "❌ Неактуально",
    SKIPPED: "⏭ Пропущено всеми операторами",
    EXPIRED: "⌛ Истёк срок",
}
ACTION_LABELS = {
    "queued": "🆕 поставлено в очередь",
    "take": "🙋 взято в работу",
    "skip": "⏭ пропущено",
    "return": "↩️ возвращено в очередь",
    "auto_return": "⌛ возвращено автоматически",
    "extend": "⏳ продлено",
    "warn": "⏳ предупреждение об автовозврате",
    ANSWERED: "✅ обработано",
    IRRELEVANT: "❌ неактуально",
    "skipped_all": "⏭ пропущено всеми",
    "expire": "⌛ истёк срок",
    "notify_on": "🔔 уведомления включены",
    "notify_off": "🔕 уведомления выключены",
}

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
    # Лента (feed_round / last_returned_by) ищет возвраты по карточке.
    "CREATE INDEX IF NOT EXISTS thr_opq_log_item ON thr_opq_log (item_id, action)",
    # Служебные отметки (heartbeat диспетчера админ-бота для контроля здоровья).
    """
    CREATE TABLE IF NOT EXISTS thr_opq_meta (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL
    )
    """,
    # Настройка сотрудника: присылать ли новые карточки (по умолчанию — да).
    # Карточка, открытая из списка или предупреждения (не основная копия):
    # такие сообщения тоже обновляются при смене статуса — иначе в них
    # осталась бы кнопка со ссылкой после закрытия карточки.
    """
    CREATE TABLE IF NOT EXISTS thr_opq_views (
        item_id     INTEGER NOT NULL,
        operator_id INTEGER NOT NULL,
        message_id  INTEGER NOT NULL,
        at          TEXT NOT NULL,
        PRIMARY KEY (item_id, operator_id, message_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_opq_prefs (
        operator_id INTEGER PRIMARY KEY,
        notify      INTEGER NOT NULL DEFAULT 1,
        updated_at  TEXT NOT NULL
    )
    """,
    # Первичные уведомления пользовательского аккаунта ai-lead-radar
    # (delivery: user_account): кому и в каком круге (1 — новое обсуждение,
    # 2+ — после возврата в очередь) ушло сообщение со ссылкой на карточку.
    # Только номера: ни текста, ни ссылок на публикации.
    """
    CREATE TABLE IF NOT EXISTS thr_opq_feed (
        item_id     INTEGER NOT NULL,
        operator_id INTEGER NOT NULL,
        feed_round  INTEGER NOT NULL,
        message_id  INTEGER,
        sent_at     TEXT NOT NULL,
        PRIMARY KEY (item_id, operator_id, feed_round)
    )
    """,
)
# Колонки v2 (добавляются к существующей таблице без потери данных):
# touched_at — отсчёт автовозврата (взятие/продление; taken_at остаётся
# моментом взятия для статистики), warned_at — предупреждение отправлено,
# alerted_at — администраторам сообщено о зависшей свободной карточке.
# source — источник обсуждения (threads | telegram), у старых строк — threads.
_V2_COLUMNS = (("touched_at", "TEXT"), ("warned_at", "TEXT"), ("alerted_at", "TEXT"),
               ("source", "TEXT NOT NULL DEFAULT 'threads'"))
_ITEM_COLUMNS = ("id, direction, category, geo, posted_at, created_at, status, operator_id, taken_at, "
                 "closed_at, permalink, touched_at, warned_at, source")


def _fmt(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=timezone.utc)


# Демонстрация и тесты на синтетике: домен .invalid (RFC 2606) никогда не
# ведёт к реальному аккаунту; демо-режим админ-бота (threads_monitor/demo_mode.py)
# ведёт на страницу бренда с ?demo=N. Принимается только у хранилища с demo=True.
DEMO_LINK_RE = re.compile(
    r"^(?:https://threads\.demo\.invalid/post/[A-Z0-9-]{3,32}"
    r"|https://www\.threads\.com/@pharmmosttbilisi\?demo=\d{1,6})$"
)


def valid_permalink(value, *, demo: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    link = value.strip()
    if PERMALINK_RE.match(link) or (demo and DEMO_LINK_RE.match(link)):
        return link
    return None


def card_number(item_id: int) -> str:
    return f"№{int(item_id)}"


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
    touched_at: datetime | None = None
    warned_at: datetime | None = None
    source: str = SOURCE_THREADS

    @property
    def number(self) -> str:
        return card_number(self.id)

    def return_at(self, timeout: timedelta) -> datetime | None:
        """Когда взятая карточка вернётся в очередь, если не отметить результат."""
        start = self.touched_at or self.taken_at
        return start + timeout if self.status == TAKEN and start else None


@dataclass(frozen=True)
class LogEntry:
    item_id: int
    operator_id: int | None
    action: str
    at: datetime


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    toast: str
    changed: bool = False
    # Новый вид нажатого сообщения (если это не отслеживаемая копия
    # карточки — например, карточка, открытая из списка, или
    # предупреждение): вызывающий редактирует сообщение этим текстом.
    text: str | None = None
    rows: "Rows | None" = None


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

    @property
    def processed(self) -> int:
        return self.answered + self.irrelevant

    @property
    def efficiency(self) -> float | None:
        """Доля взятых обсуждений, по которым отмечен результат."""
        return round(self.processed / self.taken, 3) if self.taken else None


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
    taken: int = 0
    skips: int = 0
    returned: int = 0
    minutes_to_take_mean: float | None = None
    # Задержка обнаружения: от публикации до постановки в очередь.
    detect_minutes_median: float | None = None
    detect_minutes_p90: float | None = None

    @property
    def processed(self) -> int:
        return self.answered + self.irrelevant


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(0.9 * (len(ordered) - 1) + 0.5))], 1)


class OperatorQueueStore:
    """Таблицы thr_opq_* в той же SQLite, что и монитор (WAL)."""

    def __init__(self, conn: sqlite3.Connection, *, demo: bool = False):
        self._conn = conn
        self.demo = demo
        for statement in _SCHEMA:
            self._conn.execute(statement)
        have = {row[1] for row in self._conn.execute("PRAGMA table_info(thr_opq_items)")}
        for name, kind in _V2_COLUMNS:
            if name not in have:
                self._conn.execute(f"ALTER TABLE thr_opq_items ADD COLUMN {name} {kind}")
        self._conn.commit()

    # ---- постановка в очередь (процесс монитора) ----

    def enqueue(self, *, direction: str, post_fp: str, category: str, geo: str, posted_at: datetime,
                now: datetime, permalink: str, source: str = SOURCE_THREADS) -> int | None:
        link = valid_permalink(permalink, demo=self.demo)
        if link is None or source not in SOURCE_LABELS:
            return None
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO thr_opq_items (direction, post_fp, category, geo, posted_at, created_at, "
            "permalink, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (direction, post_fp, category, geo, _fmt(posted_at), _fmt(now), link, source),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            return None
        item_id = int(cur.lastrowid)
        self._log(item_id, None, "queued", now)
        return item_id

    # ---- чтение ----

    def get(self, item_id: int) -> QueueItem | None:
        row = self._conn.execute(f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE id = ?", (item_id,)).fetchone()
        return _item(row) if row else None

    def to_deliver(self, operator_ids: tuple[int, ...], *, limit: int = 20) -> list[tuple[QueueItem, int]]:
        """(карточка, оператор): открытые свободные карточки, которых у
        оператора ещё нет и которые он не пропускал."""
        out: list[tuple[QueueItem, int]] = []
        if not operator_ids:
            return out
        rows = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE status = 'new' ORDER BY id LIMIT 200",
        ).fetchall()
        for row in rows:
            item = _item(row)
            # thr_opq_feed — переход с режима user_account: уведомление со
            # ссылкой уже ушло, карточку ботом не дублировать.
            have = {r[0] for r in self._conn.execute(
                "SELECT operator_id FROM thr_opq_cards WHERE item_id = ? UNION "
                "SELECT operator_id FROM thr_opq_skips WHERE item_id = ? UNION "
                "SELECT operator_id FROM thr_opq_feed WHERE item_id = ?", (item.id, item.id, item.id),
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

    def card_message(self, item_id: int, operator_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT message_id FROM thr_opq_cards WHERE item_id = ? AND operator_id = ?", (item_id, operator_id),
        ).fetchone()
        return int(row[0]) if row else None

    def record_view(self, item_id: int, operator_id: int, message_id: int, now: datetime) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO thr_opq_views (item_id, operator_id, message_id, at) VALUES (?, ?, ?, ?)",
            (item_id, operator_id, int(message_id), _fmt(now)),
        )
        self._conn.commit()

    def views(self, item_id: int) -> list[tuple[int, int]]:
        return [(int(r[0]), int(r[1])) for r in self._conn.execute(
            "SELECT operator_id, message_id FROM thr_opq_views WHERE item_id = ? ORDER BY operator_id, message_id",
            (item_id,),
        )]

    def drop_views(self, item_id: int) -> None:
        self._conn.execute("DELETE FROM thr_opq_views WHERE item_id = ?", (item_id,))
        self._conn.commit()

    def views_of(self, item_id: int, operator_id: int) -> list[int]:
        return [int(r[0]) for r in self._conn.execute(
            "SELECT message_id FROM thr_opq_views WHERE item_id = ? AND operator_id = ? ORDER BY message_id",
            (item_id, operator_id),
        )]

    def drop_views_of(self, item_id: int, operator_id: int) -> None:
        self._conn.execute("DELETE FROM thr_opq_views WHERE item_id = ? AND operator_id = ?", (item_id, operator_id))
        self._conn.commit()

    def skipped_by(self, item_id: int) -> set[int]:
        return {int(r[0]) for r in self._conn.execute(
            "SELECT operator_id FROM thr_opq_skips WHERE item_id = ?", (item_id,),
        )}

    def list_items(self, statuses: tuple[str, ...], *, limit: int = 8, offset: int = 0,
                   operator_id: int | None = None, newest_closed: bool = False) -> list[QueueItem]:
        marks = ",".join("?" for _ in statuses)
        sql = f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE status IN ({marks})"
        args: list = list(statuses)
        if operator_id is not None:
            sql += " AND operator_id = ?"
            args.append(operator_id)
        sql += " ORDER BY closed_at DESC, id DESC" if newest_closed else " ORDER BY id"
        sql += " LIMIT ? OFFSET ?"
        args += [int(limit), int(offset)]
        return [_item(r) for r in self._conn.execute(sql, args)]

    def count_items(self, statuses: tuple[str, ...], *, operator_id: int | None = None,
                    source: str | None = None) -> int:
        marks = ",".join("?" for _ in statuses)
        sql = f"SELECT COUNT(*) FROM thr_opq_items WHERE status IN ({marks})"
        args: list = list(statuses)
        if operator_id is not None:
            sql += " AND operator_id = ?"
            args.append(operator_id)
        if source is not None:
            sql += " AND source = ?"
            args.append(source)
        return int(self._conn.execute(sql, args).fetchone()[0])

    def history(self, *, limit: int = 15, offset: int = 0) -> list[LogEntry]:
        return [
            LogEntry(int(r[0]), None if r[1] is None else int(r[1]), r[2], _parse(r[3]))
            for r in self._conn.execute(
                "SELECT item_id, operator_id, action, at FROM thr_opq_log ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            )
        ]

    def count_history(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM thr_opq_log").fetchone()[0])

    # ---- настройки сотрудников ----

    def notify_enabled(self, operator_id: int) -> bool:
        row = self._conn.execute("SELECT notify FROM thr_opq_prefs WHERE operator_id = ?", (operator_id,)).fetchone()
        return True if row is None else bool(row[0])

    def set_notify(self, operator_id: int, enabled: bool, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO thr_opq_prefs (operator_id, notify, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(operator_id) DO UPDATE SET notify = excluded.notify, updated_at = excluded.updated_at",
            (operator_id, int(bool(enabled)), _fmt(now)),
        )
        self._conn.commit()
        self._log(0, operator_id, "notify_on" if enabled else "notify_off", now)

    def active_operators(self, operator_ids: tuple[int, ...]) -> tuple[int, ...]:
        """Сотрудники с включёнными уведомлениями (по умолчанию — все)."""
        return tuple(uid for uid in operator_ids if self.notify_enabled(uid))

    # ---- действия операторов (атомарные условные UPDATE) ----

    def claim(self, item_id: int, operator_id: int, now: datetime) -> bool:
        stamp = _fmt(now)
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = 'taken', operator_id = ?, taken_at = ?, touched_at = ?, "
            "warned_at = NULL WHERE id = ? AND status = 'new'",
            (operator_id, stamp, stamp, item_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "take", now)
            return True
        return False

    def extend(self, item_id: int, operator_id: int, now: datetime) -> bool:
        """Продлить своё взятое обсуждение: отсчёт автовозврата заново."""
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET touched_at = ?, warned_at = NULL "
            "WHERE id = ? AND status = 'taken' AND operator_id = ? AND warned_at IS NOT NULL",
            (_fmt(now), item_id, operator_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "extend", now)
            return True
        return False

    def close(self, item_id: int, operator_id: int, outcome: str, now: datetime) -> bool:
        """Закрыть можно только своё взятое обсуждение (сначала «🙋 Взять»)."""
        if outcome not in (ANSWERED, IRRELEVANT):
            raise ValueError(outcome)
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = ?, closed_at = ?, permalink = NULL, warned_at = NULL "
            "WHERE id = ? AND status = 'taken' AND operator_id = ?",
            (outcome, _fmt(now), item_id, operator_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, outcome, now)
            return True
        return False

    def release(self, item_id: int, operator_id: int, now: datetime) -> bool:
        # touched_at у свободной карточки — момент, с которого она снова ждёт
        # оператора (порог «зависшей» очереди считается от него).
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET status = 'new', operator_id = NULL, taken_at = NULL, touched_at = ?, "
            "warned_at = NULL, alerted_at = NULL WHERE id = ? AND status = 'taken' AND operator_id = ?",
            (_fmt(now), item_id, operator_id),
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
        if all_operators and set(all_operators) <= self.skipped_by(item_id):
            done = self._conn.execute(
                "UPDATE thr_opq_items SET status = 'skipped', closed_at = ?, permalink = NULL "
                "WHERE id = ? AND status = 'new'", (_fmt(now), item_id),
            )
            self._conn.commit()
            if done.rowcount == 1:
                self._log(item_id, None, "skipped_all", now)
        return True

    # ---- сроки ----

    def due_warnings(self, now: datetime, timeout: timedelta, warn_before: timedelta) -> list[QueueItem]:
        """Взятые карточки, до автовозврата которых осталось ≤ warn_before,
        а предупреждение ещё не отправлено."""
        cutoff = _fmt(now - (timeout - warn_before))
        rows = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE status = 'taken' AND warned_at IS NULL "
            "AND COALESCE(touched_at, taken_at) < ? ORDER BY id", (cutoff,),
        ).fetchall()
        return [_item(r) for r in rows]

    def mark_warned(self, item_id: int, operator_id: int, now: datetime) -> bool:
        cur = self._conn.execute(
            "UPDATE thr_opq_items SET warned_at = ? WHERE id = ? AND status = 'taken' AND operator_id = ? "
            "AND warned_at IS NULL", (_fmt(now), item_id, operator_id),
        )
        self._conn.commit()
        if cur.rowcount == 1:
            self._log(item_id, operator_id, "warn", now)
            return True
        return False

    def auto_return(self, now: datetime, timeout: timedelta) -> list[tuple[int, int]]:
        """[(id, оператор)] — взятые и не закрытые дольше timeout (с учётом
        продлений) возвращены в очередь."""
        rows = self._conn.execute(
            "SELECT id, operator_id FROM thr_opq_items WHERE status = 'taken' "
            "AND COALESCE(touched_at, taken_at) < ?",
            (_fmt(now - timeout),),
        ).fetchall()
        returned = []
        for item_id, operator_id in rows:
            cur = self._conn.execute(
                "UPDATE thr_opq_items SET status = 'new', operator_id = NULL, taken_at = NULL, touched_at = ?, "
                "warned_at = NULL, alerted_at = NULL WHERE id = ? AND status = 'taken' AND operator_id = ?",
                (_fmt(now), item_id, operator_id),
            )
            if cur.rowcount == 1:
                self._log(item_id, operator_id, "auto_return", now, commit=False)
                returned.append((int(item_id), int(operator_id)))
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

    def stale_new(self, now: datetime, older_than: timedelta) -> list[QueueItem]:
        """Свободные карточки, ждущие оператора дольше older_than, о которых
        администраторам ещё не сообщали."""
        rows = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE status = 'new' AND alerted_at IS NULL "
            "AND COALESCE(touched_at, created_at) < ? ORDER BY id LIMIT 50", (_fmt(now - older_than),),
        ).fetchall()
        return [_item(r) for r in rows]

    def stale_count(self, now: datetime, older_than: timedelta) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM thr_opq_items WHERE status = 'new' AND COALESCE(touched_at, created_at) < ?",
            (_fmt(now - older_than),),
        ).fetchone()[0])

    def heartbeat(self, now: datetime) -> None:
        self.set_meta("dispatcher_at", _fmt(now))

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO thr_opq_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)),
        )
        self._conn.commit()

    def meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM thr_opq_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    # ---- уведомления пользовательского аккаунта (delivery: user_account) ----

    def open_new(self, *, limit: int = 200) -> list[QueueItem]:
        rows = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM thr_opq_items WHERE status = 'new' ORDER BY id LIMIT ?", (int(limit),),
        ).fetchall()
        return [_item(r) for r in rows]

    def feed_round(self, item_id: int) -> int:
        """1 — новое обсуждение; +1 за каждый возврат в очередь."""
        returns = self._conn.execute(
            "SELECT COUNT(*) FROM thr_opq_log WHERE item_id = ? AND action IN ('return', 'auto_return')", (item_id,),
        ).fetchone()[0]
        return 1 + int(returns)

    def last_returned_by(self, item_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT operator_id FROM thr_opq_log WHERE item_id = ? AND action IN ('return', 'auto_return') "
            "ORDER BY id DESC LIMIT 1", (item_id,),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def feed_sent(self, item_id: int, feed_round: int) -> set[int]:
        return {int(r[0]) for r in self._conn.execute(
            "SELECT operator_id FROM thr_opq_feed WHERE item_id = ? AND feed_round = ?", (item_id, feed_round),
        )}

    def record_feed(self, item_id: int, operator_id: int, feed_round: int, message_id: int | None,
                    now: datetime) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO thr_opq_feed (item_id, operator_id, feed_round, message_id, sent_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (item_id, operator_id, feed_round, None if message_id is None else int(message_id), _fmt(now)),
        )
        self._conn.commit()

    def heartbeat_at(self) -> datetime | None:
        return _parse(self.meta("dispatcher_at"))

    def mark_alerted(self, item_ids: list[int], now: datetime) -> None:
        for item_id in item_ids:
            self._conn.execute("UPDATE thr_opq_items SET alerted_at = ? WHERE id = ?", (_fmt(now), item_id))
        self._conn.commit()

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
            for table in ("thr_opq_cards", "thr_opq_skips", "thr_opq_log", "thr_opq_views", "thr_opq_feed"):
                self._conn.execute(f"DELETE FROM {table} WHERE item_id = ?", (item_id,))
            self._conn.execute("DELETE FROM thr_opq_items WHERE id = ?", (item_id,))
        self._conn.execute("DELETE FROM thr_opq_log WHERE item_id = 0 AND at < ?", (cutoff,))
        self._conn.execute(
            "DELETE FROM thr_opq_views WHERE item_id IN (SELECT id FROM thr_opq_items WHERE status NOT IN ('new', 'taken'))",
        )
        self._conn.commit()
        return len(ids)

    # ---- статистика сотрудников ----

    def stats(self, start: datetime, end: datetime, operators: tuple[tuple[int, str], ...],
              *, source: str | None = None) -> QueueStats:
        """source — только обсуждения этого источника (None — все)."""
        lo, hi = _fmt(start), _fmt(end)
        sql = ("SELECT item_id, operator_id, action, at FROM thr_opq_log WHERE at >= ? AND at < ? AND item_id > 0")
        args: list = [lo, hi]
        if source is not None:
            sql += " AND item_id IN (SELECT id FROM thr_opq_items WHERE source = ?)"
            args.append(source)
        log = self._conn.execute(sql + " ORDER BY id", args).fetchall()
        by_op: dict[int, OperatorStats] = {uid: OperatorStats(uid, label) for uid, label in operators}
        field_for = {"take": "taken", ANSWERED: "answered", IRRELEVANT: "irrelevant", "skip": "skipped",
                     "return": "returned", "auto_return": "auto_returned"}
        totals = {"queued": 0, ANSWERED: 0, IRRELEVANT: 0, "skipped_all": 0, "expire": 0, "take": 0, "skip": 0,
                  "return": 0, "auto_return": 0}
        take_minutes: dict[int, list[float]] = {}
        close_minutes: dict[int, list[float]] = {}
        all_take: list[float] = []
        detect: list[float] = []
        taken_at: dict[int, datetime] = {}
        for item_id, operator_id, action, at in log:
            if action in totals:
                totals[action] += 1
            item = self._conn.execute(
                "SELECT created_at, posted_at FROM thr_opq_items WHERE id = ?", (item_id,),
            ).fetchone()
            at_dt = _parse(at)
            if action == "queued" and item is not None:
                detect.append(max(0.0, (_parse(item[0]) - _parse(item[1])).total_seconds() / 60))
            if operator_id is None:
                continue
            st = by_op.setdefault(int(operator_id), OperatorStats(int(operator_id), f"id {operator_id}"))
            name = field_for.get(action)
            if name:
                setattr(st, name, getattr(st, name) + 1)
            if item is None:
                continue
            if action == "take":
                minutes = (at_dt - _parse(item[0])).total_seconds() / 60
                take_minutes.setdefault(st.operator_id, []).append(minutes)
                all_take.append(minutes)
                taken_at[int(item_id)] = at_dt
            elif action in (ANSWERED, IRRELEVANT):
                started = taken_at.get(int(item_id)) or self._take_time(int(item_id), at)
                if started is not None:
                    close_minutes.setdefault(st.operator_id, []).append((at_dt - started).total_seconds() / 60)
        for uid, st in by_op.items():
            if take_minutes.get(uid):
                st.minutes_to_take = round(median(take_minutes[uid]), 1)
            if close_minutes.get(uid):
                st.minutes_to_close = round(median(close_minutes[uid]), 1)
        open_now = self.count_items((NEW,), source=source)
        taken_now = self.count_items((TAKEN,), source=source)
        return QueueStats(
            created=totals["queued"], answered=totals[ANSWERED], irrelevant=totals[IRRELEVANT],
            skipped_all=totals["skipped_all"], expired=totals["expire"], open_now=open_now,
            taken_now=taken_now, minutes_to_take=round(median(all_take), 1) if all_take else None,
            operators=list(by_op.values()), taken=totals["take"], skips=totals["skip"],
            returned=totals["return"] + totals["auto_return"],
            minutes_to_take_mean=round(mean(all_take), 1) if all_take else None,
            detect_minutes_median=round(median(detect), 1) if detect else None,
            detect_minutes_p90=_p90(detect),
        )

    def _take_time(self, item_id: int, before: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT at FROM thr_opq_log WHERE item_id = ? AND action = 'take' AND at <= ? ORDER BY id DESC LIMIT 1",
            (item_id, before),
        ).fetchone()
        return _parse(row[0]) if row else None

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
        closed_at=_parse(row[9]), permalink=row[10], touched_at=_parse(row[11]), warned_at=_parse(row[12]),
        source=row[13] or SOURCE_THREADS,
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
ACTION_EXTEND = "e"
ACTION_VIEW = "v"
_ACTIONS = (ACTION_TAKE, ACTION_SKIP, ACTION_ANSWERED, ACTION_IRRELEVANT, ACTION_RETURN, ACTION_EXTEND, ACTION_VIEW)
_PREFIX = "thq_"
TEST_PREFIX = "thd_"      # демонстрационный режим: отдельная база, отдельные кнопки
_CB_RE = re.compile(r"^th([qd])_([tsaxrev])_(\d{1,12})$")

Rows = list[list[tuple[str, bytes | str]]]


def callback(action: str, item_id: int, *, test: bool = False) -> bytes:
    if action not in _ACTIONS:
        raise ValueError(action)
    return f"{TEST_PREFIX if test else _PREFIX}{action}_{int(item_id)}".encode("ascii")


def is_queue_callback(data: bytes | None, *, test: bool = False) -> bool:
    return bool(data) and data.startswith((TEST_PREFIX if test else _PREFIX).encode("ascii"))


def parse_callback(data: bytes | None, *, test: bool = False) -> tuple[str, int] | None:
    """Только своё пространство: рабочий диспетчер не принимает тестовые
    кнопки, и наоборот."""
    try:
        match = _CB_RE.match((data or b"").decode("ascii"))
    except UnicodeDecodeError:
        return None
    if not match or (match.group(1) == "d") != test:
        return None
    return match.group(2), int(match.group(3))


# Ссылка на карточку в админ-боте: https://t.me/<бот>?start=thq_v_<id>
# (в демо — thd_v_<id>). Нажатие присылает боту «/start thq_v_<id>»; бот
# проверяет Telegram id, роль в направлении и состояние карточки.
def start_payload(item_id: int, *, test: bool = False) -> str:
    return callback(ACTION_VIEW, item_id, test=test).decode("ascii")


def parse_start_payload(payload: str | None, *, test: bool = False) -> int | None:
    if not payload or len(payload) > 64:
        return None
    parsed = parse_callback(payload.strip().encode("ascii", "ignore"), test=test)
    if parsed is None or parsed[0] != ACTION_VIEW:
        return None
    return parsed[1]


def deep_link(bot_username: str, item_id: int, *, test: bool = False) -> str:
    return f"https://t.me/{bot_username.lstrip('@')}?start={start_payload(item_id, test=test)}"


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


def duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} мин"
    hours, rest = divmod(minutes, 60)
    return f"{hours} ч {rest} мин" if rest else f"{hours} ч"


RULES = ("✍️ Ответьте вручную, публично от {account}. Только справка: нужен рецепт, врач, лицензированные "
         "аптеки. Не предлагайте найти/привезти/продать препарат, не пишите в личные сообщения.")


def _title(cfg: OperatorQueueConfig, text: str) -> str:
    head = f"{cfg.card_title} | {text}" if cfg.card_title else text
    return f"{TEST_MARK} · {head}" if cfg.test_mode else head


def render_card(item: QueueItem, viewer_id: int, cfg: OperatorQueueConfig, now: datetime,
                *, skipped_by_viewer: bool = False, back: Rows | None = None) -> tuple[str, Rows]:
    """Текст и кнопки карточки для конкретного оператора.

    Ссылка на публикацию — только у взявшего карточку оператора."""
    test = cfg.test_mode
    label = cfg.operator_label(item.operator_id) if item.operator_id is not None else None
    who = label or "оператор"
    mine = item.operator_id == viewer_id
    status = None
    if item.status == NEW:
        status = "⏭ вы пропустили" if skipped_by_viewer else None
    elif item.status == TAKEN:
        status = "🙋 В работе у вас" if mine else f"🔒 В работе: {who}"
    elif item.status in (ANSWERED, IRRELEVANT):
        status = f"{STATUS_LABELS[item.status]} ({who})"
    elif item.status == EXPIRED:
        status = STATUS_LABELS[EXPIRED] + ", ссылка удалена"
    else:
        status = STATUS_LABELS.get(item.status, item.status)
    head = f"Новое обсуждение {item.number}" if item.status == NEW else f"Обсуждение {item.number}"
    lines = [
        _title(cfg, head),
        "",
        SOURCE_LINES.get(item.source, f"Источник — {item.source}"),
        f"📍 {GEO_LABELS.get(item.geo, item.geo)}",
        f"🕐 {ago(item.posted_at, now)}",
    ]
    if status:
        lines.append(f"📋 Статус — {status}")
    rows: Rows = []
    if item.status == NEW:
        rows = [[("🙋 Взять в работу", callback(ACTION_TAKE, item.id, test=test))]]
        if not skipped_by_viewer:
            rows.append([("⏭ Пропустить", callback(ACTION_SKIP, item.id, test=test))])
    elif item.status == TAKEN and mine:
        account = cfg.reply_account or "аккаунта бренда"
        lines += ["", RULES.format(account=account)]
        due = item.return_at(timedelta(minutes=cfg.take_timeout_minutes))
        expires = item.created_at + timedelta(hours=cfg.link_ttl_hours)
        if due is not None and expires < due:
            lines.append(f"⏳ Без отметки карточка закроется через {duration(expires - now)}: "
                         "истекает срок актуальности обсуждения.")
        elif due is not None:
            lines.append(f"⏳ Без отметки вернётся в очередь через {duration(due - now)}.")
        if item.permalink:
            rows.append([("🔗 Открыть публикацию", item.permalink)])
        rows += [
            [("✅ Обработано", callback(ACTION_ANSWERED, item.id, test=test))],
            [("↩️ Вернуть в очередь", callback(ACTION_RETURN, item.id, test=test))],
            [("❌ Неактуально", callback(ACTION_IRRELEVANT, item.id, test=test))],
        ]
        if item.warned_at is not None:
            rows.append([(f"⏳ Продлить на {duration(timedelta(minutes=cfg.take_timeout_minutes))}",
                          callback(ACTION_EXTEND, item.id, test=test))])
    if back:
        rows += back
    return "\n".join(lines), rows


def render_warning(item: QueueItem, cfg: OperatorQueueConfig, now: datetime) -> tuple[str, Rows]:
    test = cfg.test_mode
    due = item.return_at(timedelta(minutes=cfg.take_timeout_minutes)) or now
    text = (f"{TEST_MARK + ' · ' if test else ''}⏳ {item.number}: через {duration(due - now)} обсуждение "
            "вернётся в очередь.\nОтвет уже дан — отметьте «Обработано». Нужно ещё время — продлите.")
    rows: Rows = [
        [(f"⏳ Продлить на {duration(timedelta(minutes=cfg.take_timeout_minutes))}",
          callback(ACTION_EXTEND, item.id, test=test))],
        [("✅ Обработано", callback(ACTION_ANSWERED, item.id, test=test))],
        [("↩️ Вернуть в очередь", callback(ACTION_RETURN, item.id, test=test))],
        [("❌ Неактуально", callback(ACTION_IRRELEVANT, item.id, test=test))],
    ]
    return text, rows


FEED_LINK_LABEL = "🔗 Открыть карточку"
FEED_RETURNED = "↩️ Снова свободно: вернулось в очередь"


def render_feed(item: QueueItem, cfg: OperatorQueueConfig, now: datetime, *, bot_username: str,
                feed_round: int = 1) -> str:
    """Первичное уведомление пользовательского аккаунта ai-lead-radar (HTML).

    Только номер, источник, география и давность: ни текста публикации, ни
    препарата, ни ссылки на публикацию — она есть только в карточке у взявшего."""
    lines = [
        _title(cfg, f"Обсуждение {item.number}"),
        SOURCE_LINES.get(item.source, f"Источник — {item.source}"),
        f"📍 {GEO_LABELS.get(item.geo, item.geo)}",
        f"🕐 {ago(item.posted_at, now)}",
    ]
    if feed_round > 1:
        lines.append(FEED_RETURNED)
    url = deep_link(bot_username, item.id, test=cfg.test_mode)
    body = "\n".join(html.escape(line, quote=False) for line in lines)
    return f'{body}\n\n<a href="{html.escape(url)}">{FEED_LINK_LABEL}</a>'


# ---------------- диспетчер (процесс админ-бота) ----------------

SendCard = Callable[[int, str, Rows], Awaitable[int]]
EditCard = Callable[[int, int, str, Rows], Awaitable[None]]

DENIED = "⛔ Очередь обсуждений доступна только операторам."
STALE = "Кнопка устарела."
LINK_STALE = "Ссылка устарела."
NOT_FOUND = "Карточка не найдена: срок её хранения истёк."
REOPENED = "↪️ {number}: карточка открыта заново — актуальная ниже."
# thr_opq_meta: режим доставки работающего диспетчера (админ-бот) и
# получатели ленты с ролью (процесс reader/main.py) — для сверки режимов и
# «пропущено всеми» в режиме user_account.
META_DISPATCHER_DELIVERY = "dispatcher_delivery"
META_FEED_RECIPIENTS = "feed_recipients"
MOVED = "↩️ {number} вернулось в очередь — актуальная карточка ниже."
UNREACHABLE = ("⚠️ {label}: карточки обсуждений не доставляются. Пусть откроет бота и нажмёт /start "
               "(или разблокирует его).")
# Повторная попытка доставки недоступному сотруднику: 5, 10, 20, 40, 60 мин.
_BACKOFF_MINUTES = (5, 10, 20, 40, 60)


class OperatorQueueDispatcher:
    def __init__(self, store: OperatorQueueStore, cfg: OperatorQueueConfig, send: SendCard, edit: EditCard,
                 *, clock: Callable[[], datetime] | None = None, per_check: int = 20,
                 back_row: list[tuple[str, bytes]] | None = None):
        self._store = store
        self._cfg = cfg
        self._send = send
        self._edit = edit
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._per_check = per_check
        self._back = [back_row] if back_row else None
        self._lock = asyncio.Lock()
        self._test = cfg.test_mode
        # Недоступные сотрудники (не нажали /start, заблокировали бота):
        # operator_id → (следующая попытка, число неудач). В памяти процесса.
        self._backoff: dict[int, tuple[datetime, int]] = {}
        self.last_check_at: datetime | None = None
        self.last_error: str | None = None
        # delivery: user_account — первичное уведомление шлёт пользовательский
        # аккаунт ai-lead-radar (lead_feed.py), бот только показывает карточку
        # по ссылке и обновляет уже открытые.
        self._feed_mode = cfg.delivery == DELIVERY_USER_ACCOUNT
        self._published_delivery: str | None = None

    @property
    def store(self) -> OperatorQueueStore:
        return self._store

    @property
    def feed_mode(self) -> bool:
        return self._feed_mode

    def is_operator(self, user_id: int) -> bool:
        return user_id in self._cfg.operator_ids()

    def _active(self) -> tuple[int, ...]:
        return self._store.active_operators(self._cfg.operator_ids())

    def _admins(self) -> tuple[int, ...]:
        admins = tuple(uid for uid in self._cfg.operator_ids() if self._cfg.role(uid) == ROLE_ADMIN)
        return admins or self._cfg.operator_ids()

    def _skip_scope(self) -> tuple[int, ...]:
        """Кто должен пропустить карточку, чтобы она закрылась «пропущено
        всеми». В режиме user_account — те, кому её реально присылает лента
        (получатели с ролью, опубликованные процессом reader), а не все
        участники: администраторы вне LEAD_FORWARD_TO ленту не получают."""
        active = self._active()
        if self._feed_mode:
            raw = self._store.meta(META_FEED_RECIPIENTS) or ""
            published = {int(x) for x in raw.split(",") if x.strip().isdigit()}
            scope = tuple(uid for uid in active if uid in published)
            if scope:
                return scope
        return active or self._cfg.operator_ids()

    def _note(self, text: str) -> str:
        """Служебные сообщения демо-режима тоже помечены «🧪 ТЕСТ»."""
        return f"{TEST_MARK} · {text}" if self._test else text

    async def _safe_edit(self, operator_id: int, message_id: int, text: str, rows: Rows, item_id: int) -> None:
        try:
            await self._edit(operator_id, message_id, text, rows)
        except Exception as exc:  # noqa: BLE001 — удалённое сообщение / «не изменилось» не мешают остальным
            logger.info("очередь операторов: карточка №%s не обновлена (%s)", item_id, type(exc).__name__)

    async def _safe_send(self, operator_id: int, text: str, rows: Rows) -> int | None:
        try:
            return int(await self._send(operator_id, text, rows))
        except Exception as exc:  # noqa: BLE001 — оператор не открыл бота / сеть
            logger.warning("очередь операторов: сообщение сотруднику не доставлено (%s)", type(exc).__name__)
            return None

    def _reachable(self, operator_id: int, now: datetime) -> bool:
        state = self._backoff.get(operator_id)
        return state is None or state[0] <= now

    async def _delivery_failed(self, operator_id: int, now: datetime) -> None:
        _until, failures = self._backoff.get(operator_id, (now, 0))
        failures += 1
        delay = _BACKOFF_MINUTES[min(failures, len(_BACKOFF_MINUTES)) - 1]
        self._backoff[operator_id] = (now + timedelta(minutes=delay), failures)
        if failures == 1:
            label = self._cfg.operator_label(operator_id) or f"id {operator_id}"
            for admin_id in self._admins():
                if admin_id != operator_id and self._reachable(admin_id, now):
                    await self._safe_send(admin_id, self._note(UNREACHABLE.format(label=label)), [])

    async def _refresh_views(self, item: QueueItem, now: datetime, skipped: set[int],
                             skip_message: tuple[int, int] | None) -> None:
        for operator_id, message_id in self._store.views(item.id):
            if (operator_id, message_id) == skip_message:
                continue
            text, rows = render_card(item, operator_id, self._cfg, now,
                                     skipped_by_viewer=operator_id in skipped, back=self._back)
            await self._safe_edit(operator_id, message_id, text, rows, item.id)
        if item.status in CLOSED_STATUSES:
            self._store.drop_views(item.id)

    async def refresh(self, item_id: int, *, skip_message: tuple[int, int] | None = None) -> None:
        """Обновить все сообщения с этой карточкой: основные копии и
        открытые из списков (skip_message — нажатое, его правит вызывающий)."""
        item = self._store.get(item_id)
        if item is None:
            return
        now = self._clock()
        skipped = self._store.skipped_by(item_id)
        for operator_id, message_id in self._store.cards(item_id):
            if (operator_id, message_id) == skip_message:
                continue
            text, rows = render_card(item, operator_id, self._cfg, now, skipped_by_viewer=operator_id in skipped)
            await self._safe_edit(operator_id, message_id, text, rows, item_id)
        await self._refresh_views(item, now, skipped, skip_message)

    async def _repost(self, item_id: int, *, except_id: int | None,
                      skip_message: tuple[int, int] | None = None) -> None:
        """Карточка снова свободна: старые копии у остальных активных
        операторов заменяются пометкой, а свежая карточка приходит вниз чата
        (иначе возврат легко не заметить). У пропустивших и у выключивших
        уведомления — только правка старой копии."""
        item = self._store.get(item_id)
        if item is None or item.status != NEW or self._feed_mode:
            # В режиме user_account о возврате сообщает пользовательский
            # аккаунт; здесь — только правка открытых копий.
            await self.refresh(item_id, skip_message=skip_message)
            return
        now = self._clock()
        skipped = self._store.skipped_by(item_id)
        active = set(self._active())
        for operator_id, message_id in self._store.cards(item_id):
            if (operator_id, message_id) == skip_message:
                continue
            text, rows = render_card(item, operator_id, self._cfg, now, skipped_by_viewer=operator_id in skipped)
            if (operator_id == except_id or operator_id in skipped or operator_id not in active
                    or not self._reachable(operator_id, now)):
                await self._safe_edit(operator_id, message_id, text, rows, item_id)
                continue
            # Сначала новая карточка, потом пометка на старой: если отправка
            # не удалась, старая копия остаётся рабочей карточкой.
            new_id = await self._safe_send(operator_id, text, rows)
            if new_id is None:
                await self._delivery_failed(operator_id, now)
                await self._safe_edit(operator_id, message_id, text, rows, item_id)
                continue
            self._store.record_card(item_id, operator_id, new_id, now)
            await self._safe_edit(operator_id, message_id, self._note(MOVED.format(number=item.number)), [], item_id)
        await self._refresh_views(item, now, skipped, skip_message)

    async def check_once(self) -> int:
        async with self._lock:
            now = self._clock()
            cfg = self._cfg
            timeout = timedelta(minutes=cfg.take_timeout_minutes)
            expired = self._store.expire(now, timedelta(hours=cfg.link_ttl_hours))
            for item_id in expired:
                await self.refresh(item_id)
            if cfg.warn_before_minutes:
                for item in self._store.due_warnings(now, timeout, timedelta(minutes=cfg.warn_before_minutes)):
                    if item.operator_id is None or not self._store.mark_warned(item.id, item.operator_id, now):
                        continue
                    text, rows = render_warning(item, cfg, now)
                    await self._safe_send(item.operator_id, text, rows)
                    await self.refresh(item.id)
            for item_id, operator_id in self._store.auto_return(now, timeout):
                number = card_number(item_id)
                await self._safe_send(
                    operator_id,
                    self._note(f"⌛ {number} возвращено в очередь: результат не отмечен за {duration(timeout)}."), [],
                )
                await self._repost(item_id, except_id=operator_id)
            self._store.purge_closed_links()
            self._store.purge_old(now, timedelta(days=cfg.stats_retention_days))
            sent = 0
            reachable = tuple(o for o in self._active() if self._reachable(o, now))
            failed: set[int] = set()
            # Режим user_account: первичных карточек бот не рассылает (их
            # заменяет сообщение пользовательского аккаунта со ссылкой).
            pending = [] if self._feed_mode else self._store.to_deliver(reachable, limit=self._per_check)
            for item, operator_id in pending:
                if operator_id in failed:
                    continue
                text, rows = render_card(item, operator_id, cfg, now)
                message_id = await self._safe_send(operator_id, text, rows)
                if message_id is None:
                    failed.add(operator_id)
                    await self._delivery_failed(operator_id, now)
                    continue
                self._backoff.pop(operator_id, None)
                self._store.record_card(item.id, operator_id, message_id, now)
                sent += 1
            if cfg.backlog_alert_minutes:
                stale = self._store.stale_new(now, timedelta(minutes=cfg.backlog_alert_minutes))
                if stale:
                    numbers = ", ".join(i.number for i in stale[:10]) + (" …" if len(stale) > 10 else "")
                    text = self._note(f"⚠️ Ждут оператора дольше "
                                      f"{duration(timedelta(minutes=cfg.backlog_alert_minutes))}: "
                                      f"{len(stale)} — {numbers}")
                    for admin_id in self._admins():
                        await self._safe_send(admin_id, text, self._back or [])
                    self._store.mark_alerted([i.id for i in stale], now)
            self._store.heartbeat(now)
            if self._published_delivery != cfg.delivery:
                # Лента сверяет режим: если админ-бот сам рассылает карточки
                # (bot), уведомления пользовательского аккаунта не нужны.
                self._store.set_meta(META_DISPATCHER_DELIVERY, cfg.delivery)
                self._published_delivery = cfg.delivery
            self.last_check_at = now
            return sent

    async def handle_callback(self, data: bytes | None, user_id: int, *, message_id: int | None = None) -> ActionResult:
        parsed = parse_callback(data, test=self._test)
        if parsed is None:
            return ActionResult(False, STALE)
        if not self.is_operator(user_id):
            return ActionResult(False, DENIED)
        action, item_id = parsed
        reposted = False
        async with self._lock:
            now = self._clock()
            item = self._store.get(item_id)
            if item is None:
                return ActionResult(False, STALE)
            number = item.number
            if action == ACTION_VIEW:
                result = ActionResult(True, "")
            elif action == ACTION_TAKE:
                ok = self._store.claim(item_id, user_id, now)
                result = (ActionResult(True, f"🙋 {number} — в работе у вас. Откройте публикацию по кнопке.", True)
                          if ok else self._busy(item_id, user_id))
            elif action in (ACTION_ANSWERED, ACTION_IRRELEVANT):
                outcome = ANSWERED if action == ACTION_ANSWERED else IRRELEVANT
                ok = self._store.close(item_id, user_id, outcome, now)
                done = "✅ Отмечено: обработано." if outcome == ANSWERED else "❌ Отмечено: неактуально."
                result = ActionResult(True, f"{number}: {done}", True) if ok else self._busy(item_id, user_id)
            elif action == ACTION_SKIP:
                ok = self._store.skip(item_id, user_id, now, all_operators=self._skip_scope())
                result = ActionResult(True, f"⏭ {number} пропущено.", True) if ok else self._busy(item_id, user_id)
            elif action == ACTION_EXTEND:
                ok = self._store.extend(item_id, user_id, now)
                result = (ActionResult(True, f"⏳ {number}: продлено на "
                                             f"{duration(timedelta(minutes=self._cfg.take_timeout_minutes))}.", True)
                          if ok else self._busy(item_id, user_id))
            else:  # ACTION_RETURN
                ok = self._store.release(item_id, user_id, now)
                result = (ActionResult(True, f"↩️ {number} возвращено в очередь.", True)
                          if ok else self._busy(item_id, user_id))
                reposted = ok
            pressed_view = message_id is not None and message_id != self._store.card_message(item_id, user_id)
            if pressed_view:
                # Карточка из списка / предупреждение: запомнить сообщение,
                # чтобы при смене статуса обновлялось и оно (ссылка не
                # должна остаться в чате после закрытия карточки).
                self._store.record_view(item_id, user_id, message_id, now)
            skip = (user_id, message_id) if pressed_view else None
            if result.changed:
                if reposted:
                    await self._repost(item_id, except_id=user_id, skip_message=skip)
                else:
                    await self.refresh(item_id, skip_message=skip)
            if pressed_view:
                # Само нажатое сообщение правит вызывающий (handlers.py).
                fresh = self._store.get(item_id)
                if fresh is not None:
                    text, rows = render_card(fresh, user_id, self._cfg, self._clock(),
                                             skipped_by_viewer=user_id in self._store.skipped_by(item_id),
                                             back=self._back)
                    result = ActionResult(result.ok, result.toast, result.changed, text, rows)
        return result

    async def open_card(self, payload: str | None, user_id: int) -> ActionResult:
        """Переход по ссылке «🔗 Открыть карточку» (/start thq_v_<id>).

        Проверки: Telegram id из события (не из ссылки), роль сотрудника в
        направлении очереди, существование карточки; вид — по её текущему
        состоянию (свободна / в работе у вас / у другого / закрыта). Открытая
        карточка запоминается и обновляется при смене статуса; у сотрудника
        одна живая копия — прежняя, открытая по ссылке или из списка,
        заменяется пометкой «актуальная ниже»."""
        item_id = parse_start_payload(payload, test=self._test)
        if item_id is None:
            return ActionResult(False, LINK_STALE)
        if not self.is_operator(user_id):
            return ActionResult(False, DENIED)
        async with self._lock:
            item = self._store.get(item_id)
            if item is None:
                return ActionResult(False, NOT_FOUND)
            now = self._clock()
            text, rows = render_card(item, user_id, self._cfg, now,
                                     skipped_by_viewer=user_id in self._store.skipped_by(item_id), back=self._back)
            message_id = await self._safe_send(user_id, text, rows)
            if message_id is None:
                return ActionResult(False, "Не удалось показать карточку, попробуйте ещё раз.")
            self._backoff.pop(user_id, None)
            for old_id in self._store.views_of(item_id, user_id):
                await self._safe_edit(user_id, old_id, self._note(REOPENED.format(number=item.number)), [], item_id)
            self._store.drop_views_of(item_id, user_id)
            self._store.record_view(item_id, user_id, message_id, now)
            return ActionResult(True, "", False, text, rows)

    def _busy(self, item_id: int, user_id: int) -> ActionResult:
        item = self._store.get(item_id)
        if item is None:
            return ActionResult(False, STALE)
        if item.status == TAKEN and item.operator_id == user_id:
            return ActionResult(False, f"🙋 {item.number} уже в работе у вас.")
        if item.status == TAKEN and item.operator_id != user_id:
            who = self._cfg.operator_label(item.operator_id) or "другой оператор"
            return ActionResult(False, f"🔒 {item.number} уже в работе: {who}.")
        if item.status == NEW:
            return ActionResult(False, f"{item.number} свободно — сначала «🙋 Взять в работу».")
        if item.status in CLOSED_STATUSES:
            return ActionResult(False, f"{item.number} уже закрыто.")
        return ActionResult(False, STALE)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check_once()
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 — БД занята — попробуем в следующий раз
                self.last_error = type(exc).__name__
                logger.warning("очередь операторов: проверка не удалась (%s)", type(exc).__name__)
            await asyncio.sleep(self._cfg.poll_seconds)


def _minutes(value: float | None) -> str:
    return "—" if value is None else f"{value:g} мин"


def format_staff_stats(stats: QueueStats, period_label: str) -> str:
    lines = [
        f"🙋 Работа операторов — {period_label}",
        f"Поставлено в очередь: {stats.created}",
        f"Взято в работу: {stats.taken} · обработано: {stats.processed} "
        f"(✅ ответ {stats.answered}, ❌ неактуально {stats.irrelevant})",
        f"Пропусков: {stats.skips} · пропущено всеми: {stats.skipped_all} · возвратов: {stats.returned} · "
        f"истекло без ответа: {stats.expired}",
        f"Сейчас: ждут оператора {stats.open_now}, в работе {stats.taken_now}",
        f"Время реакции (от появления до взятия): среднее {_minutes(stats.minutes_to_take_mean)}, "
        f"медиана {_minutes(stats.minutes_to_take)}",
    ]
    if stats.detect_minutes_median is not None:
        lines.append(f"Задержка обнаружения (от публикации до карточки): медиана "
                     f"{_minutes(stats.detect_minutes_median)}, 90% — до {_minutes(stats.detect_minutes_p90)}")
    lines.append("")
    lines.append("Сотрудники:")
    if not stats.operators:
        lines.append("— операторы не назначены")
    for st in stats.operators:
        part = (f"• {st.label}: взято {st.taken}, ответов {st.answered}, неактуально {st.irrelevant}, "
                f"пропусков {st.skipped}")
        if st.returned or st.auto_returned:
            part += f", возвратов {st.returned + st.auto_returned}"
        if st.efficiency is not None:
            part += f"; результат по {st.efficiency:.0%} взятых"
        if st.minutes_to_take is not None:
            part += f"; до взятия ~{st.minutes_to_take:g} мин"
        if st.minutes_to_close is not None:
            part += f", до отметки ~{st.minutes_to_close:g} мин"
        lines.append(part)
    return "\n".join(lines)
