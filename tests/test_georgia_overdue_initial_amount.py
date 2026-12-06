"""Первоначальное уточнение суммы уже просроченного штрафа через Georgian Card
(решение владельца 2026-12-06, reader/public_bot/payable_amount_service.py::
overdue_initial_candidates и PayableAmountRepository.begin_check).

Georgian Card — заглушка (mock): ни одного сетевого запроса. SQLite —
настоящий (tmp_path). Номера, квитанции и пользователи синтетические."""

import asyncio
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.fines.payable_amount import (  # noqa: E402
    OUTCOME_ABANDONED,
    OUTCOME_BLOCKED,
    OUTCOME_ERROR,
    OUTCOME_INVALID_RESPONSE,
    OUTCOME_OK,
    OUTCOME_REFUSED,
    OUTCOME_TIMEOUT,
    OVERDUE_INITIAL_MAX_ATTEMPTS,
    REFUSAL_AUTO_DAILY_LIMIT,
    REFUSAL_OVERDUE_INITIAL_DAILY_LIMIT,
    REFUSAL_OVERDUE_INITIAL_DONE,
    TRIGGER_AUTO,
    TRIGGER_MANUAL,
    TRIGGER_OVERDUE_INITIAL,
    PayableAmountRepository,
)
from reader.fines.payment_status import PAYMENT_PAID, PAYMENT_UNPAID, PRESENCE_GONE, PRESENCE_UNVERIFIED  # noqa: E402
from reader.public_bot.payable_amount_service import (  # noqa: E402
    STATUS_BUSY,
    STATUS_FETCHED,
    PayableAmountLimits,
    ReceiptRef,
)
from reader.public_bot.payable_amount_texts import format_refreshed_at  # noqa: E402
from test_georgia_payable_amount_schedule import _CLIENT, _MANAGER, _Fixture, _tbilisi  # noqa: E402
from test_georgia_payable_amount_ui import (  # noqa: E402
    _CAR,
    _OWNER,
    _TBILISI,
    _Fixture as _UiFixture,
    _dated_car,
    _instant,
    _link_client,
    _OperatorChannel,
    _operator,
    _today_tbilisi,
)

# Окончательный срок 31.10: окно периода 1 — 01.11–10.11, между окнами 11.11–30.11, период 2 — с 01.12.
_OUTSIDE = date(2026, 11, 15)
_EPOCH = datetime(2000, 1, 1)


@pytest.fixture()
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _checks(fx, protocol="R1", car="AA111BB"):
    return fx.amounts.checks_for_receipt(car, protocol)


def _begin(repository, *, car="AA111BB", protocol="R1", day=_OUTSIDE, minute=5, **limits):
    return repository.begin_check(
        car_number=car, protocol_no=protocol, trigger=TRIGGER_OVERDUE_INITIAL, period_index=None, requested_by=None,
        check_date=day, started_at=_tbilisi(day, 13, minute), max_sessions_per_day=limits.pop("max_per_day", 40),
        **limits,
    )


# ---- 1. Новый штраф уже просрочен, суммы нет -> очередь, ближайший проход ----


def test_overdue_fine_without_an_amount_outside_the_window_is_refined_in_the_next_run(fx):
    status = fx.receipt(base=100.0)
    fx.gc.amounts["R1"] = 300.0
    assert fx.service.auto_candidates(_OUTSIDE) == []  # раньше: ждать окна периода 2 (01.12)
    assert fx.service.overdue_initial_candidates(_OUTSIDE) == [ReceiptRef("AA111BB", "R1", 100.0)]

    fx.at(_OUTSIDE)
    assert fx.run() == "completed"

    assert [(c.trigger, c.period_index, c.check_date, c.outcome, c.amount) for c in _checks(fx)] == [
        (TRIGGER_OVERDUE_INITIAL, None, _OUTSIDE, OUTCOME_OK, 300.0),
    ]
    stored = fx.amounts.get_amount("AA111BB", "R1")
    assert (stored.amount, stored.first_amount, stored.source) == (300.0, 300.0, TRIGGER_OVERDUE_INITIAL)
    assert fx.amounts.events_since(_EPOCH) == []  # первое значение — молча
    assert fx.tracker.get(status.id).payment_status == PAYMENT_UNPAID  # статус оплаты не трогается
    assert fx.amounts.get_run(_OUTSIDE).sessions == 1


def test_switched_off_overdue_initial_keeps_the_old_schedule(fx):
    fx.receipt()
    fx.service._overdue_initial_enabled = False
    fx.run_days(_OUTSIDE, date(2026, 11, 30))
    assert fx.gc.calls == []
    fx.run_days(date(2026, 12, 1), date(2026, 12, 1))
    assert [(c.trigger, c.period_index) for c in _checks(fx)] == [(TRIGGER_AUTO, 2)]


# ---- 2. Просроченный штраф машины, добавленной позже ----


