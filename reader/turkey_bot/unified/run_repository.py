"""TurkeyCheckRunRepository — turkey_check_runs + turkey_provider_results
поверх SQLite (см. design report п.3/п.6 задачи "Перестроить UX Turkey
test bot"). Append-only журнал ЗАВЕРШЁННЫХ unified-проверок (ручных И
плановых мониторинг-проверок, различаются полем initiator) — используется
и для 📜 Истории, и как источник "последнего успешного результата" для
ChangeDetector (см. reader/turkey_bot/monitoring/change_detector.py).

ОТДЕЛЬНЫЕ, additive таблицы — НЕ трогают/не заменяют существующие
turkey_fine_checks/turkey_toll_checks (см. check_repository.py/
toll_check_repository.py — оставлены как есть, старый one-shot код,
который их писал, выводится из употребления, но история не теряется).

Суммы (Decimal) хранятся как TEXT (str(Decimal(...))), не REAL — тот же
приём, что и raw_response в остальных Turkey-репозиториях (никаких
float-артефактов, Decimal(text) восстанавливается точно)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from reader.turkey_bot.unified.models import (
    DebtItem,
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turkey_check_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id  INTEGER NOT NULL,
    telegram_chat_id  INTEGER NOT NULL,
    plate             TEXT NOT NULL,
    initiator         TEXT NOT NULL,
    overall_status    TEXT NOT NULL,
    total_amount      TEXT NOT NULL,
    started_at        TIMESTAMP NOT NULL,
    finished_at       TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turkey_check_runs_plate
    ON turkey_check_runs(plate, finished_at DESC);

CREATE TABLE IF NOT EXISTS turkey_provider_results (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER NOT NULL REFERENCES turkey_check_runs(id),
    provider          TEXT NOT NULL,
    status            TEXT NOT NULL,
    debt_count        INTEGER NOT NULL DEFAULT 0,
    principal_amount  TEXT,
    penalty_amount    TEXT,
    total_amount      TEXT NOT NULL,
    error_type        TEXT,
    items_snapshot    TEXT,
    checked_at        TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turkey_provider_results_run
    ON turkey_provider_results(run_id);
CREATE INDEX IF NOT EXISTS idx_turkey_provider_results_provider
    ON turkey_provider_results(provider, status);

-- Что пользователь видел на экране без сохранения собственного результата
-- провайдера (сейчас — сохранённый результат GİB в «🔎 Проверить сейчас»,
-- см. mark_seen): входит в базу сравнения мониторинга этого пользователя.
CREATE TABLE IF NOT EXISTS turkey_seen_provider_results (
    telegram_user_id    INTEGER NOT NULL,
    plate               TEXT NOT NULL,
    provider            TEXT NOT NULL,
    provider_result_id  INTEGER NOT NULL REFERENCES turkey_provider_results(id),
    seen_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (telegram_user_id, plate, provider)
);
"""

# Initiator'ы runs, результат которых считается показанным подписчику (см.
# get_last_successful_provider_result_for_subscriber) — значения задаёт
# пишущий код: "manual" — reader/turkey_bot/conversation.py::
# _INITIATOR_MANUAL, "monitoring_<slot>"/"monitoring_<slot>_retry" —
# reader/turkey_bot/monitoring/monitoring_service.py. "manager_refresh"
# (reader/turkey_bot/debt_refresh_service.py) сюда сознательно НЕ входит.
# "_" в LIKE-шаблоне экранирован — префикс сравнивается буквально.
_SUBSCRIBER_SEEN_MANUAL_INITIATOR = "manual"
_SUBSCRIBER_SEEN_MONITORING_LIKE = "monitoring\\_%"

# Проверки MAX-бота (reader/max_bot/turkey/service.py::MAX_RUN_OWNER) —
# под telegram_user_id 0. Клиентские пути Telegram их не берут: ни как
# историю, ни как точку отсчёта привязанного клиента.
_MAX_RUN_OWNER = 0

