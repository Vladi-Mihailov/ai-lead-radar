"""Хранилище «ФармМост» — отдельная SQLite-БД (data/pharmbridge/pharmbridge.db).

Таблицы:
- fm_survey — анонимные ответы опроса: город (Тбилиси / другой), препарат из
  списка, тип вопроса, язык интерфейса. Ни chat id, ни Telegram id, ни
  свободного текста.
- fm_contact — добровольные обращения после согласия: контакт, препарат и
  вопрос (копия выбора, без ссылки на fm_survey — анонимный ответ не
  деанонимизируется), язык, версия согласия, срок хранения, статус,
  ответственный менеджер (Telegram id сотрудника), хеш одноразового кода
  отзыва (сам код есть только в кнопке у клиента).
- fm_contact_log — журнал действий сотрудников по обращению (без контакта).
- fm_observation — ручные обезличенные наблюдения менеджеров: день,
  препарат, тип спроса, число, канал. Свободного текста нет.
- fm_obs_nonce — защита от двойного сохранения наблюдения.

Контакт стирается (поле = '') сразу при закрытии, отклонении, отзыве
клиентом, удалении по просьбе и по истечении срока; строка остаётся без
персональных данных — для статистики обработки.

Никаких таблиц и ссылок Threads; is_test = 1 для тестовых данных.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS fm_survey (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    day TEXT NOT NULL,
    city TEXT NOT NULL,          -- tbilisi | other
    drug TEXT,                   -- slug из списка | other | NULL (другой город)
    question TEXT,               -- availability | price | delivery | NULL
    is_test INTEGER NOT NULL DEFAULT 1,
    lang TEXT,                   -- ru | ka | en (v2)
    source TEXT                  -- канал по коду /start из белого списка (survey.START_SOURCES) | NULL
);
CREATE INDEX IF NOT EXISTS idx_fm_survey_day ON fm_survey (day);
CREATE TABLE IF NOT EXISTS fm_contact (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    drug TEXT NOT NULL,
    question TEXT NOT NULL,
    contact TEXT NOT NULL,
    consent_version TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    is_test INTEGER NOT NULL DEFAULT 1,
    lang TEXT,                   -- v2
    manager_id INTEGER,          -- v2: Telegram id сотрудника
    updated_at TEXT,             -- v2
    cancel_hash TEXT,            -- v2: sha256 одноразового кода отзыва
    day TEXT,                    -- v2: локальная дата создания
    source TEXT                  -- канал по коду /start (общий код канала, не публикации) | NULL
);
CREATE TABLE IF NOT EXISTS fm_contact_log (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,         -- staff:<telegram id> | client | system
    action TEXT NOT NULL,        -- created | assigned | status
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_fm_contact_log ON fm_contact_log (contact_id);
CREATE TABLE IF NOT EXISTS fm_observation (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    day TEXT NOT NULL,
    drug TEXT NOT NULL,
    demand_type TEXT NOT NULL,   -- availability | purchase | delivery | price
    count INTEGER NOT NULL,
    channel TEXT NOT NULL,       -- threads_manual | social | inbound | offline
    entered_by INTEGER NOT NULL, -- Telegram id сотрудника
    is_test INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_fm_observation_day ON fm_observation (day);
CREATE TABLE IF NOT EXISTS fm_obs_nonce (nonce TEXT PRIMARY KEY, observation_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fm_state (key TEXT PRIMARY KEY, value TEXT);
"""

_V2_COLUMNS = {
    "fm_survey": (("lang", "TEXT"), ("source", "TEXT")),
    "fm_contact": (("lang", "TEXT"), ("manager_id", "INTEGER"), ("updated_at", "TEXT"),
                   ("cancel_hash", "TEXT"), ("day", "TEXT"), ("source", "TEXT")),
}