def test_car_added_after_the_days_run_is_refined_in_the_next_days_run(fx):
    fx.at(date(2026, 11, 27))
    assert fx.run() == "completed"  # дневной проход прошёл, машины ещё нет
    # Клиент добавил машину в 18:11: срок истёк 12.08, окно периода 4 закончилось 20.11.
    fx.receipt(car="CC777DD", base=50.0, term_end=date(2026, 8, 12))
    fx.at(date(2026, 11, 27), 18, 11)
    assert fx.run() is None and fx.gc.calls == []  # вне окна прохода сессии нет

    fx.at(date(2026, 11, 28))
    fx.run()
    assert [(c.trigger, c.check_date) for c in _checks(fx, car="CC777DD")] == [
        (TRIGGER_OVERDUE_INITIAL, date(2026, 11, 28)),
    ]


def test_car_added_inside_a_period_window_is_refined_by_the_period_check_once(fx):
    """Окно периода открыто (как у машины, добавленной через 3 дня после
    срока): уточняет обычная проверка периода, второй сессии нет."""
    fx.at(date(2026, 11, 3))
    fx.run()
    fx.receipt(base=100.0)
    assert fx.service.overdue_initial_candidates(date(2026, 11, 4)) == []
    fx.at(date(2026, 11, 4))
    fx.run()
    assert [(c.trigger, c.period_index) for c in _checks(fx)] == [(TRIGGER_AUTO, 1)]


def test_fine_whose_window_ended_with_errors_only_is_refined_after_the_window(tmp_path):
    """В окне все 10 проверок периода — с ошибкой, суммы нет: на следующий
    день после окна — первоначальное уточнение (ограниченное,
    OVERDUE_INITIAL_MAX_ATTEMPTS). Ветка «окно открыто, но период закрыт»
    для такой квитанции недостижима: 10-я проверка бывает только в последний
    день окна, а сессия в тот же день исключает повтор."""
    fixture = _Fixture(tmp_path, max_consecutive_errors=99)
    fixture.receipt()
    fixture.gc.outcomes = [OUTCOME_TIMEOUT] * 10
    fixture.run_days(date(2026, 11, 1), date(2026, 11, 10))
    assert fixture.amounts.auto_checks_in_period("AA111BB", "R1", 1) == 10
    fixture.run_days(date(2026, 11, 11), date(2026, 11, 11))
    last = _checks(fixture)[-1]
    assert (last.trigger, last.outcome) == (TRIGGER_OVERDUE_INITIAL, OUTCOME_OK)
    fixture.close()


# ---- 6. Временная ошибка: результат не теряется, повтор ограничен ----


def test_temporary_errors_are_retried_once_a_day_and_at_most_three_times(fx):
    status = fx.receipt()
    fx.gc.outcomes = [OUTCOME_TIMEOUT, OUTCOME_ERROR, OUTCOME_INVALID_RESPONSE]
    for day in range(15, 19):
        fx.at(date(2026, 11, day))
        fx.run()
        fx.at(date(2026, 11, day), 13, 40)
        fx.run()  # повторный тик в тот же день
    assert [(c.check_date.day, c.outcome) for c in _checks(fx)] == [
        (15, OUTCOME_TIMEOUT), (16, OUTCOME_ERROR), (17, OUTCOME_INVALID_RESPONSE),
    ]
    assert OVERDUE_INITIAL_MAX_ATTEMPTS == 3
    assert fx.amounts.get_amount("AA111BB", "R1") is None
    assert fx.tracker.get(status.id).payment_status == PAYMENT_UNPAID
    # Дальше — обычные окна периодов.
    fx.run_days(date(2026, 12, 1), date(2026, 12, 1))
    assert (_checks(fx)[-1].trigger, _checks(fx)[-1].period_index, _checks(fx)[-1].outcome) == (TRIGGER_AUTO, 2, OUTCOME_OK)


def test_error_then_success_stops_the_initial_refinement(fx):
    fx.receipt()
    fx.gc.outcomes = [OUTCOME_TIMEOUT]
    fx.run_days(date(2026, 11, 15), date(2026, 11, 20))
    assert [(c.check_date.day, c.outcome) for c in _checks(fx)] == [(15, OUTCOME_TIMEOUT), (16, OUTCOME_OK)]


def test_refusal_ends_the_initial_refinement_and_never_marks_payment(fx):
    status = fx.receipt()
    fx.gc.outcomes = [OUTCOME_REFUSED]
    fx.run_days(date(2026, 11, 15), date(2026, 11, 20))
    assert [c.outcome for c in _checks(fx)] == [OUTCOME_REFUSED]
    assert fx.tracker.get(status.id).payment_status == PAYMENT_UNPAID


def test_gateway_block_stops_the_run_and_suspends_sessions(fx):
    fx.receipt(protocol="R1")
    fx.receipt(protocol="R2")
    fx.gc.outcomes = [OUTCOME_BLOCKED]
    fx.at(_OUTSIDE)
    assert fx.run() == "stopped"
    assert len(fx.gc.calls) == 1 and fx.service.suspended()
    assert fx.amounts.get_run(_OUTSIDE).stop_reason == "blocked"