# См. get_latest_provider_results_for_plate — по ВСЕМ runs номера, без
# фильтра по владельцу/initiator; порядок — finished_at run'а (тот же, что
# у get_latest_reliable_for_owner/list_by_plate), затем id. CROSS JOIN —
# не декорация: в SQLite он фиксирует порядок join (сначала runs номера по
# idx_turkey_check_runs_plate, затем их provider results по run_id); с
# обычным JOIN планировщик берёт idx_turkey_provider_results_provider и
# перебирает ВСЕ результаты провайдера по всем номерам (~1000x медленнее
# на production-объёме, а 📊 Статистика делает такой запрос на каждый номер).
_LATEST_PROVIDER_RESULT_FOR_PLATE_SQL = (
    "SELECT pr.provider, pr.status, pr.debt_count, pr.principal_amount, pr.penalty_amount, "
    "       pr.total_amount, pr.error_type, pr.items_snapshot, pr.checked_at, r.finished_at "
    "FROM turkey_check_runs r "
    "CROSS JOIN turkey_provider_results pr ON pr.run_id = r.id "
    "WHERE r.plate = ? AND pr.provider = ? {status_filter}"
    "ORDER BY r.finished_at DESC, r.id DESC, pr.id DESC LIMIT 1"
)


_PROVIDER_RESULT_COLUMNS = (
    "pr.provider, pr.status, pr.debt_count, pr.principal_amount, pr.penalty_amount, "
    "pr.total_amount, pr.error_type, pr.items_snapshot, pr.checked_at"
)


def _user_filter(telegram_user_ids: Iterable[int] | None) -> tuple[str, tuple[int, ...]]:
    """SQL-условие "run сохранён под одним из этих пользователей"; None — без
    фильтра (по всему номеру, только для trusted-путей)."""
    if telegram_user_ids is None:
        return "", ()
    ids = tuple(dict.fromkeys(int(user_id) for user_id in telegram_user_ids))
    if not ids:
        return "AND 0 ", ()
    return f"AND r.telegram_user_id IN ({', '.join('?' * len(ids))}) ", ids


@dataclass(frozen=True)
class ProviderResultAt:
    """ProviderCheckResult вместе с finished_at его run'а — моментом, когда
    проверка завершилась (см. get_latest_provider_results_for_plate):
    именно finished_at run'а, а не ProviderCheckResult.checked_at, — тот
    же момент, что показывают 📜 История/get_latest_reliable_for_owner."""

    result: ProviderCheckResult
    finished_at: datetime


def _decimal_or_none(text: str | None) -> Decimal | None:
    return Decimal(text) if text is not None else None


def _item_to_dict(item: DebtItem) -> dict[str, str | None]:
    row = {"reference": item.reference, "amount": str(item.amount), "description": item.description}
    if item.operator is not None:
        # Только у строк KGM с 28.12.2026: снимки других провайдеров и
        # прежние снимки остаются байт-в-байт прежними.
        row["operator"] = item.operator
    return row


def _items_to_json(items: tuple[DebtItem, ...]) -> str:
    return json.dumps([_item_to_dict(i) for i in items], ensure_ascii=False)


def _items_from_json(raw: str | None) -> tuple[DebtItem, ...]:
    if not raw:
        return ()
    return tuple(
        DebtItem(
            reference=row["reference"], amount=Decimal(row["amount"]), description=row["description"],
            operator=row.get("operator"),
        )
        for row in json.loads(raw)
    )


