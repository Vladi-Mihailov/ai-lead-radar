"""Правило владельца 01.12.2026 «ранее обнаруженного неоплаченного штрафа нет
в достоверной полной проверке police.ge — он оплачен»: разовый перевод уже
накопленных случаев (FineStatusTracker.backfill_absence_payments и
scripts/georgia_absence_paid_backfill.py) — без запросов к police.ge, без
уведомлений, идемпотентно, с историей квитанции. Номера синтетические."""

import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.fines.payment_status import (
    PAYMENT_NEEDS_REVIEW,
    PAYMENT_PAID,
    PAYMENT_UNPAID,
    PRESENCE_GONE,
    PRESENCE_LISTED,
    PRESENCE_MISSING,
    PRESENCE_UNVERIFIED,
    SOURCE_ABSENT,
    FineStatusRepository,
    FineStatusTracker,
)
from scripts import georgia_absence_paid_backfill as script

_T0 = datetime(2026, 11, 19, 11, 46)
_NOW = datetime(2026, 12, 1, 18, 0)


def _insert(repository, car, protocol, *, amount, presence, payment=PAYMENT_UNPAID, missing_since=None,
            gone_at=None, last_listed_at=_T0 - timedelta(days=3)):
    status = repository.insert_listed(car_number=car, protocol_no=protocol, amount=amount, at=_T0 - timedelta(days=40),
                                      source="check")
    repository._conn.execute(
        "UPDATE georgia_fine_status SET presence = ?, payment_status = ?, missing_since = ?, gone_at = ?, "
        "last_listed_at = ? WHERE id = ?",
        (presence, payment, missing_since, gone_at, last_listed_at.strftime("%Y-%m-%d %H:%M:%S"), status.id),
    )
    repository._conn.commit()
    return status.id


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "users.db"
    repository = FineStatusRepository(path)
    ids = {
        # ⏳, не найденный новой полной проверкой 01.12 (как A550OH161)
        "unverified_absent": _insert(repository, "AA001AA", "U1", amount=50, presence=PRESENCE_UNVERIFIED,
                                     missing_since="2026-12-01 14:05:52"),
        # ⏳ без новой проверки — нужна проверка, не трогать
        "unverified_unchecked": _insert(repository, "BB002BB", "U2", amount=50, presence=PRESENCE_UNVERIFIED),
        # 🔴 не найден один раз
        "missing": _insert(repository, "CC003CC", "M1", amount=100, presence=PRESENCE_MISSING,
                           missing_since="2026-12-01 14:12:11"),
        # ⚪ после двух отсутствий; первое — раньше gone_at
        "gone": _insert(repository, "DD004DD", "G1", amount=None, presence=PRESENCE_GONE,
                        missing_since="2026-11-19 03:00:00", gone_at="2026-11-19 15:47:35"),
        # 🟡 ⚪ — тоже неоплаченный
        "gone_review": _insert(repository, "DD004DD", "G2", amount=40, presence=PRESENCE_GONE,
                               payment=PAYMENT_NEEDS_REVIEW, gone_at="2026-11-28 19:07:56"),
        # 🔴 в базе полиции — долг, не трогать
        "listed": _insert(repository, "EE005EE", "L1", amount=70, presence=PRESENCE_LISTED),
        # 🟢 менеджера, ⚪ — ранее оплаченные не меняются
        "manager_paid": _insert(repository, "FF006FF", "P1", amount=30, presence=PRESENCE_GONE,
                                payment=PAYMENT_PAID, gone_at="2026-11-25 10:00:00"),
    }
    repository._conn.execute(
        "CREATE TABLE georgia_fine_payable_amounts (car_number TEXT, protocol_no TEXT, amount REAL)",
    )
    repository._conn.execute("INSERT INTO georgia_fine_payable_amounts VALUES ('CC003CC', 'M1', 300)")
    repository._conn.execute("INSERT INTO georgia_fine_payable_amounts VALUES ('AA001AA', 'U1', 40)")
    repository._conn.execute("CREATE TABLE client_fine_deliveries (id INTEGER PRIMARY KEY, detected_fine_id INT)")
    repository._conn.commit()
    yield SimpleNamespace(path=path, repository=repository, tracker=FineStatusTracker(repository), ids=ids)
    repository.close()


def _snapshot(path):
    """Все таблицы, кроме статусов и их журнала, — ничего другого правило не трогает."""
    conn = sqlite3.connect(path)
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    snapshot = {
        table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        for table in tables if table not in ("georgia_fine_status", "georgia_fine_status_events", "sqlite_sequence")
    }
    conn.close()
    return snapshot