# Статусы обращения.
NEW, IN_PROGRESS, ANSWERED = "new", "in_progress", "answered"
CLOSED, DECLINED, WITHDRAWN, DELETED, EXPIRED = "closed", "declined", "withdrawn", "deleted", "expired"
ACTIVE = (NEW, IN_PROGRESS, ANSWERED)
TERMINAL = (CLOSED, DECLINED, WITHDRAWN, DELETED, EXPIRED)
STATUSES = ACTIVE + TERMINAL
# Что может поставить сотрудник из какого статуса (отзыв и истечение срока —
# не сотрудник).
STAFF_TRANSITIONS = {
    NEW: (IN_PROGRESS, DECLINED, DELETED),
    IN_PROGRESS: (NEW, ANSWERED, DECLINED, DELETED),
    ANSWERED: (IN_PROGRESS, CLOSED, DELETED),
}

DEMAND_TYPES = ("availability", "purchase", "delivery", "price")
CHANNELS = ("threads_manual", "social", "inbound", "offline")
MAX_OBSERVATION_COUNT = 500


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class ContactRequest:
    id: int
    at: str
    drug: str
    question: str
    contact: str
    status: str
    expires_at: str
    lang: str | None = None
    manager_id: int | None = None
    updated_at: str | None = None
    is_test: bool = True

    @property
    def active(self) -> bool:
        return self.status in ACTIVE


@dataclass(frozen=True)
class LogEntry:
    at: str
    actor: str
    action: str
    value: str | None


@dataclass(frozen=True)
class Observation:
    id: int
    at: str
    day: str
    drug: str
    demand_type: str
    count: int
    channel: str
    entered_by: int
    is_test: bool


_CONTACT_COLUMNS = "id, at, drug, question, contact, status, expires_at, lang, manager_id, updated_at, is_test"


def _contact(row) -> ContactRequest:
    return ContactRequest(*row[:10], is_test=bool(row[10]))