class TurkeyCheckRunRepository:
    def __init__(self, db_path: Path | str):
        is_memory = db_path == ":memory:"
        self._path = db_path if is_memory else Path(db_path)
        if not is_memory:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path))
        if not is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def save(
        self, result: UnifiedCheckResult, *,
        telegram_user_id: int, telegram_chat_id: int, initiator: str,
    ) -> int:
        cursor = self._conn.execute(
            "INSERT INTO turkey_check_runs "
            "(telegram_user_id, telegram_chat_id, plate, initiator, overall_status, "
            " total_amount, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                telegram_user_id, telegram_chat_id, result.plate, initiator,
                result.overall_status.value, str(result.total_amount),
                result.started_at.isoformat(), result.finished_at.isoformat(),
            ),
        )
        run_id = cursor.lastrowid
        for provider_result in result.providers:
            self._conn.execute(
                "INSERT INTO turkey_provider_results "
                "(run_id, provider, status, debt_count, principal_amount, penalty_amount, "
                " total_amount, error_type, items_snapshot, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id, provider_result.provider, provider_result.status.value,
                    provider_result.debt_count,
                    str(provider_result.principal_amount) if provider_result.principal_amount is not None else None,
                    str(provider_result.penalty_amount) if provider_result.penalty_amount is not None else None,
                    str(provider_result.total_amount), provider_result.error_type,
                    _items_to_json(provider_result.items), provider_result.checked_at.isoformat(),
                ),
            )
        self._conn.commit()
        return run_id

    def _row_to_provider_result(self, row) -> ProviderCheckResult:
        (provider, status, debt_count, principal, penalty, total,
         error_type, items_snapshot, checked_at) = row
        return ProviderCheckResult(
            provider=provider, status=ProviderStatus(status), debt_count=debt_count,
            principal_amount=_decimal_or_none(principal), penalty_amount=_decimal_or_none(penalty),
            total_amount=Decimal(total), items=_items_from_json(items_snapshot),
            error_type=error_type, checked_at=datetime.fromisoformat(checked_at),
        )

    def get_run(self, run_id: int) -> UnifiedCheckResult | None:
        run_row = self._conn.execute(
            "SELECT plate, overall_status, total_amount, started_at, finished_at "
            "FROM turkey_check_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            return None
        plate, overall_status, total_amount, started_at, finished_at = run_row
        provider_rows = self._conn.execute(
            "SELECT provider, status, debt_count, principal_amount, penalty_amount, "
            "total_amount, error_type, items_snapshot, checked_at "
            "FROM turkey_provider_results WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        return UnifiedCheckResult(
            plate=plate, overall_status=OverallStatus(overall_status), total_amount=Decimal(total_amount),
            started_at=datetime.fromisoformat(started_at), finished_at=datetime.fromisoformat(finished_at),
            providers=tuple(self._row_to_provider_result(row) for row in provider_rows),
        )

    def get_run_for_users(
        self, run_id: int, *, plate: str, telegram_user_ids: Iterable[int] | None,
    ) -> UnifiedCheckResult | None:
        """Проверка run_id, только если она этого номера и сохранена под
        одним из этих пользователей (None — любая проверка номера, только
        trusted-пути): «📋 Подробнее» не откроет чужую проверку по
        подделанному callback."""
        user_filter, ids = _user_filter(telegram_user_ids)
        row = self._conn.execute(
            f"SELECT r.id FROM turkey_check_runs r WHERE r.id = ? AND r.plate = ? {user_filter}",
            (run_id, plate, *ids),
        ).fetchone()
        return self.get_run(row[0]) if row is not None else None

    def list_by_plate(self, plate: str, *, limit: int = 10) -> list[UnifiedCheckResult]:
        """Последние `limit` завершённых проверок этого номера, НОВЫЕ
        первыми (см. design report п.7: 📜 История) — вне зависимости от
        initiator (ручные и плановые проверки — одна общая лента)."""
        run_ids = [
            row[0] for row in self._conn.execute(
                "SELECT id FROM turkey_check_runs WHERE plate = ? "
                "ORDER BY finished_at DESC, id DESC LIMIT ?",
                (plate, limit),
            ).fetchall()
        ]
        results = [self.get_run(run_id) for run_id in run_ids]
        return [r for r in results if r is not None]

    def list_by_plate_for_users(
        self, plate: str, telegram_user_ids: Iterable[int], *, limit: int = 10,
    ) -> list[UnifiedCheckResult]:
        """Как list_by_plate, но только runs, сохранённые под этими
        пользователями (сам пользователь и якоря его подтверждённых
        привязок) — 📜 История обычного пользователя не показывает чужие
        проверки того же номера."""
        user_filter, ids = _user_filter(telegram_user_ids)
        run_ids = [
            row[0] for row in self._conn.execute(
                f"SELECT r.id FROM turkey_check_runs r WHERE r.plate = ? {user_filter}"
                "ORDER BY r.finished_at DESC, r.id DESC LIMIT ?",
                (plate, *ids, limit),
            ).fetchall()
        ]
        results = [self.get_run(run_id) for run_id in run_ids]
        return [r for r in results if r is not None]

    def latest_successful_provider_result(
        self, plate: str, provider: str, *, telegram_user_ids: Iterable[int] | None,
        before: datetime | None = None,
    ) -> tuple[int, ProviderResultAt] | None:
        """(id, результат) последнего УСПЕШНОГО ответа провайдера по номеру
        среди runs этих пользователей (None — по всему номеру, только
        trusted-пути); порядок — как у get_latest_provider_results_for_plate.
        Для сохранённого результата GİB в «🔎 Проверить сейчас» и последних
        известных данных провайдера, который в проверке не ответил.
        before — не позже этого момента (экран сохранённой проверки:
        «📋 Подробнее» / «⬅️ Назад» показывают данные на момент той
        проверки, а не появившиеся позже)."""
        user_filter, ids = _user_filter(telegram_user_ids)
        before_filter, before_args = "", ()
        if before is not None:
            before_filter, before_args = "AND r.finished_at <= ? ", (before.astimezone(timezone.utc).isoformat(),)
        row = self._conn.execute(
            f"SELECT pr.id, {_PROVIDER_RESULT_COLUMNS}, r.finished_at "
            "FROM turkey_check_runs r CROSS JOIN turkey_provider_results pr ON pr.run_id = r.id "
            f"WHERE r.plate = ? AND pr.provider = ? AND pr.status != 'error' {before_filter}{user_filter}"
            "ORDER BY r.finished_at DESC, r.id DESC, pr.id DESC LIMIT 1",
            (plate, provider, *before_args, *ids),
        ).fetchone()
        if row is None:
            return None
        result_id, *rest = row
        return result_id, self._row_to_result_at(rest)

    def mark_seen(self, *, telegram_user_id: int, plate: str, provider: str, provider_result_id: int) -> None:
        """Пользователь увидел этот результат провайдера на экране, хотя его
        собственная проверка результата провайдера не сохранила (сохранённый
        GİB в «🔎 Проверить сейчас», последние известные данные Avrasya/KGM,
        которые в ней не ответили): так же, как прежде его ручная проверка,
        это входит в его базу сравнения мониторинга (см.
        get_last_successful_provider_result_for_subscriber) — первая плановая
        проверка не пришлёт виденный долг как новый.

        Отметка только растёт: более старый результат (например, после
        отвязки клиента пользователь видит свою давнюю проверку) её не
        заменяет — иначе виденный долг снова пришёл бы как изменение."""
        new = self._conn.execute(
            "SELECT checked_at FROM turkey_provider_results WHERE id = ?", (provider_result_id,),
        ).fetchone()
        if new is None:
            return
        current = self._conn.execute(
            "SELECT pr.checked_at FROM turkey_seen_provider_results s "
            "JOIN turkey_provider_results pr ON pr.id = s.provider_result_id "
            "WHERE s.telegram_user_id = ? AND s.plate = ? AND s.provider = ?",
            (telegram_user_id, plate, provider),
        ).fetchone()
        if current is not None and datetime.fromisoformat(current[0]) >= datetime.fromisoformat(new[0]):
            return
        self._conn.execute(
            "INSERT INTO turkey_seen_provider_results (telegram_user_id, plate, provider, provider_result_id) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(telegram_user_id, plate, provider) DO UPDATE SET "
            "provider_result_id = excluded.provider_result_id, seen_at = CURRENT_TIMESTAMP",
            (telegram_user_id, plate, provider, provider_result_id),
        )
        self._conn.commit()

    def get_latest_for_owner(
        self, *, plate: str, telegram_user_id: int,
    ) -> UnifiedCheckResult | None:
        """Последний ЗАВЕРШЁННЫЙ unified-check ИМЕННО этого владельца этой
        машины (см. задачу "manager/trusted Search" п.9: "переиспользовать
        существующую production unified-total business logic" — читает уже
        сохранённый UnifiedCheckResult как есть, никакой новой проверки не
        запускает и ничего не пересчитывает). В отличие от list_by_plate()
        выше (только plate, БЕЗ фильтра по владельцу — течёт между
        разными пользователями одного car_number), здесь ОБЯЗАТЕЛЬНО и
        plate, И telegram_user_id — turkey_check_runs не имеет FK на
        turkey_bot_user_cars (см. модуль docstring), пишущий код (ручная
        проверка/плановый мониторинг) всегда сохраняет ИМЕННО владельца
        (см. conversation.py::_run_manual_check/monitoring_service.py),
        поэтому (plate, telegram_user_id) — корректный составной ключ для
        "последний результат для конкретной строки turkey_bot_user_cars".
        None — для этой пары ещё не было ни одной проверки."""
        row = self._conn.execute(
            "SELECT id FROM turkey_check_runs WHERE plate = ? AND telegram_user_id = ? "
            "ORDER BY finished_at DESC, id DESC LIMIT 1",
            (plate, telegram_user_id),
        ).fetchone()
        if row is None:
            return None
        return self.get_run(row[0])

    def get_latest_reliable_for_owner(
        self, *, plate: str, telegram_user_id: int,
    ) -> tuple[OverallStatus, Decimal, datetime] | None:
        """(overall_status, total_amount, finished_at) последнего
        ДОСТОВЕРНОГО (overall_status != ERROR) unified-check ИМЕННО этого
        владельца этой машины — см. задачу "доработать 📊 Статистика
        Turkey bot" п.4: "ERROR не должен стирать последнее известное
        состояние" (тот же принцип, что и get_last_successful_provider_
        result ниже, но на уровне ВСЕГО run, а не одного provider — для
        Статистики достаточно уже готового authoritative total_amount,
        детализация по provider не нужна, см. задачу п.6: "не суммируй
        провайдеров сам"). (plate, telegram_user_id) — тот же составной
        ключ, что и у get_latest_for_owner (manager/trusted Search) — turkey_
        check_runs не имеет FK на turkey_bot_user_cars, пишущий код всегда
        сохраняет владельца явно. None — ни одной ДОСТОВЕРНОЙ проверки для
        этой пары ещё не было (либо вообще ни одной, либо все были ERROR)."""
        row = self._conn.execute(
            "SELECT overall_status, total_amount, finished_at FROM turkey_check_runs "
            "WHERE plate = ? AND telegram_user_id = ? AND overall_status != 'error' "
            "ORDER BY finished_at DESC, id DESC LIMIT 1",
            (plate, telegram_user_id),
        ).fetchone()
        if row is None:
            return None
        overall_status, total_amount, finished_at = row
        return OverallStatus(overall_status), Decimal(total_amount), datetime.fromisoformat(finished_at)

    def get_last_successful_provider_result(
        self, plate: str, provider: str,
    ) -> ProviderCheckResult | None:
        """Последний НЕ-ERROR результат конкретного провайдера для этого
        номера (см. design report решение п.10/change_detector.py:
        "если предыдущий successful result HAS_DEBT, а текущий provider
        ERROR — не считать, что долг исчез" — базой для сравнения всегда
        служит последний УСПЕШНЫЙ результат, не последний run).

        По ВСЕМ runs номера, без фильтра по владельцу — поэтому мониторинг
        больше НЕ использует его как baseline (см.
        get_last_successful_provider_result_for_subscriber ниже)."""
        row = self._conn.execute(
            "SELECT pr.provider, pr.status, pr.debt_count, pr.principal_amount, pr.penalty_amount, "
            "       pr.total_amount, pr.error_type, pr.items_snapshot, pr.checked_at "
            "FROM turkey_provider_results pr "
            "JOIN turkey_check_runs r ON r.id = pr.run_id "
            "WHERE r.plate = ? AND pr.provider = ? AND pr.status != 'error' "
            "ORDER BY pr.checked_at DESC, pr.id DESC LIMIT 1",
            (plate, provider),
        ).fetchone()
        return self._row_to_provider_result(row) if row is not None else None

    def get_last_successful_provider_result_for_subscriber(
        self, plate: str, provider: str, *, telegram_user_id: int,
    ) -> ProviderCheckResult | None:
        """Baseline ChangeDetector'а для ОДНОГО подписчика мониторинга (см.
        задачу "TR-0a: база сравнения по подписчику") — как
        get_last_successful_provider_result() выше (последний НЕ-ERROR
        результат провайдера), но ТОЛЬКО среди runs, результат которых
        считается показанным ЭТОМУ telegram_user_id: его собственный
        плановый мониторинг/retry (изменения по нему отправлялись ему) и
        его собственная ручная "🔎 Проверить сейчас" (он видел результат
        на экране — прежняя семантика: после неё плановый прогон не
        повторяет то же самое).

        НЕ считаются baseline (production-находка: plate-wide baseline
        "съедал" изменения, и владелец не получал уведомление о новом
        долге):
        - чужие runs того же номера — ручная проверка менеджера/другого
          пользователя, мониторинг ДРУГОГО подписчика этого номера (в том
          числе в том же батче, раньше в очереди);
        - manager_refresh — сохраняется под telegram_user_id владельца
          (см. debt_refresh_service.py), но владелец этот результат не видел.

        Известное ограничение, которое этот метод НЕ закрывает: run
        мониторинга сохраняется ДО отправки уведомления (см.
        monitoring_service.py::_check_one/_run_retry), поэтому если send
        упал, изменение всё равно считается показанным — это отдельная
        задача (надёжная доставка с повторами).

        Плюс результат, который пользователь видел на экране без собственной
        проверки провайдера (см. mark_seen) — берётся более новый из двух.

        Только чтение; схема/данные turkey_check_runs не меняются."""
        row = self._conn.execute(
            "SELECT pr.provider, pr.status, pr.debt_count, pr.principal_amount, pr.penalty_amount, "
            "       pr.total_amount, pr.error_type, pr.items_snapshot, pr.checked_at "
            "FROM turkey_provider_results pr "
            "JOIN turkey_check_runs r ON r.id = pr.run_id "
            "WHERE r.plate = ? AND r.telegram_user_id = ? "
            "  AND (r.initiator = ? OR r.initiator LIKE ? ESCAPE '\\') "
            "  AND pr.provider = ? AND pr.status != 'error' "
            "ORDER BY pr.checked_at DESC, pr.id DESC LIMIT 1",
            (
                plate, telegram_user_id,
                _SUBSCRIBER_SEEN_MANUAL_INITIATOR, _SUBSCRIBER_SEEN_MONITORING_LIKE,
                provider,
            ),
        ).fetchone()
        seen = self._conn.execute(
            f"SELECT {_PROVIDER_RESULT_COLUMNS} FROM turkey_seen_provider_results s "
            "JOIN turkey_provider_results pr ON pr.id = s.provider_result_id "
            "WHERE s.telegram_user_id = ? AND s.plate = ? AND s.provider = ? AND pr.status != 'error'",
            (telegram_user_id, plate, provider),
        ).fetchone()
        candidates = [self._row_to_provider_result(r) for r in (row, seen) if r is not None]
        if not candidates:
            return None
        # max() берёт первый из равных — при равном времени остаётся собственный run.
        return max(candidates, key=lambda result: result.checked_at)

    # ---- Точка отсчёта привязанного клиента (см. reader/turkey_bot/
    # client_links.py) — только чтение, по id строк turkey_provider_results ----

    def latest_successful_provider_result_id(self, plate: str, provider: str) -> int | None:
        """id последнего НЕ-ERROR результата провайдера по номеру (любой
        владелец/initiator — состояние машины), тот же порядок, что и у
        get_latest_provider_results_for_plate."""
        row = self._conn.execute(
            "SELECT pr.id FROM turkey_check_runs r CROSS JOIN turkey_provider_results pr ON pr.run_id = r.id "
            "WHERE r.plate = ? AND pr.provider = ? AND pr.status != 'error' "
            f"AND r.telegram_user_id != {_MAX_RUN_OWNER} "
            "ORDER BY r.finished_at DESC, r.id DESC, pr.id DESC LIMIT 1",
            (plate, provider),
        ).fetchone()
        return row[0] if row else None

    def get_latest_reliable_run_for_plate(self, plate: str) -> UnifiedCheckResult | None:
        """Последняя ПОЛНАЯ проверка номера без ошибок (has_debt/no_debt, все
        три провайдера, не 5-минутный retry с частью провайдеров) —
        «последнее надёжное состояние»; ERROR/PARTIAL не выдаются за состояние."""
        row = self._conn.execute(
            "SELECT r.id FROM turkey_check_runs r WHERE r.plate = ? "
            f"AND r.telegram_user_id != {_MAX_RUN_OWNER} "
            "AND r.overall_status IN ('has_debt', 'no_debt') "
            "AND r.initiator NOT LIKE '%\\_retry' ESCAPE '\\' "
            "AND (SELECT COUNT(DISTINCT pr.provider) FROM turkey_provider_results pr "
            "     WHERE pr.run_id = r.id AND pr.provider IN ('gib', 'avrasya', 'kgm')) = 3 "
            "ORDER BY r.finished_at DESC, r.id DESC LIMIT 1",
            (plate,),
        ).fetchone()
        return self.get_run(row[0]) if row else None

    def provider_result_ids_for_run(self, run_id: int) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT provider, id FROM turkey_provider_results WHERE run_id = ? ORDER BY id", (run_id,),
        ).fetchall()
        return {provider: result_id for provider, result_id in rows}

    def get_provider_result(self, result_id: int) -> ProviderCheckResult | None:
        row = self._conn.execute(
            "SELECT provider, status, debt_count, principal_amount, penalty_amount, total_amount, "
            "error_type, items_snapshot, checked_at FROM turkey_provider_results WHERE id = ?",
            (result_id,),
        ).fetchone()
        return self._row_to_provider_result(row) if row is not None else None

    def get_latest_provider_results_for_plate(
        self, plate: str, provider: str,
    ) -> tuple[ProviderResultAt | None, ProviderResultAt | None]:
        """(последняя попытка, последний успешный результат) провайдера по
        НОМЕРУ — см. задачу "Turkey debt list: последний успешный результат
        отдельно по каждому провайдеру и госномеру". По ВСЕМ runs номера:
        любой владелец, любой initiator (manual/monitoring_*/
        manager_refresh), включая monitoring retry с подмножеством
        провайдеров — номер = одна физическая машина, долг GİB/KGM —
        свойство номера, а не владельца.

        Последняя попытка — любой статус, в том числе ERROR; последний
        успешный — status != 'error' (HAS_DEBT или NO_DEBT: успешная
        проверка без долга ЗАМЕНЯЕТ более старый долг этого провайдера).
        Если последняя попытка успешна, оба элемента — один и тот же
        результат. None — у номера ещё не было ни одной попытки / ни одного
        успешного ответа этого провайдера.

        Для manager-статистики (см. reader/turkey_bot/
        statistics_service.py::get_debt_rows, trusted-пути) и внутренних
        расчётов без показа обычному пользователю (место номера в очереди
        GİB, итог "🔄 Проверить авто с задолженностью"): результат собран по
        всем владельцам номера и НИКОГДА не должен попадать в self-service
        ответы обычного пользователя (сохранённый GİB в «🔎 Проверить
        сейчас» — см. latest_successful_provider_result с фильтром по
        пользователям). Только чтение."""
        last_attempt = self._conn.execute(
            _LATEST_PROVIDER_RESULT_FOR_PLATE_SQL.format(status_filter=""), (plate, provider),
        ).fetchone()
        last_success = self._conn.execute(
            _LATEST_PROVIDER_RESULT_FOR_PLATE_SQL.format(status_filter="AND pr.status != 'error' "),
            (plate, provider),
        ).fetchone()
        return self._row_to_result_at(last_attempt), self._row_to_result_at(last_success)

    def _row_to_result_at(self, row) -> ProviderResultAt | None:
        if row is None:
            return None
        *provider_row, finished_at = row
        return ProviderResultAt(
            result=self._row_to_provider_result(provider_row), finished_at=datetime.fromisoformat(finished_at),
        )

    def count_total(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM turkey_check_runs").fetchone()[0]

    def count_by_overall_status(self, status: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM turkey_check_runs WHERE overall_status = ?", (status,),
        ).fetchone()[0]

    def count_by_initiator(self, initiator: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM turkey_check_runs WHERE initiator = ?", (initiator,),
        ).fetchone()[0]

    def count_by_initiator_prefix(self, prefix: str) -> int:
        """Например prefix='monitoring_' считает И monitoring_13:00, И
        monitoring_21:00 одним запросом (см. TurkeyStatisticsService)."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM turkey_check_runs WHERE initiator LIKE ? || '%'", (prefix,),
        ).fetchone()[0]

    def count_provider_status(self, provider: str, status: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM turkey_provider_results WHERE provider = ? AND status = ?",
            (provider, status),
        ).fetchone()[0]

    def count_since(self, since: datetime) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM turkey_check_runs WHERE finished_at >= ?",
            (since.astimezone(timezone.utc).isoformat(),),
        ).fetchone()
        return row[0]

    def close(self) -> None:
        self._conn.close()