def test_dry_run_lists_only_receipts_with_a_complete_absence_and_changes_nothing(db):
    events_before = db.repository._conn.execute("SELECT count(*) FROM georgia_fine_status_events").fetchone()

    items = db.tracker.backfill_absence_payments(presences=("unverified", "missing", "gone"), execute=False, at=_NOW)

    assert sorted(item.status.id for item in items) == sorted(
        db.ids[key] for key in ("unverified_absent", "missing", "gone", "gone_review")
    )
    assert not any(item.applied for item in items)
    assert db.repository._conn.execute("SELECT count(*) FROM georgia_fine_status_events").fetchone() == events_before
    assert all(db.tracker.get(status_id).payment_status != PAYMENT_PAID or key == "manager_paid"
               for key, status_id in db.ids.items())


def test_stage_by_kind_applies_the_rule_with_history_and_is_idempotent(db):
    others_before = _snapshot(db.path)

    first = db.tracker.backfill_absence_payments(presences=("unverified",), execute=True, at=_NOW)

    assert [item.status.id for item in first if item.applied] == [db.ids["unverified_absent"]]
    paid = db.tracker.get(db.ids["unverified_absent"])
    assert (paid.presence, paid.payment_status, paid.payment_source) == (PRESENCE_GONE, PAYMENT_PAID, SOURCE_ABSENT)
    assert paid.gone_at == datetime(2026, 12, 1, 14, 5, 52)  # время проверки, установившей отсутствие
    assert paid.payment_updated_at == _NOW
    assert paid.amount == 50 and paid.last_listed_at == _T0 - timedelta(days=3)
    event = db.tracker.events(paid.id)[-1]
    assert event["event"] == "paid_absent" and event["source"] == SOURCE_ABSENT
    details = json.loads(event["note"])
    assert details == {
        "reason": "absent_in_complete_police_ge_check", "original_amount": 50.0,
        # сумма Georgian Card ниже исходной — к оплате, как её видел клиент, исходная
        "last_payable_amount": 50.0, "last_listed_at": "2026-11-16 11:46:00",
        "absent_check_at": "2026-12-01 14:05:52", "previous_presence": "unverified",
        "previous_payment_status": "unpaid", "presence": "gone", "backfill": True,
    }
    assert db.tracker.get(db.ids["missing"]).payment_status == PAYMENT_UNPAID  # другой вид — не в этом этапе

    rest = db.tracker.backfill_absence_payments(presences=("missing", "gone"), execute=True, at=_NOW)
    again = db.tracker.backfill_absence_payments(presences=("unverified", "missing", "gone"), execute=True, at=_NOW)

    assert sum(item.applied for item in rest) == 3
    assert again == []  # повторный запуск ничего не находит и не пишет событий
    missing = db.tracker.get(db.ids["missing"])
    assert json.loads(db.tracker.events(missing.id)[-1]["note"])["last_payable_amount"] == 300.0
    # «не найден один раз» — 🟢, но до следующей полной проверки 'missing'
    assert (missing.presence, missing.payment_status) == (PRESENCE_MISSING, PAYMENT_PAID)
    gone = db.tracker.get(db.ids["gone"])
    assert gone.gone_at == datetime(2026, 11, 19, 3, 0)  # первое отсутствие, не второе
    assert db.tracker.get(db.ids["gone_review"]).payment_status == PAYMENT_PAID
    # не трогаются: долг в базе полиции, ⏳ без новой проверки, 🟢 менеджера
    assert db.tracker.get(db.ids["listed"]).payment_status == PAYMENT_UNPAID
    assert db.tracker.get(db.ids["unverified_unchecked"]).presence == PRESENCE_UNVERIFIED
    manager = db.tracker.get(db.ids["manager_paid"])
    assert (manager.payment_source, manager.payment_note) == (None, None)
    assert [e["event"] for e in db.tracker.events(manager.id)] == ["listed"]
    # ни доставок, ни других таблиц — исторической рассылки нет
    assert _snapshot(db.path) == others_before
    assert db.tracker.unverified_backlog_car_numbers() == ["BB002BB"]


def test_breakdown_and_backlog_after_the_backfill(db):
    db.tracker.backfill_absence_payments(presences=("unverified", "missing", "gone"), execute=True, at=_NOW)

    gone_paid = db.tracker.gone_paid_breakdown()

    assert (gone_paid.paid_count, gone_paid.paid_amount) == (4, 50 + 40 + 30)  # вкл. 🟢 менеджера
    assert db.tracker.breakdown_for_cars(["EE005EE"])["EE005EE"].unpaid_amount == 70
    # 'missing' 🟢 ещё в списке машин как оплаченный, но не в долге
    cc = db.tracker.breakdown_for_cars(["CC003CC"])["CC003CC"]
    assert (cc.unpaid_amount, cc.paid_amount) == (0, 100)
    assert db.tracker.recently_gone_car_numbers(at=_NOW) == []  # без перепроверок по отсутствию


