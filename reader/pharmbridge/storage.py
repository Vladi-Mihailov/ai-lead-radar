"""Хранилище «ФармМост» — отдельная SQLite-БД.

- fm_survey — анонимные ответы опроса: только город (Тбилиси / другой),
  препарат из списка и тип вопроса. Ни chat id, ни Telegram id, ни
  свободного текста.
- fm_contact — добровольные заявки на связь с оператором после согласия:
  контакт, препарат и вопрос (копия выбора, без ссылки на fm_survey —
  анонимный ответ не деанонимизируется), версия согласия, срок хранения.

Никаких таблиц и ссылок Threads; is_test = 1 для тестовых данных.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS fm_survey (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    day TEXT NOT NULL,
    city TEXT NOT NULL,          -- tbilisi | other
    drug TEXT,                   -- slug из списка | other | NULL (другой город)
    question TEXT,               -- availability | price | delivery | NULL
    is_test INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS fm_contact (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    drug TEXT NOT NULL,
    question TEXT NOT NULL,
    contact TEXT NOT NULL,
    consent_version TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    is_test INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS fm_state (key TEXT PRIMARY KEY, value TEXT);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


@dataclass(frozen=True)
class ContactRequest:
    id: int
    at: str
    drug: str
    question: str
    contact: str
    status: str
    expires_at: str


class PharmBridgeStore:
    def __init__(self, path: Path | str, *, timezone_name: str = "Asia/Tbilisi"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path))
        self._conn.executescript(SCHEMA)
        self.tz = ZoneInfo(timezone_name)

    def close(self) -> None:
        self._conn.close()

    # ---- служебное ----

    def get_state(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM fm_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO fm_state (key, value) VALUES (?, ?)", (key, value))

    # ---- запись ----

    def add_survey(self, *, city: str, drug: str | None, question: str | None, at: datetime, is_test: bool = True) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO fm_survey (at, day, city, drug, question, is_test) VALUES (?, ?, ?, ?, ?, ?)",
                (_iso(at), at.astimezone(self.tz).date().isoformat(), city, drug, question, int(is_test)),
            )
        return int(cur.lastrowid)

    def add_contact(
        self, *, drug: str, question: str, contact: str, consent_version: str, at: datetime,
        retention_days: int, is_test: bool = True,
    ) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO fm_contact (at, drug, question, contact, consent_version, expires_at, is_test) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_iso(at), drug, question, contact, consent_version, _iso(at + timedelta(days=retention_days)), int(is_test)),
            )
        return int(cur.lastrowid)

    def delete_contact(self, contact_id: int) -> bool:
        """Удаление по просьбе человека (делает оператор)."""
        with self._conn:
            cur = self._conn.execute("DELETE FROM fm_contact WHERE id = ?", (contact_id,))
        return cur.rowcount > 0

    def purge_expired(self, now: datetime) -> int:
        with self._conn:
            cur = self._conn.execute("DELETE FROM fm_contact WHERE expires_at < ?", (_iso(now),))
        return cur.rowcount

    # ---- чтение ----

    def survey_rows(self, start: date, end: date) -> list[tuple[str, str | None, str | None]]:
        return self._conn.execute(
            "SELECT city, drug, question FROM fm_survey WHERE day BETWEEN ? AND ? ORDER BY id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()

    def survey_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM fm_survey").fetchone()[0])

    def contacts(self, *, limit: int = 20) -> list[ContactRequest]:
        rows = self._conn.execute(
            "SELECT id, at, drug, question, contact, status, expires_at FROM fm_contact ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [ContactRequest(*r) for r in rows]

    def contact_count(self, start: date, end: date) -> int:
        begin = datetime.combine(start, datetime.min.time(), tzinfo=self.tz)
        finish = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=self.tz)
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM fm_contact WHERE at >= ? AND at < ?", (_iso(begin), _iso(finish)),
        ).fetchone()[0])