# ---- 7. Лимит исчерпан -> перенос, без запроса сверх квоты ----


def test_daily_session_limit_postpones_the_rest_to_the_next_day(tmp_path):
    fixture = _Fixture(tmp_path, max_sessions_per_day=2, max_overdue_initial_per_day=5)
    for index in range(3):
        fixture.receipt(car=f"AA{index}11BB", protocol=f"R{index}")
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert len(fixture.gc.calls) == 2 and fixture.amounts.get_run(_OUTSIDE).stop_reason == "daily_limit"
    fixture.at(_OUTSIDE + timedelta(days=1))
    fixture.run()
    assert sorted(protocol for _, protocol in fixture.gc.calls) == ["R0", "R1", "R2"]  # каждая — один раз
    fixture.close()


def test_manual_sessions_count_towards_the_same_daily_limit(tmp_path):
    fixture = _Fixture(tmp_path, max_sessions_per_day=1)
    fixture.receipt(car="AA011BB", protocol="R0")
    fixture.amounts.begin_check(
        car_number="ZZ999ZZ", protocol_no="M1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=_OUTSIDE, started_at=_tbilisi(_OUTSIDE, 10, 0), max_sessions_per_day=1,
    )
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped" and fixture.gc.calls == []
    fixture.at(_OUTSIDE + timedelta(days=1))
    fixture.run()
    assert fixture.gc.calls == [("AA011BB", "R0")]
    fixture.close()


def test_initial_refinements_take_at_most_their_share_and_period_checks_still_run(tmp_path):
    fixture = _Fixture(tmp_path, max_overdue_initial_per_day=1)
    fixture.receipt(car="AA011BB", protocol="A1")  # срок 31.10 — 15.11 вне окна
    fixture.receipt(car="BB022CC", protocol="B1")  # срок 31.10 — 15.11 вне окна
    fixture.receipt(car="CC033DD", protocol="C1", term_end=date(2026, 11, 10))  # 15.11 — окно периода 1
    fixture.at(_OUTSIDE)
    assert fixture.run() == "completed"
    # Приоритет владельца 2026-12-06: сначала проверки периодов клиентских номеров.
    assert [(car, protocol) for car, protocol in fixture.gc.calls] == [("CC033DD", "C1"), ("AA011BB", "A1")]
    assert _checks(fixture, "C1", "CC033DD")[0].trigger == TRIGGER_AUTO
    fixture.at(_OUTSIDE + timedelta(days=1))
    fixture.run()
    assert ("BB022CC", "B1") in fixture.gc.calls[2:]
    fixture.close()


def test_default_share_is_half_of_the_daily_limit():
    assert PayableAmountLimits(max_sessions_per_day=40).overdue_initial_per_day == 20
    assert PayableAmountLimits(max_sessions_per_day=1).overdue_initial_per_day == 1
    assert PayableAmountLimits(max_overdue_initial_per_day=7).overdue_initial_per_day == 7
    # отдельный предел автоматических меньше общего — половина его
    assert PayableAmountLimits(max_sessions_per_day=40, max_auto_sessions_per_day=10).overdue_initial_per_day == 5
    assert PayableAmountLimits(max_sessions_per_day=8, max_auto_sessions_per_day=30).overdue_initial_per_day == 4


def test_separate_auto_cap_counts_initial_refinements_too(tmp_path):
    """payable_amount_max_auto_sessions_per_day ограничивает все
    автоматические сессии: и первоначальные уточнения, и проверки периодов."""
    fixture = _Fixture(tmp_path, max_auto_sessions_per_day=2)
    fixture.receipt(car="AA011BB", protocol="A1")  # вне окна — первоначальное
    fixture.receipt(car="BB022CC", protocol="B1")  # вне окна — первоначальное (доля 1 — завтра)
    fixture.receipt(car="CC033DD", protocol="C1", term_end=date(2026, 11, 10))  # окно периода 1
    fixture.receipt(car="DD044EE", protocol="D1", term_end=date(2026, 11, 10))  # окно периода 1
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert fixture.amounts.get_run(_OUTSIDE).stop_reason == "auto_daily_limit"
    # проверки периодов клиентских номеров — первыми, первоначальные — уже за пределом
    assert fixture.gc.calls == [("CC033DD", "C1"), ("DD044EE", "D1")]
    fixture.close()


def test_initial_refinements_alone_stop_at_the_auto_cap(tmp_path):
    fixture = _Fixture(tmp_path, max_auto_sessions_per_day=1, max_overdue_initial_per_day=5)
    fixture.receipt(car="AA011BB", protocol="A1")
    fixture.receipt(car="BB022CC", protocol="B1")
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert fixture.amounts.get_run(_OUTSIDE).stop_reason == "auto_daily_limit"
    assert fixture.gc.calls == [("AA011BB", "A1")]
    fixture.close()


