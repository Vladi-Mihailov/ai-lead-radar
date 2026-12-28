"""SQLite persistence: check states, incidents, payment notices, manual due dates, outbox, key-value."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from .model import CheckState, Incident, Severity

_SCHEMA = """
CREATE TABLE IF NOT EXISTS check_state (
    check_id TEXT PRIMARY KEY, severity INTEGER NOT NULL, summary TEXT, detail TEXT,
    consecutive_fail INTEGER NOT NULL DEFAULT 0, consecutive_ok INTEGER NOT NULL DEFAULT 0,
    last_ok_at TEXT, last_seen_at TEXT, fail_since TEXT
);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, check_id TEXT NOT NULL, severity INTEGER NOT NULL,
    summary TEXT, opened_at TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0,
    last_notified_at TEXT, notify_count INTEGER NOT NULL DEFAULT 0, closed_at TEXT,
    suppressed_by TEXT, flaps INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS incidents_open ON incidents(check_id) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS payment_notices (
    item_id TEXT NOT NULL, due TEXT NOT NULL, stage TEXT NOT NULL, sent_at TEXT NOT NULL,
    PRIMARY KEY (item_id, due, stage)
);
CREATE TABLE IF NOT EXISTS payment_overrides (
    item_id TEXT PRIMARY KEY, due TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT
);
CREATE TABLE IF NOT EXISTS mutes (check_id TEXT PRIMARY KEY, until TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, sent_at TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _ts(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class State:
    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    # ---- check state ----
    def get_check(self, check_id: str) -> CheckState:
        r = self._db.execute("SELECT * FROM check_state WHERE check_id=?", (check_id,)).fetchone()
        if not r:
            return CheckState(check_id)
        return CheckState(r[0], Severity(r[1]), r[2] or "", r[3] or "", r[4], r[5], _dt(r[6]), _dt(r[7]), _dt(r[8]))

    def all_checks(self) -> list[CheckState]:
        return [self.get_check(r[0]) for r in self._db.execute("SELECT check_id FROM check_state ORDER BY check_id")]

    def put_check(self, s: CheckState) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO check_state VALUES (?,?,?,?,?,?,?,?,?)",
            (s.check_id, int(s.severity), s.summary, s.detail, s.consecutive_fail, s.consecutive_ok,
             _ts(s.last_ok_at), _ts(s.last_seen_at), _ts(s.fail_since)),
        )

    # ---- incidents ----
    def _incident(self, r) -> Incident:
        return Incident(r[0], r[1], Severity(r[2]), r[3] or "", _dt(r[4]), bool(r[5]), _dt(r[6]), r[7],
                        _dt(r[8]), r[9], r[10])

    def open_incident(self, check_id: str) -> Incident | None:
        r = self._db.execute(
            "SELECT * FROM incidents WHERE check_id=? AND closed_at IS NULL ORDER BY id DESC LIMIT 1", (check_id,)
        ).fetchone()
        return self._incident(r) if r else None

    def open_incidents(self) -> list[Incident]:
        return [self._incident(r) for r in
                self._db.execute("SELECT * FROM incidents WHERE closed_at IS NULL ORDER BY opened_at")]

    def last_closed(self, check_id: str) -> Incident | None:
        r = self._db.execute(
            "SELECT * FROM incidents WHERE check_id=? AND closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT 1",
            (check_id,),
        ).fetchone()
        return self._incident(r) if r else None

    def incidents_since(self, since: datetime) -> list[Incident]:
        return [self._incident(r) for r in self._db.execute(
            "SELECT * FROM incidents WHERE opened_at >= ? OR closed_at >= ? OR closed_at IS NULL ORDER BY opened_at",
            (_ts(since), _ts(since)))]

    def create_incident(self, inc: Incident) -> Incident:
        cur = self._db.execute(
            "INSERT INTO incidents (check_id, severity, summary, opened_at, notified, last_notified_at, notify_count,"
            " closed_at, suppressed_by, flaps) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (inc.check_id, int(inc.severity), inc.summary, _ts(inc.opened_at), int(inc.notified),
             _ts(inc.last_notified_at), inc.notify_count, _ts(inc.closed_at), inc.suppressed_by, inc.flaps),
        )
        inc.id = cur.lastrowid
        return inc

    def save_incident(self, inc: Incident) -> None:
        self._db.execute(
            "UPDATE incidents SET severity=?, summary=?, opened_at=?, notified=?, last_notified_at=?, notify_count=?,"
            " closed_at=?, suppressed_by=?, flaps=? WHERE id=?",
            (int(inc.severity), inc.summary, _ts(inc.opened_at), int(inc.notified), _ts(inc.last_notified_at),
             inc.notify_count, _ts(inc.closed_at), inc.suppressed_by, inc.flaps, inc.id),
        )

    # ---- payments ----
    def payment_notice_sent(self, item_id: str, due: date, stage: str) -> bool:
        return self._db.execute("SELECT 1 FROM payment_notices WHERE item_id=? AND due=? AND stage=?",
                                (item_id, due.isoformat(), stage)).fetchone() is not None

    def mark_payment_notice(self, item_id: str, due: date, stage: str, now: datetime) -> None:
        self._db.execute("INSERT OR IGNORE INTO payment_notices VALUES (?,?,?,?)",
                         (item_id, due.isoformat(), stage, _ts(now)))

    def payment_override(self, item_id: str) -> date | None:
        r = self._db.execute("SELECT due FROM payment_overrides WHERE item_id=?", (item_id,)).fetchone()
        return date.fromisoformat(r[0]) if r else None

    def set_payment_override(self, item_id: str, due: date, now: datetime, by: str = "") -> None:
        self._db.execute("INSERT OR REPLACE INTO payment_overrides VALUES (?,?,?,?)",
                         (item_id, due.isoformat(), _ts(now), by))

    # ---- mutes ----
    def mute(self, check_id: str, until: datetime) -> None:
        self._db.execute("INSERT OR REPLACE INTO mutes VALUES (?,?)", (check_id, _ts(until)))

    def muted_until(self, check_id: str) -> datetime | None:
        r = self._db.execute("SELECT until FROM mutes WHERE check_id=?", (check_id,)).fetchone()
        return _dt(r[0]) if r else None

    # ---- outbox ----
    def enqueue(self, text: str, now: datetime) -> int:
        return self._db.execute("INSERT INTO outbox (text, created_at, next_attempt_at) VALUES (?,?,?)",
                                (text, _ts(now), _ts(now))).lastrowid

    def due_outbox(self, now: datetime) -> list[tuple[int, str, int, datetime]]:
        """Unsent messages in order, stopping at the first one still in backoff (messages never overtake)."""
        out = []
        for r in self._db.execute(
                "SELECT id, text, attempts, created_at, next_attempt_at FROM outbox WHERE sent_at IS NULL ORDER BY id"):
            if _dt(r[4]) > now:
                break
            out.append((r[0], r[1], r[2], _dt(r[3])))
        return out

    def outbox_sent(self, msg_id: int, now: datetime) -> None:
        self._db.execute("UPDATE outbox SET sent_at=? WHERE id=?", (_ts(now), msg_id))

    def outbox_failed(self, msg_id: int, next_at: datetime, error: str) -> None:
        self._db.execute("UPDATE outbox SET attempts=attempts+1, next_attempt_at=?, last_error=? WHERE id=?",
                         (_ts(next_at), error[:300], msg_id))

    def outbox_drop(self, msg_id: int, reason: str) -> None:
        self._db.execute("UPDATE outbox SET sent_at='dropped', last_error=? WHERE id=?", (reason[:300], msg_id))

    def pending_outbox(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]

    # ---- kv ----
    def get(self, key: str, default: str | None = None) -> str | None:
        r = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))

    def get_json(self, key: str, default=None):
        v = self.get(key)
        return json.loads(v) if v else default

    def set_json(self, key: str, value) -> None:
        self.set(key, json.dumps(value, ensure_ascii=False))