class PharmBridgeStore:
    def __init__(self, path: Path | str, *, timezone_name: str = "Asia/Tbilisi"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: Telethon-обработчики и фоновые задачи
        # работают в одном event loop, но могут быть в разных потоках
        # исполнителя; запись идёт короткими транзакциями.
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        # Стёртый контакт не должен оставаться в свободных страницах файла.
        self._conn.execute("PRAGMA secure_delete=ON")
        self._file = str(path) != ":memory:"
        if self._file:
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        self.tz = ZoneInfo(timezone_name)

    def _migrate(self) -> None:
        conn = self._conn
        existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        # Старые таблицы v1 сначала дополняем колонками, потом создаём остальное
        # (иначе CREATE INDEX по новой колонке упадёт).
        for table, columns in _V2_COLUMNS.items():
            if table not in existing:
                continue
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns:
                if name not in have:
                    try:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as exc:   # второй процесс успел первым
                        if "duplicate column" not in str(exc).lower():
                            raise
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("UPDATE fm_contact SET day = substr(at, 1, 10) WHERE day IS NULL")
            conn.execute("UPDATE fm_contact SET updated_at = at WHERE updated_at IS NULL")
            conn.execute("INSERT OR REPLACE INTO fm_state (key, value) VALUES ('schema_version', ?)",
                         (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self._conn.close()

    def _scrub(self) -> None:
        """После стирания контакта: перенести страницы из WAL в файл и
        обрезать WAL, чтобы старое значение не оставалось в журнале.
        Если файл занят читателем, попытка повторится при следующем стирании."""
        if not self._file:
            return
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass

    def _local_day(self, at: datetime) -> str:
        return at.astimezone(self.tz).date().isoformat()

    # ---- служебное ----

    def get_state(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM fm_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO fm_state (key, value) VALUES (?, ?)", (key, value))

    # ---- опрос ----

    def add_survey(self, *, city: str, drug: str | None, question: str | None, at: datetime,
                   is_test: bool = True, lang: str | None = None, source: str | None = None) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO fm_survey (at, day, city, drug, question, is_test, lang, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_iso(at), self._local_day(at), city, drug, question, int(is_test), lang, source),
            )
        return int(cur.lastrowid)

    def survey_rows(self, start: date, end: date) -> list[tuple[str, str | None, str | None]]:
        return self._conn.execute(
            "SELECT city, drug, question FROM fm_survey WHERE day BETWEEN ? AND ? ORDER BY id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()

    def survey_detail(self, start: date, end: date, *, include_test: bool = True
                      ) -> list[tuple[str, str, str, str | None, str | None, str | None]]:
        """(at, day, city, drug, question, lang) — для динамики по часам.
        include_test=False — без ответов тестового режима (после запуска)."""
        return self._conn.execute(
            "SELECT at, day, city, drug, question, lang FROM fm_survey WHERE day BETWEEN ? AND ?"
            + ("" if include_test else " AND is_test = 0") + " ORDER BY id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()

    def survey_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM fm_survey").fetchone()[0])

    def last_survey_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(at) FROM fm_survey").fetchone()
        return parse_iso(row[0]) if row and row[0] else None

    # ---- обращения ----

    def add_contact(
        self, *, drug: str, question: str, contact: str, consent_version: str, at: datetime,
        retention_days: int, is_test: bool = True, lang: str | None = None, cancel_hash: str | None = None,
        source: str | None = None,
    ) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO fm_contact (at, drug, question, contact, consent_version, expires_at, is_test, lang, "
                "updated_at, cancel_hash, day, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_iso(at), drug, question, contact, consent_version, _iso(at + timedelta(days=retention_days)),
                 int(is_test), lang, _iso(at), cancel_hash, self._local_day(at), source),
            )
            contact_id = int(cur.lastrowid)
            self._log(contact_id, at, "client", "created", None)
        return contact_id

    def _log(self, contact_id: int, at: datetime, actor: str, action: str, value: str | None) -> None:
        self._conn.execute(
            "INSERT INTO fm_contact_log (contact_id, at, actor, action, value) VALUES (?, ?, ?, ?, ?)",
            (contact_id, _iso(at), actor, action, value),
        )

    def get_contact(self, contact_id: int) -> ContactRequest | None:
        row = self._conn.execute(f"SELECT {_CONTACT_COLUMNS} FROM fm_contact WHERE id = ?", (contact_id,)).fetchone()
        return _contact(row) if row else None

    def contacts(self, *, limit: int = 20, statuses: tuple[str, ...] | None = None,
                 manager_id: int | None = None, offset: int = 0) -> list[ContactRequest]:
        where, args = [], []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        if manager_id is not None:
            where.append("manager_id = ?")
            args.append(manager_id)
        sql = f"SELECT {_CONTACT_COLUMNS} FROM fm_contact"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # Новые и неназначенные — первыми, внутри — старые раньше (очередь).
        sql += " ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'in_progress' THEN 1 WHEN 'answered' THEN 2 ELSE 3 END, id"
        sql += " LIMIT ? OFFSET ?"
        return [_contact(r) for r in self._conn.execute(sql, (*args, limit, offset)).fetchall()]

    def count_contacts(self, *, statuses: tuple[str, ...] | None = None, manager_id: int | None = None) -> int:
        where, args = [], []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        if manager_id is not None:
            where.append("manager_id = ?")
            args.append(manager_id)
        sql = "SELECT COUNT(*) FROM fm_contact" + (" WHERE " + " AND ".join(where) if where else "")
        return int(self._conn.execute(sql, args).fetchone()[0])

    def source_funnel(self, start: date, end: date) -> dict[str, dict[str, int]]:
        """Канал (код /start) → опросы, обращения, обработанные обращения
        (ответ дан / закрыто). Без канала — ключ «direct». Только счётчики."""
        lo, hi = start.isoformat(), end.isoformat()
        out: dict[str, dict[str, int]] = {}

        def bucket(key):
            return out.setdefault(key or "direct", {"surveys": 0, "contacts": 0, "answered": 0})

        for source, n in self._conn.execute(
            "SELECT source, COUNT(*) FROM fm_survey WHERE day BETWEEN ? AND ? GROUP BY source", (lo, hi),
        ):
            bucket(source)["surveys"] += int(n)
        for source, status, n in self._conn.execute(
            "SELECT source, status, COUNT(*) FROM fm_contact WHERE day BETWEEN ? AND ? AND status != ? "
            "GROUP BY source, status", (lo, hi, DELETED),
        ):
            b = bucket(source)
            b["contacts"] += int(n)
            if status in (ANSWERED, CLOSED):
                b["answered"] += int(n)
        return out

    def status_counts(self) -> dict[str, int]:
        return dict(self._conn.execute("SELECT status, COUNT(*) FROM fm_contact GROUP BY status").fetchall())

    def contact_rows(self, start: date, end: date) -> list[ContactRequest]:
        rows = self._conn.execute(
            f"SELECT {_CONTACT_COLUMNS} FROM fm_contact WHERE day BETWEEN ? AND ? ORDER BY id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [_contact(r) for r in rows]

    def contact_count(self, start: date, end: date, *, include_test: bool = True) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM fm_contact WHERE day BETWEEN ? AND ?" + ("" if include_test else " AND is_test = 0"),
            (start.isoformat(), end.isoformat()),
        ).fetchone()[0])

    def contacts_after(self, last_id: int, *, limit: int = 20) -> list[ContactRequest]:
        rows = self._conn.execute(
            f"SELECT {_CONTACT_COLUMNS} FROM fm_contact WHERE id > ? ORDER BY id LIMIT ?", (last_id, limit),
        ).fetchall()
        return [_contact(r) for r in rows]

    def log(self, contact_id: int, *, limit: int = 10) -> list[LogEntry]:
        rows = self._conn.execute(
            "SELECT at, actor, action, value FROM fm_contact_log WHERE contact_id = ? ORDER BY id DESC LIMIT ?",
            (contact_id, limit),
        ).fetchall()
        return [LogEntry(*r) for r in rows]

    def assign(self, contact_id: int, manager_id: int, *, by: int, at: datetime) -> bool:
        """Назначить ответственного; новая заявка при этом переходит «в работу»."""
        with self._conn:
            row = self._conn.execute("SELECT status FROM fm_contact WHERE id = ?", (contact_id,)).fetchone()
            if row is None or row[0] not in ACTIVE:
                return False
            status = IN_PROGRESS if row[0] == NEW else row[0]
            self._conn.execute(
                "UPDATE fm_contact SET manager_id = ?, status = ?, updated_at = ? WHERE id = ?",
                (manager_id, status, _iso(at), contact_id),
            )
            self._log(contact_id, at, f"staff:{by}", "assigned", str(manager_id))
            if status != row[0]:
                self._log(contact_id, at, f"staff:{by}", "status", status)
        return True

    def set_status(self, contact_id: int, status: str, *, by: int, at: datetime) -> bool:
        """Смена статуса сотрудником по STAFF_TRANSITIONS; при закрытии,
        отклонении и удалении контакт стирается."""
        with self._conn:
            row = self._conn.execute("SELECT status FROM fm_contact WHERE id = ?", (contact_id,)).fetchone()
            if row is None or status not in STAFF_TRANSITIONS.get(row[0], ()):
                return False
            erase = status in TERMINAL
            self._conn.execute(
                "UPDATE fm_contact SET status = ?, updated_at = ?"
                + (", contact = '', cancel_hash = NULL" if erase else "")
                + (", manager_id = NULL" if status == NEW else "")
                + " WHERE id = ?",
                (status, _iso(at), contact_id),
            )
            self._log(contact_id, at, f"staff:{by}", "status", status)
        if erase:
            self._scrub()
        return True

    def withdraw(self, contact_id: int, cancel_hash: str, *, at: datetime) -> bool | None:
        """Отзыв клиентом по коду из кнопки. True — отозвана сейчас, False —
        уже не активна, None — неверный код/нет такой заявки."""
        import hmac
        with self._conn:
            row = self._conn.execute(
                "SELECT status, cancel_hash FROM fm_contact WHERE id = ?", (contact_id,),
            ).fetchone()
            if row is None:
                return None
            status, stored = row
            if row[0] not in ACTIVE:
                return False
            if not stored or not hmac.compare_digest(stored, cancel_hash):
                return None
            self._conn.execute(
                "UPDATE fm_contact SET status = ?, contact = '', cancel_hash = NULL, updated_at = ? WHERE id = ?",
                (WITHDRAWN, _iso(at), contact_id),
            )
            self._log(contact_id, at, "client", "status", WITHDRAWN)
        self._scrub()
        return True

    def delete_contact(self, contact_id: int, *, by: int = 0, at: datetime | None = None) -> bool:
        """Удаление по просьбе человека (делает оператор): контакт стирается
        из любого активного статуса."""
        at = at or datetime.now(timezone.utc)
        with self._conn:
            row = self._conn.execute("SELECT status FROM fm_contact WHERE id = ?", (contact_id,)).fetchone()
            if row is None or row[0] not in ACTIVE:
                return False
            self._conn.execute(
                "UPDATE fm_contact SET status = ?, contact = '', cancel_hash = NULL, updated_at = ? WHERE id = ?",
                (DELETED, _iso(at), contact_id),
            )
            self._log(contact_id, at, f"staff:{by}", "status", DELETED)
        self._scrub()
        return True

    def purge_expired(self, now: datetime) -> int:
        """Истёк срок хранения: контакт стирается, статус expired."""
        with self._conn:
            ids = [r[0] for r in self._conn.execute(
                "SELECT id FROM fm_contact WHERE expires_at < ? AND contact != ''", (_iso(now),),
            ).fetchall()]
            for contact_id in ids:
                self._conn.execute(
                    "UPDATE fm_contact SET contact = '', cancel_hash = NULL, updated_at = ?, "
                    "status = CASE WHEN status IN ('new', 'in_progress', 'answered') THEN 'expired' ELSE status END "
                    "WHERE id = ?",
                    (_iso(now), contact_id),
                )
                self._log(contact_id, now, "system", "status", EXPIRED)
        if ids:
            self._scrub()
        return len(ids)

    # ---- ручные наблюдения ----

    def add_observation(self, *, day: date, drug: str, demand_type: str, count: int, channel: str,
                        entered_by: int, at: datetime, is_test: bool = True, nonce: str | None = None) -> int | None:
        """None — это наблюдение уже сохранено (повторное нажатие с тем же nonce)."""
        if demand_type not in DEMAND_TYPES or channel not in CHANNELS:
            raise ValueError("недопустимый тип спроса или канал")
        if not 1 <= int(count) <= MAX_OBSERVATION_COUNT:
            raise ValueError("недопустимое число")
        with self._conn:
            if nonce is not None:
                row = self._conn.execute("SELECT observation_id FROM fm_obs_nonce WHERE nonce = ?", (nonce,)).fetchone()
                if row is not None:
                    return None
            cur = self._conn.execute(
                "INSERT INTO fm_observation (at, day, drug, demand_type, count, channel, entered_by, is_test) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_iso(at), day.isoformat(), drug, demand_type, int(count), channel, int(entered_by), int(is_test)),
            )
            obs_id = int(cur.lastrowid)
            if nonce is not None:
                self._conn.execute("INSERT INTO fm_obs_nonce (nonce, observation_id) VALUES (?, ?)", (nonce, obs_id))
        return obs_id

    def observations(self, start: date, end: date, *, include_test: bool = True) -> list[Observation]:
        rows = self._conn.execute(
            "SELECT id, at, day, drug, demand_type, count, channel, entered_by, is_test FROM fm_observation "
            "WHERE day BETWEEN ? AND ?" + ("" if include_test else " AND is_test = 0") + " ORDER BY day, id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [Observation(*r[:8], is_test=bool(r[8])) for r in rows]

    def recent_observations(self, entered_by: int, *, limit: int = 5) -> list[Observation]:
        rows = self._conn.execute(
            "SELECT id, at, day, drug, demand_type, count, channel, entered_by, is_test FROM fm_observation "
            "WHERE entered_by = ? ORDER BY id DESC LIMIT ?",
            (entered_by, limit),
        ).fetchall()
        return [Observation(*r[:8], is_test=bool(r[8])) for r in rows]

    def delete_observation(self, obs_id: int, *, by: int, now: datetime, max_age_days: int = 7) -> bool:
        """Исправление ошибки: только своё наблюдение и не старше max_age_days."""
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM fm_observation WHERE id = ? AND entered_by = ? AND at >= ?",
                (obs_id, by, _iso(now - timedelta(days=max_age_days))),
            )
        return cur.rowcount > 0

    def last_observation_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(at) FROM fm_observation").fetchone()
        return parse_iso(row[0]) if row and row[0] else None