def test_insert_counts_initial_refinements_against_the_auto_cap(fx):
    assert isinstance(_begin(fx.amounts, car="C1", max_auto_per_day=1), int)
    assert _begin(fx.amounts, car="C2", minute=6, max_auto_per_day=1) == REFUSAL_AUTO_DAILY_LIMIT
    assert fx.amounts.begin_check(
        car_number="C3", protocol_no="R1", trigger=TRIGGER_AUTO, period_index=1, requested_by=None,
        check_date=_OUTSIDE, started_at=_tbilisi(_OUTSIDE, 13, 7), max_sessions_per_day=40, max_auto_per_day=1,
    ) == REFUSAL_AUTO_DAILY_LIMIT


# ---- ошибки первоначальных уточнений не отменяют следующие части прохода ----


def test_errors_in_a_row_of_initial_refinements_do_not_cancel_the_later_period_checks(tmp_path):
    """Порядок: периоды клиентских → первоначальные → периоды номеров без
    клиента. Две ошибки подряд в первоначальных закрывают только их часть."""
    fixture = _Fixture(tmp_path)  # max_consecutive_errors=2
    fixture.receipt(car="CC033DD", protocol="C1", term_end=date(2026, 11, 10))  # окно, клиент
    fixture.receipt(car="AA011BB", protocol="A1")  # вне окна
    fixture.receipt(car="BB022CC", protocol="B1")  # вне окна
    fixture.receipt(car="BB222CC", protocol="B2")  # вне окна — после двух ошибок подряд завтра
    fixture.receipt(car="EE055FF", protocol="E1", term_end=date(2026, 11, 10), owner=None)  # окно, без клиента
    fixture.gc.outcomes = [OUTCOME_OK, OUTCOME_TIMEOUT, OUTCOME_INVALID_RESPONSE]
    fixture.at(_OUTSIDE)
    assert fixture.run() == "completed"
    assert fixture.gc.calls == [("CC033DD", "C1"), ("AA011BB", "A1"), ("BB022CC", "B1"), ("EE055FF", "E1")]
    assert _checks(fixture, "E1", "EE055FF")[0].trigger == TRIGGER_AUTO
    run = fixture.amounts.get_run(_OUTSIDE)
    assert (run.sessions, run.errors) == (4, 2)
    fixture.at(_OUTSIDE + timedelta(days=1))
    fixture.run()
    assert {("AA011BB", "A1"), ("BB022CC", "B1"), ("BB222CC", "B2")} <= set(fixture.gc.calls[4:])
    fixture.close()


def test_errors_in_a_row_of_period_checks_still_stop_the_run(tmp_path):
    fixture = _Fixture(tmp_path)
    fixture.receipt(car="AA011BB", protocol="A1")  # вне окна — первоначальное, после периодов
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2"), ("CC777DD", "C3")):
        fixture.receipt(car=car, protocol=protocol, term_end=date(2026, 11, 10))
    fixture.gc.outcomes = [OUTCOME_OK, OUTCOME_TIMEOUT, OUTCOME_TIMEOUT]
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert fixture.amounts.get_run(_OUTSIDE).stop_reason == "errors"
    assert [protocol for _, protocol in fixture.gc.calls] == ["C1", "C2", "C3"]
    fixture.close()


def test_errors_of_initial_then_period_checks_stop_after_the_period_streak(tmp_path):
    """Шлюз сломан целиком: 2 ошибки первоначальных + 2 ошибки периодов
    номеров без клиента — и стоп; больше сессий в этот день нет."""
    fixture = _Fixture(tmp_path)
    for car, protocol in (("AA011BB", "A1"), ("BB022CC", "B1"), ("BB222CC", "B2")):
        fixture.receipt(car=car, protocol=protocol)
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2"), ("CC777DD", "C3")):
        fixture.receipt(car=car, protocol=protocol, term_end=date(2026, 11, 10), owner=None)
    fixture.gc.outcomes = [OUTCOME_TIMEOUT] * 10
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert fixture.amounts.get_run(_OUTSIDE).stop_reason == "errors"
    assert [protocol for _, protocol in fixture.gc.calls] == ["A1", "B1", "C1", "C2"]
    fixture.close()


def test_errors_of_client_period_checks_stop_the_run_before_any_refinement(tmp_path):
    fixture = _Fixture(tmp_path)
    fixture.receipt(car="AA011BB", protocol="A1")  # вне окна
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2")):
        fixture.receipt(car=car, protocol=protocol, term_end=date(2026, 11, 10))
    fixture.gc.outcomes = [OUTCOME_TIMEOUT] * 10
    fixture.at(_OUTSIDE)
    assert fixture.run() == "stopped"
    assert [protocol for _, protocol in fixture.gc.calls] == ["C1", "C2"]
    fixture.close()


# ---- 403/429 и перезапуск не расходуют попытки квитанции ----


