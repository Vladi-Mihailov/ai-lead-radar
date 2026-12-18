"""MAX-подписки Грузии и их доставки — свои таблицы (max_ge_*). Telegram-
таблицы подписок и доставок этот модуль не пишет; читает только
fine_monitoring_subscriptions в stopped_only_car_numbers (счётчик для
автоматических проверок суммы, без данных клиентов).

Подписка ссылается на ОБЩУЮ задачу fine_monitoring_tasks (monitoring_task_id):
машина, подключённая и в Telegram, и в MAX, проверяется одной задачей.

baseline_at — точка отсчёта «новых» штрафов подписки. NULL — ещё не
определена: ждём ЖИВУЮ полную проверку номера после создания подписки (её
собственную при добавлении, «🔎 Проверить штрафы» или любую другую полную
проверку бота; первичную проверку номера — REDNET или менеджер). Чтение из
кэша (police.ge недоступен) точкой отсчёта не становится. Пока baseline_at
NULL, подписке ничего не доставляется. Квитанция — история, если система
впервые увидела её не позже baseline_at: такие клиенту в MAX новыми не
приходят никогда.

stop_reason — кто выключил: 'client' (клиент в MAX) или 'manager' (⛔
менеджера в Telegram по задаче); ▶️ менеджера возвращает только вторые и
только пока их никто не трогал.

notice_state — одноразовое сообщение о результате первой полной проверки,
если она прошла не в ответ клиенту (police.ge был недоступен при
добавлении): 'none' — не нужно, 'pending' — ждёт отправки, 'sent' / 'dropped'
(попытки исчерпаны).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from reader.max_bot.storage import connect, fmt_ts, parse_ts

MaxGeSubscriptionStatus = Literal["active", "stopped", "archived"]

STOP_CLIENT = "client"
STOP_MANAGER = "manager"

NOTICE_NONE = "none"
NOTICE_PENDING = "pending"
NOTICE_SENT = "sent"
NOTICE_DROPPED = "dropped"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS max_ge_subscriptions (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        max_user_id             INTEGER NOT NULL,
        car_number              TEXT NOT NULL,
        monitoring_task_id      INTEGER NOT NULL,
        status                  TEXT NOT NULL DEFAULT 'active',
        stop_reason             TEXT,
        baseline_at             TIMESTAMP,
        baseline_source         TEXT,
        notice_state            TEXT NOT NULL DEFAULT 'none',
        notice_attempts         INTEGER NOT NULL DEFAULT 0,
        notice_last_attempt_at  TIMESTAMP,
        activated_at            TIMESTAMP NOT NULL,
        created_at              TIMESTAMP NOT NULL,
        updated_at              TIMESTAMP NOT NULL,
        stopped_at              TIMESTAMP
    )
    """,
    # Одна неудалённая подписка на (пользователь, номер): повторное
    # «Добавить» возвращает её же, после удаления создаётся новая.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_max_ge_subscriptions_user_car
        ON max_ge_subscriptions (max_user_id, car_number) WHERE status != 'archived'
    """,
    "CREATE INDEX IF NOT EXISTS idx_max_ge_subscriptions_car ON max_ge_subscriptions (car_number, status)",
    "CREATE INDEX IF NOT EXISTS idx_max_ge_subscriptions_task ON max_ge_subscriptions (monitoring_task_id, status)",
    """
    CREATE TABLE IF NOT EXISTS max_ge_fine_deliveries (
        detected_fine_id  INTEGER NOT NULL,
        subscription_id   INTEGER NOT NULL,
        protocol_no       TEXT,
        attempt_count     INTEGER NOT NULL DEFAULT 0,
        last_attempt_at   TIMESTAMP,
        delivered_at      TIMESTAMP,
        excluded_at       TIMESTAMP,
        exclusion_reason  TEXT,
        PRIMARY KEY (detected_fine_id, subscription_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_max_ge_fine_deliveries_protocol
        ON max_ge_fine_deliveries (subscription_id, protocol_no)
    """,
    """
    CREATE TABLE IF NOT EXISTS max_ge_amount_deliveries (
        event_id          INTEGER NOT NULL,
        subscription_id   INTEGER NOT NULL,
        attempt_count     INTEGER NOT NULL DEFAULT 0,
        last_attempt_at   TIMESTAMP,
        delivered_at      TIMESTAMP,
        excluded_at       TIMESTAMP,
        exclusion_reason  TEXT,
        PRIMARY KEY (event_id, subscription_id)
    )
    """,
)

_FIELDS = (
    "id, max_user_id, car_number, monitoring_task_id, status, stop_reason, baseline_at, baseline_source, "
    "notice_state, notice_attempts, notice_last_attempt_at, activated_at, created_at, updated_at, stopped_at"
)


@dataclass(frozen=True)
class MaxGeSubscription:
    id: int
    max_user_id: int
    car_number: str
    monitoring_task_id: int
    status: MaxGeSubscriptionStatus
    stop_reason: str | None
    baseline_at: datetime | None
    baseline_source: str | None
    notice_state: str
    notice_attempts: int
    notice_last_attempt_at: datetime | None
    activated_at: datetime
    created_at: datetime
    updated_at: datetime
    stopped_at: datetime | None

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def baseline_pending(self) -> bool:
        return self.baseline_at is None


@dataclass(frozen=True)
class MaxDelivery:
    """Попытка/факт доставки одного штрафа, события увеличения или
    сообщения о первой проверке одной MAX-подписке (тот же смысл полей, что
    у Telegram-доставок: подходит для delivery_service._is_due_for_attempt)."""

    attempt_count: int
    last_attempt_at: datetime | None
    delivered_at: datetime | None
    excluded_at: datetime | None
    exclusion_reason: str | None


def _row(row) -> MaxGeSubscription:
    return MaxGeSubscription(
        id=row[0], max_user_id=row[1], car_number=row[2], monitoring_task_id=row[3], status=row[4],
        stop_reason=row[5], baseline_at=parse_ts(row[6]), baseline_source=row[7], notice_state=row[8],
        notice_attempts=row[9], notice_last_attempt_at=parse_ts(row[10]), activated_at=parse_ts(row[11]),
        created_at=parse_ts(row[12]), updated_at=parse_ts(row[13]), stopped_at=parse_ts(row[14]),
    )


def _now() -> str:
    return fmt_ts(datetime.now(timezone.utc))


class MaxGeorgiaRepository:
    def __init__(self, db_path: Path | str):
        self._conn = connect(db_path)
        for statement in _SCHEMA:
            self._conn.execute(statement)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ---- подписки ----

    def get(self, subscription_id: int) -> MaxGeSubscription | None:
        row = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions WHERE id = ?", (subscription_id,),
        ).fetchone()
        return _row(row) if row else None

    def get_owned(self, subscription_id: int, *, max_user_id: int) -> MaxGeSubscription | None:
        """Единственная проверка прав на действия по кнопке: id из payload
        публичен, владелец — только тот, чей user_id записан в подписке."""
        subscription = self.get(subscription_id)
        if subscription is None or subscription.max_user_id != max_user_id or subscription.status == "archived":
            return None
        return subscription

    def get_for_user_and_car(self, max_user_id: int, car_number: str) -> MaxGeSubscription | None:
        row = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions "
            "WHERE max_user_id = ? AND car_number = ? AND status != 'archived'",
            (max_user_id, car_number),
        ).fetchone()
        return _row(row) if row else None

    def has_any_for_user(self, max_user_id: int) -> bool:
        """Любая строка этого пользователя, в том числе удалённая — тот же
        смысл «первый автомобиль», что у Telegram (is_first_car_for_user)."""
        row = self._conn.execute(
            "SELECT 1 FROM max_ge_subscriptions WHERE max_user_id = ? LIMIT 1", (max_user_id,),
        ).fetchone()
        return row is not None

    def list_by_user(self, max_user_id: int) -> list[MaxGeSubscription]:
        rows = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions WHERE max_user_id = ? AND status != 'archived' ORDER BY id",
            (max_user_id,),
        ).fetchall()
        return [_row(row) for row in rows]

    def list_active(self) -> list[MaxGeSubscription]:
        rows = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions WHERE status = 'active' ORDER BY id",
        ).fetchall()
        return [_row(row) for row in rows]

    def list_baseline_pending(self) -> list[MaxGeSubscription]:
        rows = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions WHERE status != 'archived' AND baseline_at IS NULL "
            "ORDER BY id",
        ).fetchall()
        return [_row(row) for row in rows]

    def list_notice_pending(self) -> list[MaxGeSubscription]:
        rows = self._conn.execute(
            f"SELECT {_FIELDS} FROM max_ge_subscriptions WHERE status = 'active' AND notice_state = ? ORDER BY id",
            (NOTICE_PENDING,),
        ).fetchall()
        return [_row(row) for row in rows]

    def create(self, *, max_user_id: int, car_number: str, monitoring_task_id: int) -> tuple[MaxGeSubscription, bool]:
        """Новая подписка без точки отсчёта (см. модуль). Если неудалённая
        уже есть — она же и False."""
        now = _now()
        try:
            cursor = self._conn.execute(
                "INSERT INTO max_ge_subscriptions "
                "(max_user_id, car_number, monitoring_task_id, status, activated_at, created_at, updated_at) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (max_user_id, car_number, monitoring_task_id, now, now, now),
            )
        except sqlite3.IntegrityError:
            self._conn.rollback()
            existing = self.get_for_user_and_car(max_user_id, car_number)
            if existing is None:
                raise
            return existing, False
        self._conn.commit()
        return self.get(cursor.lastrowid), True

    def set_baseline(self, subscription_id: int, *, at: datetime, source: str, notice: bool) -> bool:
        """Точка отсчёта фиксируется один раз (только у подписки без неё).
        notice — клиенту ещё не показан результат этой проверки: отправить
        одноразовое сообщение (только действующей подписке)."""
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET baseline_at = ?, baseline_source = ?, "
            "notice_state = CASE WHEN ? AND status = 'active' THEN ? ELSE notice_state END, updated_at = ? "
            "WHERE id = ? AND baseline_at IS NULL",
            (fmt_ts(at), source, int(notice), NOTICE_PENDING, _now(), subscription_id),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def record_notice_attempt(self, subscription_id: int) -> None:
        self._conn.execute(
            "UPDATE max_ge_subscriptions SET notice_attempts = notice_attempts + 1, notice_last_attempt_at = ? "
            "WHERE id = ?",
            (_now(), subscription_id),
        )
        self._conn.commit()

    def set_notice_state(self, subscription_id: int, state: str) -> None:
        self._conn.execute(
            "UPDATE max_ge_subscriptions SET notice_state = ? WHERE id = ?", (state, subscription_id),
        )
        self._conn.commit()

    def stop_by_client(self, subscription_id: int) -> bool:
        now = _now()
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET status = 'stopped', stop_reason = ?, stopped_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active'",
            (STOP_CLIENT, now, now, subscription_id),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def activate(self, subscription_id: int, *, task_id: int) -> bool:
        """Включение клиентом (OFF -> ON) — на задачу task_id. activated_at
        — граница для событий увеличения суммы (как updated_at у Telegram)."""
        now = _now()
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET status = 'active', stop_reason = NULL, stopped_at = NULL, "
            "monitoring_task_id = ?, activated_at = ?, updated_at = ? WHERE id = ? AND status = 'stopped'",
            (task_id, now, now, subscription_id),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def archive(self, subscription_id: int) -> bool:
        now = _now()
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET status = 'archived', stopped_at = COALESCE(stopped_at, ?), "
            "updated_at = ? WHERE id = ? AND status != 'archived'",
            (now, now, subscription_id),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    # ---- ⛔/▶️ менеджера и счётчики (см. hooks.py) ----

    def count_active_for_task(self, task_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM max_ge_subscriptions WHERE monitoring_task_id = ? AND status = 'active'",
            (task_id,),
        ).fetchone()
        return int(row[0])

    def stop_for_task_by_manager(self, task_id: int) -> int:
        now = _now()
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET status = 'stopped', stop_reason = ?, stopped_at = ?, updated_at = ? "
            "WHERE monitoring_task_id = ? AND status = 'active'",
            (STOP_MANAGER, now, now, task_id),
        )
        self._conn.commit()
        return cursor.rowcount

    def restore_after_manager_resume(self, task_id: int, *, now: datetime) -> int:
        """Только подписки, выключенные ⛔ менеджера и с тех пор не тронутые
        клиентом (его OFF меняет stop_reason на 'client', удаление — статус).
        Уже известные штрафы номера для них — история: точка отсчёта
        переносится на момент ▶️ (подписке без точки отсчёта она остаётся
        неопределённой — её определит живая проверка). Назад точка отсчёта
        не сдвигается никогда (MAX(прежняя, момент ▶️))."""
        stamp = fmt_ts(now)
        cursor = self._conn.execute(
            "UPDATE max_ge_subscriptions SET status = 'active', stop_reason = NULL, stopped_at = NULL, "
            "activated_at = MAX(activated_at, ?), updated_at = ?, "
            "baseline_source = CASE WHEN baseline_at IS NULL OR baseline_at >= ? THEN baseline_source "
            "ELSE 'manager_resume' END, "
            "baseline_at = CASE WHEN baseline_at IS NULL OR baseline_at >= ? THEN baseline_at ELSE ? END "
            "WHERE monitoring_task_id = ? AND status = 'stopped' AND stop_reason = ?",
            (stamp, _now(), stamp, stamp, stamp, task_id, STOP_MANAGER),
        )
        self._conn.commit()
        return cursor.rowcount

    def active_subscribers_by_car(self, car_numbers: list[str]) -> list[tuple[str, int]]:
        """(номер, max_user_id) действующих MAX-подписок на номера car_numbers."""
        if not car_numbers:
            return []
        placeholders = ",".join("?" for _ in car_numbers)
        rows = self._conn.execute(
            f"SELECT DISTINCT car_number, max_user_id FROM max_ge_subscriptions WHERE status = 'active' "
            f"AND car_number IN ({placeholders})",
            list(car_numbers),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def max_only_subscriptions(self) -> list[tuple[str, int, str]]:
        """(номер, max_user_id, статус) неудалённых MAX-подписок на активные
        задачи без единой неудалённой невыключенной Telegram-подписки — номера,
        которые в автоматических проверках суммы держатся только MAX-
        подписками (см. hooks.py: все выключены или получатели недоступны —
        номер не берётся, как номер со всеми выключенными Telegram-
        подписками в FineSubscriptionRepository.monitored_car_numbers)."""
        rows = self._conn.execute(
            """
            SELECT t.car_number, m.max_user_id, m.status FROM fine_monitoring_tasks t
            JOIN max_ge_subscriptions m ON m.monitoring_task_id = t.id AND m.status != 'archived'
            WHERE t.status = 'active'
              AND NOT EXISTS (
                    SELECT 1 FROM fine_monitoring_subscriptions s
                    WHERE s.monitoring_task_id = t.id AND s.status NOT IN ('archived', 'stopped')
                )
            """
        ).fetchall()
        return [(row[0], row[1], row[2]) for row in rows]

    def count_by_status(self) -> dict[str, int]:
        return dict(self._conn.execute("SELECT status, COUNT(*) FROM max_ge_subscriptions GROUP BY status").fetchall())

    # ---- доставки штрафов ----

    def get_fine_delivery(self, detected_fine_id: int, subscription_id: int) -> MaxDelivery | None:
        return self._get_delivery("max_ge_fine_deliveries", "detected_fine_id", detected_fine_id, subscription_id)

    def handled_protocols(self, subscription_id: int) -> set[str]:
        """Квитанции, уже доставленные или исключённые для подписки (по одной
        доставке на квитанцию, как у Telegram-доставок)."""
        rows = self._conn.execute(
            "SELECT protocol_no FROM max_ge_fine_deliveries WHERE subscription_id = ? AND protocol_no IS NOT NULL "
            "AND (delivered_at IS NOT NULL OR excluded_at IS NOT NULL)",
            (subscription_id,),
        ).fetchall()
        return {row[0] for row in rows}

    def record_fine_attempt(self, detected_fine_id: int, subscription_id: int, protocol_no: str | None) -> None:
        self._conn.execute(
            """
            INSERT INTO max_ge_fine_deliveries
                (detected_fine_id, subscription_id, protocol_no, attempt_count, last_attempt_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT (detected_fine_id, subscription_id) DO UPDATE SET
                attempt_count = attempt_count + 1, last_attempt_at = excluded.last_attempt_at
            """,
            (detected_fine_id, subscription_id, protocol_no, _now()),
        )
        self._conn.commit()

    def mark_fine_delivered(self, detected_fine_id: int, subscription_id: int) -> None:
        self._conn.execute(
            "UPDATE max_ge_fine_deliveries SET delivered_at = ? WHERE detected_fine_id = ? AND subscription_id = ?",
            (_now(), detected_fine_id, subscription_id),
        )
        self._conn.commit()

    def exclude_fine(
        self, detected_fine_id: int, subscription_id: int, protocol_no: str | None, *, reason: str,
    ) -> None:
        """Явное исключение (история, граница): не отправляется никогда; уже
        доставленное не меняется."""
        self._conn.execute(
            """
            INSERT INTO max_ge_fine_deliveries
                (detected_fine_id, subscription_id, protocol_no, excluded_at, exclusion_reason)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (detected_fine_id, subscription_id) DO UPDATE SET
                excluded_at = excluded.excluded_at, exclusion_reason = excluded.exclusion_reason
            WHERE delivered_at IS NULL AND excluded_at IS NULL
            """,
            (detected_fine_id, subscription_id, protocol_no, _now(), reason),
        )
        self._conn.commit()

    def fine_delivery_counts(self) -> dict[str, int]:
        return self._delivery_counts("max_ge_fine_deliveries")

    # ---- доставки увеличений суммы ----

    def get_amount_delivery(self, event_id: int, subscription_id: int) -> MaxDelivery | None:
        return self._get_delivery("max_ge_amount_deliveries", "event_id", event_id, subscription_id)

    def record_amount_attempt(self, event_id: int, subscription_id: int) -> None:
        self._conn.execute(
            """
            INSERT INTO max_ge_amount_deliveries (event_id, subscription_id, attempt_count, last_attempt_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT (event_id, subscription_id) DO UPDATE SET
                attempt_count = attempt_count + 1, last_attempt_at = excluded.last_attempt_at
            """,
            (event_id, subscription_id, _now()),
        )
        self._conn.commit()

    def mark_amount_delivered(self, event_id: int, subscription_id: int) -> None:
        self._conn.execute(
            "UPDATE max_ge_amount_deliveries SET delivered_at = ? WHERE event_id = ? AND subscription_id = ?",
            (_now(), event_id, subscription_id),
        )
        self._conn.commit()

    def exclude_amount(self, event_id: int, subscription_id: int, *, reason: str) -> None:
        self._conn.execute(
            """
            INSERT INTO max_ge_amount_deliveries (event_id, subscription_id, excluded_at, exclusion_reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (event_id, subscription_id) DO UPDATE SET
                excluded_at = excluded.excluded_at, exclusion_reason = excluded.exclusion_reason
            WHERE delivered_at IS NULL AND excluded_at IS NULL
            """,
            (event_id, subscription_id, _now(), reason),
        )
        self._conn.commit()

    def amount_delivery_counts(self) -> dict[str, int]:
        return self._delivery_counts("max_ge_amount_deliveries")

    # ---- общее ----

    def _get_delivery(self, table: str, key: str, key_value: int, subscription_id: int) -> MaxDelivery | None:
        row = self._conn.execute(
            f"SELECT attempt_count, last_attempt_at, delivered_at, excluded_at, exclusion_reason FROM {table} "
            f"WHERE {key} = ? AND subscription_id = ?",
            (key_value, subscription_id),
        ).fetchone()
        if row is None:
            return None
        return MaxDelivery(
            attempt_count=row[0], last_attempt_at=parse_ts(row[1]), delivered_at=parse_ts(row[2]),
            excluded_at=parse_ts(row[3]), exclusion_reason=row[4],
        )

    def _delivery_counts(self, table: str) -> dict[str, int]:
        row = self._conn.execute(
            f"SELECT SUM(delivered_at IS NOT NULL), SUM(excluded_at IS NOT NULL), "
            f"SUM(delivered_at IS NULL AND excluded_at IS NULL) FROM {table}",
        ).fetchone()
        return {"delivered": row[0] or 0, "excluded": row[1] or 0, "pending": row[2] or 0}
