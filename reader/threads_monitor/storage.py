"""SQLite-хранилище Threads-монитора (data/threads_monitor.db).

Отдельная БД, не users.db: обезличенная аналитика физически отделена от
данных ботов, где есть Telegram-пользователи.

Что хранится о публикации (thr_events): день и час публикации по
Asia/Tbilisi, категория, тип спроса, релевантность, класс географии,
язык, этап классификации, ключ поискового запроса, флаг «в основной
статистике»; препараты — в thr_event_products.

Что НЕ хранится нигде: текст, id публикации, ссылка, username/имя/id
автора, контакты, диагнозы. Дедупликация — по HMAC-отпечатку id и
SimHash текста (dedup.py) с ограниченным сроком жизни.

Добровольные заявки клиентов (thr_intake) — отдельная таблица без
связи с мониторингом (нет общих ключей).

Стиль — как у остальных репозиториев проекта: WAL, additive
CREATE TABLE IF NOT EXISTS, время — ISO-строка UTC.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from reader.threads_monitor.classifier import ClassificationResult
from reader.threads_monitor.dedup import hamming

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS thr_events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        direction     TEXT NOT NULL,
        day           TEXT NOT NULL,
        hour          INTEGER NOT NULL,
        category      TEXT NOT NULL,
        demand_type   TEXT,
        relevance     INTEGER NOT NULL,
        geo           TEXT NOT NULL,
        geo_confidence INTEGER NOT NULL,
        language      TEXT NOT NULL,
        stage         TEXT NOT NULL,
        counted       INTEGER NOT NULL,
        query_key     TEXT,
        reason        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_thr_events_dir_day ON thr_events (direction, day)",
    """
    CREATE TABLE IF NOT EXISTS thr_event_products (
        event_id INTEGER NOT NULL REFERENCES thr_events(id) ON DELETE CASCADE,
        product  TEXT NOT NULL,
        PRIMARY KEY (event_id, product)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_unknown_terms (
        direction   TEXT NOT NULL,
        term_key    TEXT NOT NULL,          -- HMAC(соль, слово)
        term        TEXT,                   -- NULL, пока слово не встретилось в reveal_at публикациях
        occurrences INTEGER NOT NULL DEFAULT 0,
        first_day   TEXT NOT NULL,
        last_day    TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'new',
        PRIMARY KEY (direction, term_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_seen_posts (
        direction  TEXT NOT NULL,
        fp         TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        PRIMARY KEY (direction, fp)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_seen_texts (
        direction TEXT NOT NULL,
        simhash   INTEGER NOT NULL,
        seen_at   TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_thr_seen_texts ON thr_seen_texts (direction, seen_at)",
    """
    CREATE TABLE IF NOT EXISTS thr_counters (
        day       TEXT NOT NULL,
        direction TEXT NOT NULL,
        metric    TEXT NOT NULL,
        value     REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (day, direction, metric)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_query_state (
        query_key      TEXT PRIMARY KEY,
        query_text     TEXT NOT NULL,
        language       TEXT NOT NULL,
        directions     TEXT NOT NULL,
        last_run_at    TEXT,
        runs           INTEGER NOT NULL DEFAULT 0,
        nonempty_runs  INTEGER NOT NULL DEFAULT 0,
        results        INTEGER NOT NULL DEFAULT 0,
        relevant       INTEGER NOT NULL DEFAULT 0,
        yield_ewma     REAL NOT NULL DEFAULT 0,
        last_post_ts   INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_api_calls (
        at        TEXT NOT NULL,
        query_key TEXT,
        status    INTEGER NOT NULL,
        results   INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_thr_api_calls_at ON thr_api_calls (at)",
    """
    CREATE TABLE IF NOT EXISTS thr_state (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_direction_overrides (
        direction  TEXT PRIMARY KEY,
        enabled    INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        updated_by INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS thr_intake (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at      TEXT NOT NULL,
        direction       TEXT NOT NULL,
        request_text    TEXT NOT NULL,
        city            TEXT NOT NULL,
        contact         TEXT NOT NULL,
        consent_version TEXT NOT NULL,
        consent_at      TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'new',
        delete_after    TEXT NOT NULL
    )
    """,
)


def format_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def parse_time(value: str) -> datetime:
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class QueryState:
    query_key: str
    query_text: str
    language: str
    directions: tuple[str, ...]
    last_run_at: datetime | None
    runs: int
    nonempty_runs: int
    results: int
    relevant: int
    yield_ewma: float
    last_post_ts: int | None


@dataclass(frozen=True)
class UnknownTerm:
    direction: str
    term: str
    occurrences: int
    first_day: str
    last_day: str
    status: str


@dataclass(frozen=True)
class IntakeRequest:
    id: int
    created_at: datetime
    direction: str
    request_text: str
    city: str
    contact: str
    consent_version: str
    status: str


class ThreadsRepository:
    def __init__(self, db_path: Path | str, *, timezone_name: str = "Asia/Tbilisi"):
        path = Path(db_path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        for statement in _SCHEMA:
            self._conn.execute(statement)
        self._migrate()
        self._conn.commit()
        self.tz = ZoneInfo(timezone_name)

    def _migrate(self) -> None:
        """Колонки, добавленные после первой версии схемы (БД без них
        дополняются, данные не трогаются)."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(thr_events)")}
        if "reason" not in columns:
            self._conn.execute("ALTER TABLE thr_events ADD COLUMN reason TEXT")

    def close(self) -> None:
        self._conn.close()

    @property
    def conn(self) -> sqlite3.Connection:
        """То же соединение для thr_opq_* (operator_queue.py)."""
        return self._conn

    def local_day(self, moment: datetime) -> str:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(self.tz).date().isoformat()

    # ---------------- дедупликация ----------------

    def is_seen_post(self, direction: str, fp: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM thr_seen_posts WHERE direction = ? AND fp = ?", (direction, fp)
        ).fetchone()
        return row is not None

    def mark_seen_post(self, direction: str, fp: str, expires_at: datetime) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO thr_seen_posts (direction, fp, expires_at) VALUES (?, ?, ?)",
            (direction, fp, format_time(expires_at)),
        )
        self._conn.commit()

    def has_near_duplicate(self, direction: str, value: int, *, since: datetime, max_distance: int) -> bool:
        rows = self._conn.execute(
            "SELECT simhash FROM thr_seen_texts WHERE direction = ? AND seen_at >= ?",
            (direction, format_time(since)),
        )
        return any(hamming(value, row[0]) <= max_distance for row in rows)

    def add_text_hash(self, direction: str, value: int, at: datetime) -> None:
        self._conn.execute(
            "INSERT INTO thr_seen_texts (direction, simhash, seen_at) VALUES (?, ?, ?)",
            (direction, value, format_time(at)),
        )
        self._conn.commit()

    # ---------------- события ----------------

    def record_event(
        self, direction: str, result: ClassificationResult, *, posted_at: datetime, query_key: str | None,
    ) -> int:
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        local = posted_at.astimezone(self.tz)
        cur = self._conn.execute(
            """
            INSERT INTO thr_events (direction, day, hour, category, demand_type, relevance, geo,
                geo_confidence, language, stage, counted, query_key, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                direction, local.date().isoformat(), local.hour, result.category, result.demand_type,
                result.relevance_score, result.geo, result.geo_confidence, result.language,
                result.stage, int(result.counted), query_key, getattr(result, "reason", None),
            ),
        )
        event_id = int(cur.lastrowid)
        for product in result.products:
            self._conn.execute(
                "INSERT OR IGNORE INTO thr_event_products (event_id, product) VALUES (?, ?)",
                (event_id, product),
            )
        self._conn.commit()
        return event_id

    def add_unknown_terms(self, direction: str, terms: Iterable[tuple[str, str]], day: str, *, reveal_at: int) -> None:
        """terms — [(HMAC-ключ, слово)]. Само слово сохраняется только когда
        оно встретилось в reveal_at независимых публикациях (имя или
        случайное слово из одной публикации остаётся только хешем);
        отклонённые администратором слова больше не раскрываются."""
        for key, term in terms:
            row = self._conn.execute(
                "SELECT occurrences, term, status FROM thr_unknown_terms WHERE direction = ? AND term_key = ?",
                (direction, key),
            ).fetchone()
            occurrences = (row[0] if row else 0) + 1
            stored = row[1] if row else None
            status = row[2] if row else "new"
            if stored is None and status != "rejected" and occurrences >= reveal_at:
                stored = term
            if row is None:
                self._conn.execute(
                    "INSERT INTO thr_unknown_terms (direction, term_key, term, occurrences, first_day, last_day) "
                    "VALUES (?, ?, ?, 1, ?, ?)",
                    (direction, key, stored, day, day),
                )
            else:
                self._conn.execute(
                    "UPDATE thr_unknown_terms SET occurrences = ?, term = ?, last_day = ? "
                    "WHERE direction = ? AND term_key = ?",
                    (occurrences, stored, day, direction, key),
                )
        self._conn.commit()

    def unknown_terms(self, direction: str, *, min_occurrences: int, status: str | None = "new", limit: int = 30) -> list[UnknownTerm]:
        sql = (
            "SELECT direction, term, occurrences, first_day, last_day, status FROM thr_unknown_terms "
            "WHERE direction = ? AND occurrences >= ? AND term IS NOT NULL"
        )
        params: list = [direction, min_occurrences]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY occurrences DESC, last_day DESC LIMIT ?"
        params.append(limit)
        return [UnknownTerm(*row) for row in self._conn.execute(sql, params)]

    def set_unknown_term_status(self, direction: str, term: str, status: str) -> bool:
        if status not in ("new", "approved", "rejected"):
            raise ValueError(status)
        # Отклонённое слово забываем (остаётся только ключ — чтобы не всплывало снова).
        cur = self._conn.execute(
            "UPDATE thr_unknown_terms SET status = ?, term = CASE WHEN ? = 'rejected' THEN NULL ELSE term END "
            "WHERE direction = ? AND term = ?",
            (status, status, direction, term),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------- счётчики ----------------

    def incr(self, day: str, direction: str, metric: str, value: float = 1.0) -> None:
        self._conn.execute(
            """
            INSERT INTO thr_counters (day, direction, metric, value) VALUES (?, ?, ?, ?)
            ON CONFLICT(day, direction, metric) DO UPDATE SET value = value + excluded.value
            """,
            (day, direction, metric, value),
        )
        self._conn.commit()

    def counters(self, direction: str, start_day: str, end_day: str) -> dict[str, float]:
        rows = self._conn.execute(
            "SELECT metric, SUM(value) FROM thr_counters WHERE direction = ? AND day BETWEEN ? AND ? GROUP BY metric",
            (direction, start_day, end_day),
        )
        return {metric: float(value) for metric, value in rows}

    def counters_by_day(self, direction: str, start_day: str, end_day: str) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        rows = self._conn.execute(
            "SELECT day, metric, value FROM thr_counters WHERE direction = ? AND day BETWEEN ? AND ?",
            (direction, start_day, end_day),
        )
        for day, metric, value in rows:
            out.setdefault(day, {})[metric] = float(value)
        return out

    # ---------------- запросы и бюджет ----------------

    def upsert_query(self, key: str, text: str, language: str, directions: Iterable[str]) -> None:
        self._conn.execute(
            """
            INSERT INTO thr_query_state (query_key, query_text, language, directions) VALUES (?, ?, ?, ?)
            ON CONFLICT(query_key) DO UPDATE SET query_text = excluded.query_text,
                language = excluded.language, directions = excluded.directions
            """,
            (key, text, language, ",".join(sorted(set(directions)))),
        )
        self._conn.commit()

    def query_states(self) -> dict[str, QueryState]:
        rows = self._conn.execute(
            "SELECT query_key, query_text, language, directions, last_run_at, runs, nonempty_runs, "
            "results, relevant, yield_ewma, last_post_ts FROM thr_query_state"
        )
        out = {}
        for row in rows:
            out[row[0]] = QueryState(
                query_key=row[0], query_text=row[1], language=row[2],
                directions=tuple(d for d in row[3].split(",") if d),
                last_run_at=parse_time(row[4]) if row[4] else None, runs=row[5],
                nonempty_runs=row[6], results=row[7], relevant=row[8], yield_ewma=row[9],
                last_post_ts=row[10],
            )
        return out

    def record_query_run(
        self, key: str, *, at: datetime, results: int, relevant: int, last_post_ts: int | None, alpha: float = 0.3,
    ) -> None:
        row = self._conn.execute(
            "SELECT yield_ewma, last_post_ts FROM thr_query_state WHERE query_key = ?", (key,)
        ).fetchone()
        if row is None:
            return
        previous, prev_ts = row
        sample = relevant / results if results else 0.0
        ewma = sample if previous == 0 and results else (1 - alpha) * previous + alpha * sample
        new_ts = max(x for x in (prev_ts, last_post_ts) if x is not None) if (prev_ts or last_post_ts) else None
        self._conn.execute(
            """
            UPDATE thr_query_state SET last_run_at = ?, runs = runs + 1,
                nonempty_runs = nonempty_runs + ?, results = results + ?, relevant = relevant + ?,
                yield_ewma = ?, last_post_ts = ?
            WHERE query_key = ?
            """,
            (format_time(at), 1 if results else 0, results, relevant, ewma, new_ts, key),
        )
        self._conn.commit()

    def log_api_call(self, at: datetime, query_key: str | None, status: int, results: int) -> None:
        self._conn.execute(
            "INSERT INTO thr_api_calls (at, query_key, status, results) VALUES (?, ?, ?, ?)",
            (format_time(at), query_key, status, results),
        )
        self._conn.commit()

    def api_calls_since(self, since: datetime, *, nonempty_only: bool) -> int:
        sql = "SELECT COUNT(*) FROM thr_api_calls WHERE at >= ?"
        if nonempty_only:
            sql += " AND results > 0"
        return int(self._conn.execute(sql, (format_time(since),)).fetchone()[0])

    def last_api_call_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(at) FROM thr_api_calls").fetchone()
        return parse_time(row[0]) if row and row[0] else None

    # ---------------- состояние ----------------

    def get_state(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM thr_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str | None) -> None:
        if value is None:
            self._conn.execute("DELETE FROM thr_state WHERE key = ?", (key,))
        else:
            self._conn.execute(
                "INSERT INTO thr_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        self._conn.commit()

    def direction_override(self, direction: str) -> bool | None:
        row = self._conn.execute(
            "SELECT enabled FROM thr_direction_overrides WHERE direction = ?", (direction,)
        ).fetchone()
        return None if row is None else bool(row[0])

    def set_direction_override(self, direction: str, enabled: bool, *, by: int | None, at: datetime) -> None:
        self._conn.execute(
            """
            INSERT INTO thr_direction_overrides (direction, enabled, updated_at, updated_by) VALUES (?, ?, ?, ?)
            ON CONFLICT(direction) DO UPDATE SET enabled = excluded.enabled,
                updated_at = excluded.updated_at, updated_by = excluded.updated_by
            """,
            (direction, int(enabled), format_time(at), by),
        )
        self._conn.commit()

    # ---------------- аналитика ----------------

    def events(self, direction: str, start_day: str, end_day: str) -> list[dict]:
        rows = self._conn.execute(
            """
            SELECT id, day, hour, category, demand_type, relevance, geo, geo_confidence, language,
                   stage, counted, reason
            FROM thr_events WHERE direction = ? AND day BETWEEN ? AND ?
            """,
            (direction, start_day, end_day),
        ).fetchall()
        ids = [r[0] for r in rows]
        products: dict[int, list[str]] = {}
        for chunk_start in range(0, len(ids), 500):
            chunk = ids[chunk_start:chunk_start + 500]
            marks = ",".join("?" * len(chunk))
            for event_id, product in self._conn.execute(
                f"SELECT event_id, product FROM thr_event_products WHERE event_id IN ({marks})", chunk,
            ):
                products.setdefault(event_id, []).append(product)
        return [
            {
                "day": r[1], "hour": r[2], "category": r[3], "demand_type": r[4], "relevance": r[5],
                "geo": r[6], "geo_confidence": r[7], "language": r[8], "stage": r[9],
                "counted": bool(r[10]), "reason": r[11], "products": sorted(products.get(r[0], [])),
            }
            for r in rows
        ]

    def new_terms_between(self, direction: str, start_day: str, end_day: str, *, min_occurrences: int) -> list[UnknownTerm]:
        rows = self._conn.execute(
            "SELECT direction, term, occurrences, first_day, last_day, status FROM thr_unknown_terms "
            "WHERE direction = ? AND first_day BETWEEN ? AND ? AND occurrences >= ? AND status != 'rejected' "
            "AND term IS NOT NULL "
            "ORDER BY occurrences DESC",
            (direction, start_day, end_day, min_occurrences),
        )
        return [UnknownTerm(*row) for row in rows]

    # ---------------- заявки (добровольные) ----------------

    def add_intake(
        self, *, direction: str, request_text: str, city: str, contact: str, consent_version: str,
        at: datetime, retention_days: int,
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO thr_intake (created_at, direction, request_text, city, contact, consent_version,
                consent_at, delete_after)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                format_time(at), direction, request_text, city, contact, consent_version, format_time(at),
                format_time(at + timedelta(days=retention_days)),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def list_intake(self, direction: str, *, limit: int = 10) -> list[IntakeRequest]:
        rows = self._conn.execute(
            "SELECT id, created_at, direction, request_text, city, contact, consent_version, status "
            "FROM thr_intake WHERE direction = ? ORDER BY id DESC LIMIT ?",
            (direction, limit),
        )
        return [
            IntakeRequest(r[0], parse_time(r[1]), r[2], r[3], r[4], r[5], r[6], r[7]) for r in rows
        ]

    def count_intake(self, direction: str, *, status: str | None = None) -> int:
        sql, params = "SELECT COUNT(*) FROM thr_intake WHERE direction = ?", [direction]
        if status:
            sql += " AND status = ?"
            params.append(status)
        return int(self._conn.execute(sql, params).fetchone()[0])

    def set_intake_status(self, intake_id: int, status: str) -> bool:
        if status not in ("new", "in_progress", "done", "declined"):
            raise ValueError(status)
        cur = self._conn.execute("UPDATE thr_intake SET status = ? WHERE id = ?", (status, intake_id))
        self._conn.commit()
        return cur.rowcount > 0

    def delete_intake(self, intake_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM thr_intake WHERE id = ?", (intake_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------- обслуживание ----------------

    def purge(
        self, now: datetime, *, text_hash_window: timedelta, api_log_window: timedelta = timedelta(hours=48),
        unknown_term_window: timedelta = timedelta(days=30),
    ) -> dict[str, int]:
        stamp = format_time(now)
        out = {}
        out["seen_posts"] = self._conn.execute("DELETE FROM thr_seen_posts WHERE expires_at < ?", (stamp,)).rowcount
        out["seen_texts"] = self._conn.execute(
            "DELETE FROM thr_seen_texts WHERE seen_at < ?", (format_time(now - text_hash_window),)
        ).rowcount
        out["api_calls"] = self._conn.execute(
            "DELETE FROM thr_api_calls WHERE at < ?", (format_time(now - api_log_window),)
        ).rowcount
        out["intake"] = self._conn.execute("DELETE FROM thr_intake WHERE delete_after < ?", (stamp,)).rowcount
        # Нерешённые кандидаты, которые давно не встречались.
        out["unknown_terms"] = self._conn.execute(
            "DELETE FROM thr_unknown_terms WHERE status = 'new' AND last_day < ?",
            (self.local_day(now - unknown_term_window),),
        ).rowcount
        self._conn.commit()
        return out

    def table_columns(self) -> dict[str, list[str]]:
        """Для тестов приватности: какие колонки вообще существуют."""
        tables = [r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: [c[1] for c in self._conn.execute(f"PRAGMA table_info({t})")] for t in tables}

    def dump_all_text(self) -> str:
        """Для тестов приватности: всё содержимое thr_* таблиц мониторинга одной строкой."""
        parts = []
        for table in self.table_columns():
            if table.startswith("thr_") and table != "thr_intake":
                for row in self._conn.execute(f"SELECT * FROM {table}"):
                    parts.append(" ".join("" if v is None else str(v) for v in row))
        return "\n".join(parts)


def day_range(start: date, end: date) -> list[str]:
    days = []
    current = start
    while current <= end:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return days