@pytest.mark.parametrize("outcome", [OUTCOME_BLOCKED, OUTCOME_ABANDONED])
def test_gateway_block_or_restart_does_not_use_up_an_attempt(fx, outcome):
    for offset in range(OVERDUE_INITIAL_MAX_ATTEMPTS):
        check_id = _begin(fx.amounts, day=_OUTSIDE + timedelta(days=offset))
        fx.amounts.finish_check(check_id, outcome=outcome, finished_at=_tbilisi(_OUTSIDE, 14, 0))
    later = _OUTSIDE + timedelta(days=10)
    assert fx.amounts.overdue_initial_pending("AA111BB", "R1", later)
    assert isinstance(_begin(fx.amounts, day=later), int)
    # а временные ошибки — расходуют: столько же таймаутов закрывают квитанцию
    for offset in range(OVERDUE_INITIAL_MAX_ATTEMPTS):
        check_id = _begin(fx.amounts, car="BB222CC", day=_OUTSIDE + timedelta(days=offset))
        fx.amounts.finish_check(check_id, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(_OUTSIDE, 14, 0))
    assert not fx.amounts.overdue_initial_pending("BB222CC", "R1", later)
    assert _begin(fx.amounts, car="BB222CC", day=later) == REFUSAL_OVERDUE_INITIAL_DONE


# ---- 8. Повторный запуск планировщика -> без дублирования сессий ----


def test_repeated_ticks_and_a_second_process_open_one_session(fx):
    fx.receipt()
    fx.at(_OUTSIDE)
    fx.run()
    fx.at(_OUTSIDE, 13, 30)
    assert fx.run() is None
    assert len(fx.gc.calls) == 1
    second = PayableAmountRepository(fx.db_path)  # второй процесс
    try:
        assert _begin(second, minute=31) == REFUSAL_OVERDUE_INITIAL_DONE
    finally:
        second.close()


def test_concurrent_initial_refreshes_of_one_receipt_open_one_session(fx):
    fx.receipt()
    fx.gc.delay = 0.05
    fx.at(_OUTSIDE)
    ref = ReceiptRef("AA111BB", "R1", 50.0)

    async def both():
        return await asyncio.gather(
            fx.service.refresh(ref, trigger=TRIGGER_OVERDUE_INITIAL),
            fx.service.refresh(ref, trigger=TRIGGER_OVERDUE_INITIAL),
        )

    assert sorted(result.status for result in asyncio.run(both())) == [STATUS_BUSY, STATUS_FETCHED]
    assert len(fx.gc.calls) == 1


def test_insert_refuses_a_second_attempt_on_the_same_day_even_after_an_error(fx):
    first = _begin(fx.amounts)
    fx.amounts.finish_check(first, outcome=OUTCOME_ERROR, finished_at=_tbilisi(_OUTSIDE, 13, 6))
    assert _begin(fx.amounts, minute=20) == REFUSAL_OVERDUE_INITIAL_DONE
    assert isinstance(_begin(fx.amounts, day=_OUTSIDE + timedelta(days=1)), int)


def test_insert_refuses_after_the_last_attempt(fx):
    for offset in range(OVERDUE_INITIAL_MAX_ATTEMPTS):
        check_id = _begin(fx.amounts, day=_OUTSIDE + timedelta(days=offset))
        fx.amounts.finish_check(check_id, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(_OUTSIDE, 14, 0))
    assert _begin(fx.amounts, day=_OUTSIDE + timedelta(days=10)) == REFUSAL_OVERDUE_INITIAL_DONE


def test_insert_refuses_when_an_amount_is_already_saved(fx):
    fx.amounts.store_amount(car_number="AA111BB", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=datetime(2026, 11, 14, 9, 0), source=TRIGGER_MANUAL, check_id=None)
    assert _begin(fx.amounts) == REFUSAL_OVERDUE_INITIAL_DONE
    assert isinstance(_begin(fx.amounts, car="BB222CC"), int)  # другая квитанция — можно


@pytest.mark.parametrize("trigger, period_index", [(TRIGGER_AUTO, 1), (TRIGGER_OVERDUE_INITIAL, None)])
def test_insert_refuses_after_a_refusal_of_an_automatic_check(fx, trigger, period_index):
    check_id = fx.amounts.begin_check(
        car_number="AA111BB", protocol_no="R1", trigger=trigger, period_index=period_index, requested_by=None,
        check_date=date(2026, 11, 1), started_at=_tbilisi(date(2026, 11, 1)), max_sessions_per_day=40,
    )
    fx.amounts.finish_check(check_id, outcome=OUTCOME_REFUSED, finished_at=_tbilisi(date(2026, 11, 1), 13, 6))
    assert _begin(fx.amounts) == REFUSAL_OVERDUE_INITIAL_DONE
    assert not fx.amounts.overdue_initial_pending("AA111BB", "R1", _OUTSIDE)


