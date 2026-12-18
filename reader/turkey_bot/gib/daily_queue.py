"""Суточный бюджет запросов GİB и очередь планового мониторинга.

Решение владельца (29.11.2026, «Новая очередь мониторинга GİB: 100 запросов
в сутки»):
  - DAILY_REQUEST_LIMIT (100) запросов GİB за стамбульские сутки — жёсткий
    максимум, только для автоматического мониторинга;
  - ручные проверки клиентов и менеджеров («🔎 Проверить сейчас», «🔄
    Проверить авто с задолженностью») GİB не запрашивают вовсе: показывают
    последний сохранённый результат с датой (см. unified/check_service.py —
    вне планового прохода GİB не запрашивается, даже если вызвать);
  - 10 запросов — защитный запас: код его не расходует (ни один путь не
    тратит больше DAILY_REQUEST_LIMIT); остальная часть наблюдаемого лимита
    GİB (~200 в сутки, см. rate_limit.py) намеренно не используется.

Единица учёта — попытка проверки GİB: загрузка CAPTCHA и отправка формы
(отправку формы GİB и считает в своём лимите 200). Списывается ДО первого
HTTP-обращения попытки, поэтому расходуется и неуспешной попыткой: ошибка
связи, таймаут, отклонённая CAPTCHA, HTTP 429, непонятный ответ. Счётчик —
строка turkey_gib_daily_budget на стамбульские сутки: переживает
перезапуск, а списание — один условный UPDATE (used < limit), поэтому
параллельные потребители (в том числе другой процесс на той же БД) не
превысят лимит.

Очередь — turkey_gib_queue, одна строка на номер (PRIMARY KEY plate: второй
очереди/второго мониторинга для одного номера не бывает, сколько бы
подписок на него ни было): время последней успешной проверки GİB, время и
стамбульские сутки последней попытки планового прохода, число неудачных
попыток подряд. Порядок на сутки (order_queue):
  1. номер, который сегодня уже пробовали плановым проходом, сегодня больше
     не запрашивается;
  2. первыми — номера без успешной проверки (новые), затем — с самой давней
     успешной проверкой. Номер, до которого не дошла очередь или чья
     проверка один раз закончилась ошибкой, сохраняет своё старое время
     успеха и поэтому завтра идёт в начале очереди;
  3. номер, у которого GİB не удалось проверить несколько суток подряд
     (failures_in_row > PRIORITY_RETRY_FAILURES), встаёт по времени своей
     последней попытки — как будто его только что обслужили: одна
     проблемная машина не может каждый день занимать начало очереди и
     вытеснять остальные, но и не выпадает — она идёт по кругу вместе со
     всеми. Каждая обслуженная машина уходит в конец, поэтому любая
     ожидающая машина рано или поздно оказывается первой (нет голодания).

Время последней успешной проверки для номера, впервые попавшего в очередь,
берётся из уже сохранённой истории проверок (см. monitoring_service.py), так
что первый проход после выкладки начинает с давно не проверенных машин.

Резерв MAX (решение владельца 18.12.2026): до MAX_GIB_RESERVE попыток из тех
же DAILY_REQUEST_LIMIT — номерам, на которые подписаны только в MAX, в начале
прохода (GibDailyBudget.reserve_for). Лимит и интервал не меняются; что
резерв не израсходовал, достаётся номерам Telegram в том же проходе. Резерв —
на стамбульские сутки, а не на проход: израсходованное им хранится в
turkey_gib_max_reserve, и повторный проход в те же сутки (рестарт процесса в
минуту прохода) получает только остаток.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

from reader.turkey_bot.gib.rate_limit import QUOTA_TZ

logger = logging.getLogger(__name__)

DAILY_REQUEST_LIMIT = 100
# Резерв попыток GİB в сутки для ожидающих номеров только MAX-подписчиков —
# внутри DAILY_REQUEST_LIMIT (см. модуль docstring).
MAX_GIB_RESERVE = 5
# Попыток GİB на одну машину за плановый проход. Журнал с 01.11 (2545
# плановых проверок GİB): 84 % — с первой попытки, максимум — 5 попыток.
SCHEDULED_MAX_ATTEMPTS_PER_CAR = 5
# Сколько неудачных суток подряд машина сохраняет приоритет (см. order_queue).
PRIORITY_RETRY_FAILURES = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turkey_gib_daily_budget (
    quota_day   TEXT PRIMARY KEY,
    used        INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS turkey_gib_max_reserve (
    quota_day   TEXT PRIMARY KEY,
    used        INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS turkey_gib_queue (
    plate             TEXT PRIMARY KEY,
    last_success_at   TIMESTAMP,
    last_attempt_at   TIMESTAMP,
    last_attempt_day  TEXT,
    failures_in_row   INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def quota_day(moment: datetime) -> str:
    """Стамбульские сутки момента (YYYY-MM-DD) — те же, по которым GİB
    сбрасывает свой лимит (см. rate_limit.py)."""
    return moment.astimezone(QUOTA_TZ).date().isoformat()


def _connect(db_path: Path | str) -> sqlite3.Connection:
    is_memory = db_path == ":memory:"
    path = db_path if is_memory else Path(db_path)
    if not is_memory:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if not is_memory:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class GibDailyBudget:
    """Суточный счётчик попыток GİB (см. модуль docstring)."""

    def __init__(
        self, db_path: Path | str, *, daily_limit: int = DAILY_REQUEST_LIMIT,
        clock: Callable[[], datetime] = _utcnow,
    ):
        self._conn = _connect(db_path)
        self._limit = daily_limit
        self._clock = clock
        # Временный потолок счётчика суток (reserve_for); None — только лимит.
        self._ceiling: int | None = None

    @property
    def daily_limit(self) -> int:
        return self._limit

    def _cap(self) -> int:
        return self._limit if self._ceiling is None else min(self._limit, self._ceiling)

    @contextmanager
    def reserve_for(self, attempts: int) -> Iterator[None]:
        """Резерв номеров MAX в начале прохода (см. модуль docstring): пока
        действует, списать можно не больше того, что осталось от attempts на
        эти стамбульские сутки (резерв, уже израсходованный в них, не
        возвращается), — и, как всегда, не больше суточного лимита. Попытки,
        списанные внутри, учитываются как резерв суток."""
        previous = self._ceiling
        left = max(0, attempts - self.reserve_used_today())
        self._ceiling = self.used_today() + left
        try:
            yield
        finally:
            self._ceiling = previous

    def reserve_used_today(self) -> int:
        row = self._conn.execute(
            "SELECT used FROM turkey_gib_max_reserve WHERE quota_day = ?", (quota_day(self._clock()),),
        ).fetchone()
        return row[0] if row else 0

    def try_consume(self) -> bool:
        """Списать одну попытку за текущие стамбульские сутки. False — лимит
        исчерпан: попытку делать нельзя."""
        day = quota_day(self._clock())
        cap = self._cap()
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO turkey_gib_daily_budget (quota_day, used) VALUES (?, 0)", (day,),
            )
            cursor = self._conn.execute(
                "UPDATE turkey_gib_daily_budget SET used = used + 1, updated_at = CURRENT_TIMESTAMP "
                "WHERE quota_day = ? AND used < ?",
                (day, cap),
            )
            if cursor.rowcount == 1 and self._ceiling is not None:
                # Потолок ставит только reserve_for (резерв MAX). Та же
                # транзакция: попытка резерва учтена ровно один раз.
                self._conn.execute(
                    "INSERT INTO turkey_gib_max_reserve (quota_day, used) VALUES (?, 1) "
                    "ON CONFLICT (quota_day) DO UPDATE SET used = used + 1, updated_at = CURRENT_TIMESTAMP",
                    (day,),
                )
        if cursor.rowcount != 1:
            if cap < self._limit:
                logger.info("GİB daily budget: резерв MAX на сутки %s израсходован", day)
            else:
                logger.info("GİB daily budget: лимит %d запросов на сутки %s исчерпан", self._limit, day)
            return False
        return True

    def used_today(self) -> int:
        row = self._conn.execute(
            "SELECT used FROM turkey_gib_daily_budget WHERE quota_day = ?", (quota_day(self._clock()),),
        ).fetchone()
        return row[0] if row else 0

    def remaining_today(self) -> int:
        return max(0, self._cap() - self.used_today())

    def close(self) -> None:
        self._conn.close()


@dataclass(frozen=True)
class GibQueueEntry:
    plate: str
    last_success_at: datetime | None
    last_attempt_at: datetime | None
    last_attempt_day: str | None
    failures_in_row: int

    def due_at(self) -> datetime | None:
        """Ключ очереди (меньше — раньше, None — самый первый), см. order_queue."""
        if self.failures_in_row > PRIORITY_RETRY_FAILURES and self.last_attempt_at is not None:
            return self.last_attempt_at
        return self.last_success_at


def order_queue(entries: Iterable[GibQueueEntry], *, today: str) -> list[GibQueueEntry]:
    """Номера, которые сегодня можно запросить, в порядке очереди (см.
    модуль docstring). Номер, уже пробованный плановым проходом в сутки
    today, не включается."""
    eligible = [entry for entry in entries if entry.last_attempt_day != today]

    def key(entry: GibQueueEntry) -> tuple[bool, datetime, str]:
        due = entry.due_at()
        return due is not None, due or _EPOCH, entry.plate

    return sorted(eligible, key=key)


class GibCheckQueue:
    """Очередь планового мониторинга GİB (см. модуль docstring)."""

    def __init__(self, db_path: Path | str):
        self._conn = _connect(db_path)

    def ensure(self, plates: Iterable[str], *, seed_last_success: Callable[[str], datetime | None]) -> None:
        """Ставит в очередь номера, которых в ней ещё нет; время последней
        успешной проверки — из уже сохранённой истории (seed_last_success)."""
        known = {row[0] for row in self._conn.execute("SELECT plate FROM turkey_gib_queue")}
        missing = [plate for plate in dict.fromkeys(plates) if plate not in known]
        if not missing:
            return
        with self._conn:
            for plate in missing:
                seeded = seed_last_success(plate)
                self._conn.execute(
                    "INSERT OR IGNORE INTO turkey_gib_queue (plate, last_success_at) VALUES (?, ?)",
                    (plate, seeded.astimezone(timezone.utc).isoformat() if seeded else None),
                )

    def entries(self, plates: Iterable[str]) -> list[GibQueueEntry]:
        wanted = set(plates)
        rows = self._conn.execute(
            "SELECT plate, last_success_at, last_attempt_at, last_attempt_day, failures_in_row FROM turkey_gib_queue",
        ).fetchall()
        return [
            GibQueueEntry(
                plate=plate, last_success_at=_parse(success), last_attempt_at=_parse(attempt),
                last_attempt_day=day, failures_in_row=failures,
            )
            for plate, success, attempt, day, failures in rows
            if plate in wanted
        ]

    def plan(
        self, plates: Iterable[str], *, now: datetime, seed_last_success: Callable[[str], datetime | None],
    ) -> list[GibQueueEntry]:
        """Очередь на сутки now для этих номеров (см. order_queue)."""
        plates = list(dict.fromkeys(plates))
        self.ensure(plates, seed_last_success=seed_last_success)
        return order_queue(self.entries(plates), today=quota_day(now))

    def record_success(self, plate: str, *, at: datetime, day: str | None = None) -> None:
        """day — стамбульские сутки прохода (по умолчанию — сутки at): попытка
        относится к суткам, из чьего лимита она списана."""
        moment = at.astimezone(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                "UPDATE turkey_gib_queue SET last_success_at = ?, last_attempt_at = ?, last_attempt_day = ?, "
                "failures_in_row = 0, updated_at = CURRENT_TIMESTAMP WHERE plate = ?",
                (moment, moment, day or quota_day(at), plate),
            )

    def record_failure(self, plate: str, *, at: datetime, day: str | None = None) -> None:
        """Ошибка проверки — не успешная проверка: время успеха не меняется."""
        with self._conn:
            self._conn.execute(
                "UPDATE turkey_gib_queue SET last_attempt_at = ?, last_attempt_day = ?, "
                "failures_in_row = failures_in_row + 1, updated_at = CURRENT_TIMESTAMP WHERE plate = ?",
                (at.astimezone(timezone.utc).isoformat(), day or quota_day(at), plate),
            )

    def close(self) -> None:
        self._conn.close()


def refuse_standalone_gib_requests(tool: str) -> NoReturn:
    """Разработческие скрипты и тестовый клон обращаются к GİB мимо общего
    суточного лимита — поэтому к GİB они больше не обращаются вовсе."""
    print(
        f"{tool}: запросы к GİB отключены — GİB запрашивается только плановой очередью "
        f"turkeybot (до {DAILY_REQUEST_LIMIT} запросов в сутки).",
        file=sys.stderr,
    )
    raise SystemExit(2)