def test_script_dry_run_and_execute(db, monkeypatch, capsys):
    monkeypatch.setattr(script, "load_settings", lambda _path: SimpleNamespace(app=SimpleNamespace(users_db_file=db.path)))

    assert script.main(["--only", "unverified"]) == 0
    dry = capsys.readouterr().out
    assert "[dry-run] kinds=unverified receipts=1 plates=1" in dry
    assert "AA•••AA" in dry and "AA001AA" not in dry  # номер маскирован
    assert db.tracker.get(db.ids["unverified_absent"]).payment_status == PAYMENT_UNPAID

    assert script.main(["--only", "unverified", "--execute"]) == 0
    done = capsys.readouterr().out
    assert "applied=1" in done
    assert "⏳ plates still waiting for a new complete check: 1" in done
    assert db.tracker.get(db.ids["unverified_absent"]).payment_status == PAYMENT_PAID

    with pytest.raises(SystemExit):
        script.main(["--only", "listed"])


def test_absence_mark_never_overwrites_a_paid_receipt_or_repeats_its_event(db):
    manager_id = db.ids["manager_paid"]

    assert not db.repository.mark_paid_by_absence(manager_id, absent_at=_NOW, at=_NOW, note="x", details="{}")
    assert db.tracker.get(manager_id).payment_source is None
    assert [e["event"] for e in db.tracker.events(manager_id)] == ["listed"]

    listed_id = db.ids["listed"]
    assert db.repository.mark_paid_by_absence(listed_id, absent_at=_NOW, at=_NOW, note="x", details="{}")
    assert not db.repository.mark_paid_by_absence(listed_id, absent_at=_NOW, at=_NOW, note="y", details="{}")
    assert [e["event"] for e in db.tracker.events(listed_id)] == ["listed", "paid_absent"]
    assert db.tracker.get(listed_id).payment_note == "x"


def test_revert_touches_only_receipts_paid_by_absence(db):
    manager_id = db.ids["manager_paid"]
    assert not db.repository.revert_absence_payment(manager_id, at=_NOW, source="check")
    assert db.tracker.get(manager_id).payment_status == PAYMENT_PAID

    db.tracker.backfill_absence_payments(presences=("missing",), execute=True, at=_NOW)
    paid_id = db.ids["missing"]
    assert db.repository.revert_absence_payment(paid_id, at=_NOW, source="feed")
    assert not db.repository.revert_absence_payment(paid_id, at=_NOW, source="feed")  # второй раз — ничего
    status = db.tracker.get(paid_id)
    assert (status.payment_status, status.payment_source, status.payment_note) == (PAYMENT_UNPAID, "feed", None)
    assert [e["event"] for e in db.tracker.events(paid_id)][-2:] == ["paid_absent", "absence_payment_reverted"]


def test_backfill_skips_a_receipt_found_again_after_it_was_read(db):
    """Гонка: скрипт прочитал кандидата, а бот тем временем снова нашёл
    квитанцию — защищённый UPDATE её не трогает."""
    status = db.tracker.get(db.ids["gone"])
    db.tracker._note_listed(status.car_number, status.protocol_no, 50, at=_NOW, source="check")

    assert not db.repository.mark_paid_by_absence(
        status.id, absent_at=_NOW, at=_NOW, note="x", details="{}",
        expected_presence=status.presence, expected_last_listed_at=status.last_listed_at,
    )
    assert db.tracker.get(status.id).presence == PRESENCE_LISTED
    assert db.tracker.get(status.id).payment_status == PAYMENT_UNPAID


def test_guard_rejects_a_changed_presence_even_with_the_same_last_listing(db):
    status = db.tracker.get(db.ids["unverified_absent"])

    assert not db.repository.mark_paid_by_absence(
        status.id, absent_at=_NOW, at=_NOW, note="x", details="{}",
        expected_presence=PRESENCE_LISTED, expected_last_listed_at=status.last_listed_at,
    )
    assert db.tracker.get(status.id).payment_status == PAYMENT_UNPAID
    assert db.repository.mark_paid_by_absence(
        status.id, absent_at=_NOW, at=_NOW, note="x", details="{}",
        expected_presence=status.presence, expected_last_listed_at=status.last_listed_at,
    )