def test_refusal_of_a_manual_refresh_within_the_term_does_not_cancel_the_refinement(fx):
    """Клиент нажал «🔄» ещё в сроке оплаты и попал на временный fail.php:
    после срока квитанция всё равно уточняется в ближайшем проходе."""
    fx.receipt(base=100.0)
    in_term = date(2026, 10, 20)
    check_id = fx.amounts.begin_check(
        car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=in_term, started_at=_tbilisi(in_term, 10, 0), max_sessions_per_day=40,
    )
    fx.amounts.finish_check(check_id, outcome=OUTCOME_REFUSED, finished_at=_tbilisi(in_term, 10, 1))
    assert fx.service.overdue_initial_candidates(_OUTSIDE) == [ReceiptRef("AA111BB", "R1", 100.0)]
    fx.gc.amounts["R1"] = 300.0
    fx.at(_OUTSIDE)
    assert fx.run() == "completed"
    assert fx.amounts.get_amount("AA111BB", "R1").amount == 300.0


def test_insert_enforces_the_daily_share(fx):
    assert isinstance(_begin(fx.amounts, car="C1", max_overdue_initial_per_day=1), int)
    assert _begin(fx.amounts, car="C2", minute=6, max_overdue_initial_per_day=1) == REFUSAL_OVERDUE_INITIAL_DAILY_LIMIT
    # без доли (None) — только общий лимит
    assert isinstance(_begin(fx.amounts, car="C3", minute=7), int)
    # другие триггеры в долю не входят
    assert isinstance(fx.amounts.begin_check(
        car_number="C4", protocol_no="R1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=_OUTSIDE, started_at=_tbilisi(_OUTSIDE, 13, 8), max_sessions_per_day=40,
        max_overdue_initial_per_day=1,
    ), int)


def test_pending_is_false_once_amount_refusal_todays_session_or_attempts_exist(fx):
    pending = fx.amounts.overdue_initial_pending
    assert pending("AA111BB", "R1", _OUTSIDE)
    # сессия сегодня — любой триггер
    fx.amounts.begin_check(
        car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=_OUTSIDE, started_at=_tbilisi(_OUTSIDE, 9, 0), max_sessions_per_day=40,
    )
    assert not pending("AA111BB", "R1", _OUTSIDE) and pending("AA111BB", "R1", _OUTSIDE + timedelta(days=1))
    # попытки исчерпаны
    for offset in range(OVERDUE_INITIAL_MAX_ATTEMPTS):
        check_id = _begin(fx.amounts, car="B", day=_OUTSIDE + timedelta(days=offset))
        fx.amounts.finish_check(check_id, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(_OUTSIDE, 14, 0))
    assert not pending("B", "R1", _OUTSIDE + timedelta(days=10))
    # отказ МВД
    check_id = _begin(fx.amounts, car="C")
    fx.amounts.finish_check(check_id, outcome=OUTCOME_REFUSED, finished_at=_tbilisi(_OUTSIDE, 13, 6))
    assert not pending("C", "R1", _OUTSIDE + timedelta(days=1))
    # сумма сохранена
    fx.amounts.store_amount(car_number="D", protocol_no="R1", amount=50.0, currency="GEL",
                            observed_at=datetime(2026, 11, 1), source=TRIGGER_MANUAL, check_id=None)
    assert not pending("D", "R1", _OUTSIDE)


def test_period_checks_take_receipts_without_an_amount_before_increase_rechecks(fx):
    fx.receipt(car="AA111BB", protocol="R1")  # сумма есть, проверяли давно
    fx.receipt(car="BB222CC", protocol="R2")  # суммы нет, попытка вчера была с ошибкой
    fx.amounts.store_amount(car_number="AA111BB", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=datetime(2026, 10, 1), source=TRIGGER_MANUAL, check_id=None)
    old = fx.amounts.begin_check(
        car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=date(2026, 10, 1), started_at=_tbilisi(date(2026, 10, 1)), max_sessions_per_day=40,
    )
    fx.amounts.finish_check(old, outcome=OUTCOME_OK, finished_at=_tbilisi(date(2026, 10, 1)), amount=150.0)
    failed = fx.amounts.begin_check(
        car_number="BB222CC", protocol_no="R2", trigger=TRIGGER_AUTO, period_index=1, requested_by=None,
        check_date=date(2026, 11, 1), started_at=_tbilisi(date(2026, 11, 1)), max_sessions_per_day=40,
    )
    fx.amounts.finish_check(failed, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(date(2026, 11, 1)))
    order = [ref.protocol_no for ref, _ in fx.service.auto_candidates(date(2026, 11, 2))]
    assert order == ["R2", "R1"]


def test_overdue_amount_label_needs_a_gateway_confirmation():
    from reader.public_bot.payable_amount_texts import ReceiptAmount, summarize

    confirmed = ReceiptAmount("X", 100.0, 100.0, datetime(2026, 12, 7, 9, 0), overdue=True)
    unrefined = ReceiptAmount("X", 100.0, 100.0, None, overdue=True)  # не от Georgian Card
    increased = ReceiptAmount("X", 100.0, 300.0, datetime(2026, 12, 7, 9, 0), overdue=True)
    unknown = ReceiptAmount("X", 100.0, None, None, overdue=True)
    in_term = ReceiptAmount("X", 100.0, 100.0, None, overdue=False)
    assert [r.original_label for r in (confirmed, unrefined, increased, unknown, in_term)] == [
        False, True, True, True, False,
    ]
    assert not summarize([confirmed, in_term]).original_label
    assert summarize([confirmed, increased]).original_label


# ---- 9–11. Не запускается: оплачен, срок неизвестен, сумма уже есть ----


@pytest.mark.parametrize("mark", ["paid", "unverified", "gone"])
def test_paid_or_history_receipts_are_not_refined(fx, mark):
    status = fx.receipt()
    at = datetime(2026, 9, 2)
    if mark == "paid":
        fx.status_repository.update_payment(
            status.id, payment_status=PAYMENT_PAID, source="receipt", note="BOG 1", actor_user_id=_MANAGER,
            at=at, event="paid",
        )
    else:
        presence = PRESENCE_UNVERIFIED if mark == "unverified" else PRESENCE_GONE
        fx.status_repository.update_presence(status.id, presence=presence, at=at, event=mark, source="check")
    fx.run_days(_OUTSIDE, _OUTSIDE + timedelta(days=3))
    assert fx.gc.calls == []


@pytest.mark.parametrize("raw, due_date", [
    ({"lastDate": "2026-10-31"}, "2026-10-31"),  # только предварительный срок (без activeDate)
    ({}, None),  # срока нет вовсе
])
def test_unknown_final_term_is_not_refined(fx, raw, due_date):
    fx.receipt()
    fx.amounts._conn.execute("UPDATE detected_fines SET raw_data = ?, due_date = ? WHERE external_fine_id = 'R1'",
                             (json.dumps(raw), due_date))
    fx.amounts._conn.commit()
    fx.run_days(_OUTSIDE, _OUTSIDE + timedelta(days=3))
    assert fx.gc.calls == []


def test_fine_within_its_term_is_not_refined(fx):
    fx.receipt(term_end=date(2026, 11, 20))
    fx.run_days(_OUTSIDE, date(2026, 11, 20))
    assert fx.gc.calls == []


def test_receipt_with_an_amount_is_not_refined_again(fx):
    fx.receipt()
    fx.amounts.store_amount(car_number="AA111BB", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=datetime(2026, 11, 2, 9, 0), source="auto", check_id=None)
    assert fx.service.overdue_initial_candidates(_OUTSIDE) == []
    fx.run_days(_OUTSIDE, date(2026, 11, 30))
    assert fx.gc.calls == []


@pytest.mark.parametrize("link", ["none", "manager_only"])
def test_monitored_cars_without_a_client_are_refined_too(fx, link):
    """Решение владельца 2026-12-06: номера менеджеров без клиента — тоже."""
    fx.receipt(owner=None if link == "none" else _MANAGER)
    fx.run_days(_OUTSIDE, _OUTSIDE + timedelta(days=2))
    assert [(c.trigger, c.check_date) for c in _checks(fx)] == [(TRIGGER_OVERDUE_INITIAL, _OUTSIDE)]


@pytest.mark.parametrize("link", ["none", "manager_only"])
def test_switched_off_all_monitored_keeps_cars_without_a_client_out(fx, link):
    fx.receipt(owner=None if link == "none" else _MANAGER)
    fx.service._all_monitored_enabled = False
    fx.run_days(_OUTSIDE, _OUTSIDE + timedelta(days=2))
    assert fx.gc.calls == []


# ---- 3–5, 12. Показ суммы и уведомления (сквозные, через бота) ----


def _ui_auto(fx, day: date):
    fx.service._auto_enabled = True
    fx.service._sleep = _instant
    fx.clock_now = datetime.combine(day, time(13, 5), tzinfo=_TBILISI).astimezone(timezone.utc)


@pytest.fixture()
def ui(tmp_path):
    fixture = _UiFixture(tmp_path)
    yield fixture
    fixture.close()


@pytest.mark.parametrize("gc_amount, expected", [
    (300.0, ["🧾 Первоначальный штраф: 100 ₾", "💰 К оплате: 300 ₾", "⚠️ Срок оплаты истёк. Сумма штрафа увеличилась."]),
    (100.0, ["🧾 Штраф: 100 ₾", "💰 К оплате: 100 ₾", "⚠️ Срок оплаты истёк."]),
])
async def test_refined_amount_is_saved_and_shown_without_a_historical_notification(ui, gc_amount, expected):
    today = _today_tbilisi()
    ui.controller._today = lambda: today
    task, subscription = _dated_car(ui, _CAR, [("GE1", 100)], last_date=today - timedelta(days=15))  # вне окна
    await ui.check(task)
    before = ui.controller._payable_amount.repository.amounts_for_cars([_CAR])
    assert before == {}
    reply = await ui.controller.handle_check_now_choice(subscription.id, telegram_user_id=_OWNER)
    assert reply.text.splitlines()[-3:] == [
        "🧾 Первоначальный штраф: 100 ₾", "💰 К оплате: требуется уточнение", "⚠️ Срок оплаты истёк.",
    ]

    ui.gc.amounts["GE1"] = gc_amount
    _ui_auto(ui, today)
    assert await ui.service.run_auto_once() == "completed"
    assert ui.gc.calls == ["GE1"]
    refreshed = format_refreshed_at(ui.clock_now, tz=_TBILISI)

    reply = await ui.controller.handle_check_now_choice(subscription.id, telegram_user_id=_OWNER)
    assert reply.text.splitlines()[-4:] == [*expected, refreshed]
    card = await ui.controller.handle_payable_amount_refresh(subscription.id, telegram_user_id=_OWNER, chat_id=_OWNER)
    assert card.text.splitlines()[:5] == [card.text.splitlines()[0], *expected, refreshed]
    assert ui.gc.calls == ["GE1"]  # 🔎 и «🔄» сразу после уточнения новых сессий не открывают
    stored = ui.amounts.get_amount(_CAR, "GE1")
    assert (stored.amount, stored.source) == (gc_amount, TRIGGER_OVERDUE_INITIAL)

    # Первичная актуализация — не увеличение: ни событий, ни сообщений клиенту и оператору.
    ui.control.pause()
    ui.control.resume(client_excluded=0, operator_excluded=0, at=datetime(2026, 11, 1))
    channel = _OperatorChannel()
    operator = _operator(ui, channel)
    await ui.delivery.run_once()
    await operator.run_once()
    assert ui.amounts.count_events() == 0 and ui.sender.sent == [] and channel.texts == []


async def test_later_real_increase_reaches_the_client_and_the_operator(ui):
    today = _today_tbilisi()
    # Срок истёк 31 день назад: сегодня — первый день окна периода 2.
    task, subscription = _dated_car(ui, _CAR, [("GE1", 50)], last_date=today - timedelta(days=31))
    await ui.check(task)
    _link_client(ui)
    ui.control.pause()
    ui.control.resume(client_excluded=0, operator_excluded=0, at=datetime(2026, 11, 1))
    channel = _OperatorChannel()
    operator = _operator(ui, channel)

    ui.gc.amounts["GE1"] = 150.0
    _ui_auto(ui, today - timedelta(days=10))  # между окнами периодов 1 и 2
    await ui.service.run_auto_once()
    assert [c.trigger for c in ui.amounts.checks_for_receipt(_CAR, "GE1")] == [TRIGGER_OVERDUE_INITIAL]
    await ui.delivery.run_once()
    await operator.run_once()
    assert ui.sender.sent == [] and channel.texts == []  # первое значение — молча

    ui.gc.amounts["GE1"] = 300.0
    _ui_auto(ui, today)  # окно периода 2: обычная проверка увеличения
    await ui.service.run_auto_once()
    checks = ui.amounts.checks_for_receipt(_CAR, "GE1")
    assert [(c.trigger, c.period_index) for c in checks] == [(TRIGGER_OVERDUE_INITIAL, None), (TRIGGER_AUTO, 2)]
    events = ui.amounts.events_since(_EPOCH)
    assert [(e.old_amount, e.new_amount) for e in events] == [(150.0, 300.0)]

    await ui.delivery.run_once()
    await operator.run_once()
    assert [chat_id for chat_id, _, _ in ui.sender.sent] == [_OWNER]
    assert ui.sender.sent[0][1].splitlines()[0] == "⚠️ Сумма штрафа увеличилась!"
    assert len(channel.texts) == 1
    assert "💰 Было к оплате: 150 ₾" in channel.texts[0] and "💰 Стало к оплате: 300 ₾" in channel.texts[0]


# ---- Настройки ----


def test_settings_default_on_and_can_be_switched_off(tmp_path, monkeypatch):
    from test_settings_payable_amount import _load  # noqa: E402

    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    default = _load(tmp_path / "a", monkeypatch, {})
    assert default.payable_amount_overdue_initial_enabled is True
    assert default.payable_amount_max_overdue_initial_per_day is None
    custom = _load(tmp_path / "b", monkeypatch, {
        "payable_amount_overdue_initial_enabled": False, "payable_amount_max_overdue_initial_per_day": 5,
    })
    assert custom.payable_amount_overdue_initial_enabled is False
    assert custom.payable_amount_max_overdue_initial_per_day == 5


def test_cli_plan_shows_the_initial_refinement_queue(fx, capsys):
    from types import SimpleNamespace

    from scripts import georgia_payable_amount as cli

    fx.receipt(car="AA011BB", protocol="A1")  # вне окна — первоначальное
    fx.receipt(car="CC033DD", protocol="C1", term_end=date(2026, 11, 10))  # окно периода 1
    ctx = SimpleNamespace(service=fx.service, fine_monitor=SimpleNamespace(
        payable_amount_max_auto_sessions_per_day=None, payable_amount_max_sessions_per_day=40,
    ))
    cli._plan(ctx, _OUTSIDE)
    out = capsys.readouterr().out
    assert "квитанций к проверке 2; сессий Georgian Card будет не больше 2" in out
    assert "первоначальное уточнение просроченных без суммы: 1 (не больше 20 в сутки)" in out
    assert "период 1 (30 дней): 1" in out
    assert "AA011BB" not in out and fx.gc.calls == []
