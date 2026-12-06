"""Немедленное уточнение суммы просроченного штрафа и номера менеджеров без
клиента (решение владельца 2026-12-06, поверх PR #94).

Georgian Card — mock, БД — настоящий SQLite во временной папке; ни одного
реального запроса.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

from reader.fines.models import UNLIMITED_END_DATE  # noqa: E402
from reader.fines.payable_amount import (  # noqa: E402
    OUTCOME_BLOCKED,
    OUTCOME_OK,
    OUTCOME_REFUSED,
    OUTCOME_TIMEOUT,
    REFUSAL_RESERVED,
    REFUSAL_STALE_REFRESH_DAILY_LIMIT,
    REFUSAL_STALE_REFRESH_DONE,
    STALE_REFRESH_MAX_ATTEMPTS,
    TRIGGER_AUTO,
    TRIGGER_MANUAL,
    TRIGGER_OVERDUE_INITIAL,
    TRIGGER_STALE_REFRESH,
)
from reader.fines.payment_status import PAYMENT_PAID  # noqa: E402
from reader.public_bot.payable_amount_service import run_payable_amount_loop  # noqa: E402
from reader.public_bot.payable_amount_texts import (  # noqa: E402
    PLANNED_REFRESH_TEXT,
    ReceiptAmount,
    format_payable_lines,
    format_refreshed_at,
    summarize,
)
from test_georgia_payable_amount_schedule import _CLIENT, _MANAGER, _TBILISI, _Fixture, _tbilisi  # noqa: E402
from test_georgia_payable_amount_ui import (  # noqa: E402
    _CAR,
    _OWNER,
    _Fixture as _UiFixture,
    _dated_car,
    _instant,
    _link_client,
    _OperatorChannel,
    _operator,
    _today_tbilisi,
)

# Окончательный срок 31.10 (_Fixture): окно периода 1 — 01.11–10.11, период 2 — с 01.12.
_DAY = date(2026, 11, 15)  # между окнами
_EPOCH = datetime(2000, 1, 1)
_OTHER_CLIENT = 7_000_002


@pytest.fixture()
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _immediate(fx) -> int:
    return asyncio.run(fx.service.run_immediate_once())


def _checks(fx, protocol="R1", car="AA111BB"):
    return fx.amounts.checks_for_receipt(car, protocol)


def _after_pass(fx, day: date = _DAY, hh: int = 15, mm: int = 44) -> None:
    """Дневной проход дня уже прошёл (пустой), сейчас hh:mm по Тбилиси."""
    fx.at(day)
    assert fx.run() == "completed"
    fx.at(day, hh, mm)


def _task(fx, car="AA111BB"):
    return fx._tasks_by_car[car]


# ---- 1. Номер добавили после дневного прохода -> уточнение сразу ----


def test_car_added_after_the_daily_pass_is_refined_right_away(fx):
    _after_pass(fx)
    fx.receipt(base=100.0)  # клиент добавил номер в 15:44, проверка police.ge нашла просроченный штраф
    fx.gc.amounts["R1"] = 300.0
    assert fx.run() is None  # дневной проход сегодня уже был
    assert _immediate(fx) == 1
    assert [(c.trigger, c.check_date) for c in _checks(fx)] == [(TRIGGER_OVERDUE_INITIAL, _DAY)]
    stored = fx.amounts.get_amount("AA111BB", "R1")
    assert (stored.amount, stored.first_amount) == (300.0, 300.0)
    assert fx.amounts.count_events() == 0  # первое значение — молча
    assert _immediate(fx) == 0 and len(fx.gc.calls) == 1  # следующий тик — ничего


def test_the_background_loop_refines_between_daily_passes(fx):
    _after_pass(fx)
    fx.receipt()

    async def two_ticks():
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError

        original = asyncio.sleep
        asyncio.sleep = fake_sleep
        try:
            with pytest.raises(asyncio.CancelledError):
                await run_payable_amount_loop(fx.service, poll_interval_seconds=60)
        finally:
            asyncio.sleep = original

    asyncio.run(two_ticks())
    assert [c.trigger for c in _checks(fx)] == [TRIGGER_OVERDUE_INITIAL]


# ---- 2. Номер менеджера без клиента ----


@pytest.mark.parametrize("owner", [None, _MANAGER])
def test_manager_car_without_a_client_is_refined_right_away(fx, owner):
    _after_pass(fx)
    fx.receipt(owner=owner)
    assert _immediate(fx) == 1
    assert [c.trigger for c in _checks(fx)] == [TRIGGER_OVERDUE_INITIAL]


def test_client_cars_go_before_manager_cars(fx):
    _after_pass(fx)
    fx.receipt(car="AA011BB", protocol="M1", owner=None)
    fx.receipt(car="BB022CC", protocol="C1", owner=_CLIENT)
    assert _immediate(fx) == 2
    assert fx.gc.calls == [("BB022CC", "C1"), ("AA011BB", "M1")]


# ---- 3. Несколько просроченных квитанций одного номера ----


def test_several_overdue_receipts_of_one_car_are_refined_one_by_one(fx):
    _after_pass(fx)
    for protocol in ("R1", "R2", "R3"):
        fx.receipt(protocol=protocol)
    sleeps = []

    async def record_sleep(seconds):
        sleeps.append(seconds)

    fx.service._sleep = record_sleep
    fx.service._limits = type(fx.service._limits)(auto_delay_seconds=30)
    assert _immediate(fx) == 3
    assert sorted(protocol for _, protocol in fx.gc.calls) == ["R1", "R2", "R3"]
    assert sleeps == [30, 30, 30]  # строго по одной, с паузой
    assert _immediate(fx) == 0


# ---- 4. Один номер у двух пользователей ----


def test_one_car_followed_by_two_users_opens_one_session_per_receipt(fx):
    _after_pass(fx)
    fx.receipt()
    fx.subscriptions.create(
        monitoring_task_id=_task(fx).id, car_number="AA111BB", telegram_user_id=_OTHER_CLIENT,
        telegram_chat_id=_OTHER_CLIENT, telegram_username=None, start_date=date(2026, 9, 1),
        end_date=UNLIMITED_END_DATE,
    )
    assert _immediate(fx) == 1
    assert _immediate(fx) == 0
    fx.run_days(_DAY + timedelta(days=1), _DAY + timedelta(days=3))
    assert len(fx.gc.calls) == 1


# ---- 5. Мониторинг бессрочный: старые даты не мешают ----


def test_old_end_dates_and_expired_subscriptions_do_not_block_the_refinement(fx):
    _after_pass(fx)
    fx.receipt()
    fx.subscriptions._conn.execute(
        "UPDATE fine_monitoring_subscriptions SET status = 'expired', end_date = '2026-10-01'")
    fx.subscriptions._conn.commit()
    fx.tasks._conn.execute("UPDATE fine_monitoring_tasks SET end_date = '2026-10-01'")
    fx.tasks._conn.commit()
    assert fx.service.client_linked_car_numbers(["AA111BB"], today=_DAY) == set()  # клиентской связи нет
    assert _immediate(fx) == 1


# ---- 6. Мониторинг остановлен вручную ----


def test_manually_stopped_subscription_gets_no_refinement(fx):
    _after_pass(fx)
    fx.receipt()
    subscription = fx.subscriptions.list_by_car_number("AA111BB")[0]
    fx.subscriptions.stop_by_owner_or_creator(subscription.id, telegram_user_id=_CLIENT)
    assert _immediate(fx) == 0
    fx.run_days(_DAY + timedelta(days=1), date(2026, 12, 2))  # и в проходах, и в окне периода 2
    assert fx.gc.calls == []


def test_one_user_stopped_but_another_still_follows_the_car(fx):
    _after_pass(fx)
    fx.receipt()
    fx.subscriptions.create(
        monitoring_task_id=_task(fx).id, car_number="AA111BB", telegram_user_id=_OTHER_CLIENT,
        telegram_chat_id=_OTHER_CLIENT, telegram_username=None, start_date=date(2026, 9, 1),
        end_date=UNLIMITED_END_DATE,
    )
    first = [s for s in fx.subscriptions.list_by_car_number("AA111BB") if s.telegram_user_id == _CLIENT][0]
    fx.subscriptions.stop_by_owner_or_creator(first.id, telegram_user_id=_CLIENT)
    assert _immediate(fx) == 1


def test_task_stopped_by_a_manager_gets_no_refinement(fx):
    _after_pass(fx)
    fx.receipt(owner=None)
    fx.tasks.set_status(_task(fx).id, "stopped")
    assert _immediate(fx) == 0
    fx.run_days(_DAY + timedelta(days=1), date(2026, 12, 2))
    assert fx.gc.calls == []


def test_monitored_car_numbers_rule(fx):
    fx.receipt(car="AA011BB", owner=None)  # без подписок
    fx.receipt(car="BB022CC", owner=_CLIENT)  # клиент
    fx.receipt(car="CC033DD", owner=_CLIENT)  # клиент остановил
    fx.receipt(car="DD044EE", owner=None)  # задача остановлена
    fx.receipt(car="EE055FF", owner=_CLIENT)  # архивный дубль + активная
    stopped = fx.subscriptions.list_by_car_number("CC033DD")[0]
    fx.subscriptions.stop_by_owner_or_creator(stopped.id, telegram_user_id=_CLIENT)
    fx.tasks.set_status(_task(fx, "DD044EE").id, "stopped")
    fx.subscriptions._conn.execute(
        "INSERT INTO fine_monitoring_subscriptions (monitoring_task_id, car_number, telegram_user_id, "
        "telegram_chat_id, status, start_date, end_date) VALUES (?, 'EE055FF', ?, ?, 'archived', '2026-09-01', "
        "'2026-10-01')",
        (_task(fx, "EE055FF").id, _OTHER_CLIENT, _OTHER_CLIENT),
    )
    fx.subscriptions._conn.commit()
    assert fx.subscriptions.monitored_car_numbers() == {"AA011BB", "BB022CC", "EE055FF"}


# ---- 7. Квота: перенос, резерв для проверок периодов ----


def test_exhausted_daily_limit_keeps_the_receipt_queued_until_the_next_day(tmp_path):
    fixture = _Fixture(tmp_path, max_sessions_per_day=1)
    _after_pass(fixture)
    fixture.receipt()
    fixture.amounts.begin_check(  # ручное уточнение другого номера уже взяло всю квоту дня
        car_number="ZZ999ZZ", protocol_no="M1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=_DAY, started_at=_tbilisi(_DAY, 15, 0), max_sessions_per_day=1,
    )
    assert _immediate(fixture) == 0 and fixture.gc.calls == []
    fixture.at(_DAY, 18, 0)
    assert _immediate(fixture) == 0
    fixture.at(_DAY + timedelta(days=1), 9, 0)  # утро следующего дня, проход ещё не прошёл
    assert _immediate(fixture) == 1
    fixture.close()


def test_immediate_refinement_leaves_the_quota_of_todays_period_checks(tmp_path):
    fixture = _Fixture(tmp_path, max_sessions_per_day=3, max_overdue_initial_per_day=3)  # держит именно резерв
    # Две квитанции в окне периода 1 (срок 10.11), сумма уже есть — сегодня их проверка периода.
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2")):
        fixture.receipt(car=car, protocol=protocol, term_end=date(2026, 11, 10))
        fixture.amounts.store_amount(car_number=car, protocol_no=protocol, amount=50.0, currency="GEL",
                                     observed_at=_tbilisi(date(2026, 11, 12), 13, 5), source=TRIGGER_AUTO,
                                     check_id=None)
    for car, protocol in (("AA011BB", "A1"), ("BB022CC", "B1")):
        fixture.receipt(car=car, protocol=protocol)  # вне окна, без суммы
    fixture.at(_DAY, 9, 0)  # до дневного прохода
    assert len(fixture.service.auto_candidates(_DAY)) == 2
    assert _immediate(fixture) == 1  # 3 − 2 в резерве = 1
    assert fixture.gc.calls == [("AA011BB", "A1")]
    refused = fixture.amounts.begin_check(
        car_number="BB022CC", protocol_no="B1", trigger=TRIGGER_OVERDUE_INITIAL, period_index=None,
        requested_by=None, check_date=_DAY, started_at=_tbilisi(_DAY, 9, 1), max_sessions_per_day=3, reserved=2,
    )
    assert refused == REFUSAL_RESERVED
    fixture.at(_DAY)
    assert fixture.run() == "stopped"  # проверки периодов прошли, дальше — общий лимит
    assert fixture.amounts.get_run(_DAY).stop_reason == "daily_limit"
    assert sorted(fixture.gc.calls[1:]) == [("CC033DD", "C1"), ("CC333DD", "C2")]
    fixture.at(_DAY, 16, 0)
    assert _immediate(fixture) == 0  # общий лимит 3 исчерпан
    fixture.at(_DAY + timedelta(days=1), 9, 0)
    fixture.service._limits = type(fixture.service._limits)(max_sessions_per_day=40, auto_delay_seconds=0)
    assert _immediate(fixture) == 1 and fixture.gc.calls[-1] == ("BB022CC", "B1")
    fixture.close()


def _period_and_initial_receipts(fixture) -> None:
    """Две клиентские квитанции в окне периода 1 (сумма есть — сегодня их
    проверка периода) и две просроченные без суммы вне окна."""
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2")):
        fixture.receipt(car=car, protocol=protocol, term_end=date(2026, 11, 10))
        fixture.amounts.store_amount(car_number=car, protocol_no=protocol, amount=50.0, currency="GEL",
                                     observed_at=_tbilisi(date(2026, 11, 12), 13, 5), source=TRIGGER_AUTO,
                                     check_id=None)
    for car, protocol in (("AA011BB", "A1"), ("BB022CC", "B1")):
        fixture.receipt(car=car, protocol=protocol)


def test_reserve_also_holds_within_the_automatic_cap(tmp_path):
    fixture = _Fixture(tmp_path, max_auto_sessions_per_day=3, max_overdue_initial_per_day=3)
    _period_and_initial_receipts(fixture)
    fixture.at(_DAY, 9, 0)  # до дневного прохода
    assert _immediate(fixture) == 1  # автоматический лимит 3 − 2 в резерве = 1
    refused = fixture.amounts.begin_check(
        car_number="BB022CC", protocol_no="B1", trigger=TRIGGER_OVERDUE_INITIAL, period_index=None,
        requested_by=None, check_date=_DAY, started_at=_tbilisi(_DAY, 9, 1), max_sessions_per_day=40,
        max_auto_per_day=3, reserved=2,
    )
    assert refused == REFUSAL_RESERVED
    fixture.at(_DAY)
    fixture.run()
    # Клиентские проверки периодов прошли, хотя утром уже было уточнение.
    assert sorted(fixture.gc.calls[1:3]) == [("CC033DD", "C1"), ("CC333DD", "C2")]
    fixture.close()


@pytest.mark.parametrize("run_state", ["missing", "stuck_running"])
def test_no_reserve_after_the_window_when_todays_pass_can_no_longer_run(tmp_path, run_state):
    fixture = _Fixture(tmp_path, max_sessions_per_day=3, max_overdue_initial_per_day=3)
    _period_and_initial_receipts(fixture)
    if run_state == "stuck_running":
        fixture.amounts.start_run(_DAY, at=_tbilisi(_DAY, 13, 0))  # процесс упал посреди прохода
    fixture.at(_DAY, 15, 0)  # окно 13:00–14:00 прошло: сегодня проход уже не начнётся
    assert _immediate(fixture) == 2  # резерв не держится
    fixture.close()


def test_immediate_waits_for_the_daily_pass_inside_its_window(fx):
    fx.receipt()
    fx.at(_DAY, 13, 0)  # окно прохода, проход ещё не начат
    assert _immediate(fx) == 0
    assert fx.run() == "completed"  # проход сам взял квитанцию
    assert [c.trigger for c in _checks(fx)] == [TRIGGER_OVERDUE_INITIAL]
    fx.receipt(protocol="R2")  # новый штраф после прохода, окно ещё открыто
    fx.at(_DAY, 13, 40)
    assert _immediate(fx) == 1
    assert [c.trigger for c in _checks(fx, "R2")] == [TRIGGER_OVERDUE_INITIAL]


# ---- 8. Перезапуск: очередь не теряется, повторов нет ----


def test_queue_survives_a_restart(tmp_path):
    first = _Fixture(tmp_path, max_sessions_per_day=1)
    _after_pass(first)
    first.receipt()
    first.amounts.begin_check(
        car_number="ZZ999ZZ", protocol_no="M1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=_DAY, started_at=_tbilisi(_DAY, 15, 0), max_sessions_per_day=1,
    )
    assert _immediate(first) == 0
    first.close()
    # Перезапуск процесса: новый сервис на той же базе — никакой памяти об очереди.
    second = _Fixture(tmp_path, max_sessions_per_day=1)
    second.at(_DAY + timedelta(days=1), 8, 0)
    assert _immediate(second) == 1
    assert [c.trigger for c in _checks(second)] == [TRIGGER_OVERDUE_INITIAL]
    second.close()


def test_session_cut_by_a_restart_is_not_repeated_the_same_day(fx):
    _after_pass(fx)
    fx.receipt()
    fx.amounts.begin_check(  # процесс упал посреди сессии
        car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_OVERDUE_INITIAL, period_index=None,
        requested_by=None, check_date=_DAY, started_at=_tbilisi(_DAY, 15, 40), max_sessions_per_day=40,
    )
    fx.at(_DAY, 15, 42)
    assert _immediate(fx) == 0
    fx.at(_DAY, 18, 0)  # аренда истекла — но сегодня по квитанции уже была сессия
    assert _immediate(fx) == 0 and fx.gc.calls == []
    fx.at(_DAY + timedelta(days=1), 8, 0)
    assert _immediate(fx) == 1


def test_receipt_refreshed_by_hand_while_the_queue_runs_is_not_refined_again_that_day(fx):
    _after_pass(fx)
    fx.receipt(protocol="R1")
    fx.receipt(protocol="R2")
    original = fx.gc.fetch_amount

    async def fetch_while_r2_is_refreshed_by_hand(**kwargs):
        if kwargs["protocol_no"] == "R1":  # тем временем клиент нажал «🔄 Уточнить сумму» по R2 — не вышло
            check_id = fx.amounts.begin_check(
                car_number="AA111BB", protocol_no="R2", trigger=TRIGGER_MANUAL, period_index=None,
                requested_by=_CLIENT, check_date=_DAY, started_at=_tbilisi(_DAY, 15, 44), max_sessions_per_day=40,
            )
            fx.amounts.finish_check(check_id, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(_DAY, 15, 45))
        return await original(**kwargs)

    fx.gc.fetch_amount = fetch_while_r2_is_refreshed_by_hand
    assert _immediate(fx) == 1
    assert fx.gc.calls == [("AA111BB", "R1")]  # по R2 сегодня сессия уже была


# ---- 9–10. Нет окончательного срока, оплачен ----


@pytest.mark.parametrize("raw, due_date", [
    ({"lastDate": "2026-10-31"}, "2026-10-31"),  # только предварительный срок
    ({}, None),
])
def test_unknown_final_term_gets_no_immediate_refinement(fx, raw, due_date):
    _after_pass(fx)
    fx.receipt()
    fx.amounts._conn.execute("UPDATE detected_fines SET raw_data = ?, due_date = ? WHERE external_fine_id = 'R1'",
                             (json.dumps(raw), due_date))
    fx.amounts._conn.commit()
    assert _immediate(fx) == 0 and fx.gc.calls == []


def test_paid_fine_gets_no_immediate_refinement(fx):
    _after_pass(fx)
    status = fx.receipt()
    fx.status_repository.update_payment(
        status.id, payment_status=PAYMENT_PAID, source="receipt", note="BOG 1", actor_user_id=_MANAGER,
        at=datetime(2026, 11, 15, 12, 0), event="paid",
    )
    assert _immediate(fx) == 0 and fx.gc.calls == []


def test_fine_within_its_term_gets_no_immediate_refinement(fx):
    _after_pass(fx)
    fx.receipt(term_end=date(2026, 11, 20))
    assert _immediate(fx) == 0


# ---- 13. Проверки периодов продолжаются ----


def test_period_checks_continue_after_an_immediate_refinement_inside_a_window(fx):
    fx.receipt(term_end=date(2026, 11, 10))  # окно периода 1: 11.11–20.11
    fx.at(_DAY, 9, 0)
    assert _immediate(fx) == 1  # до прохода: проверка периода по ней сегодня уже не откроется
    fx.at(_DAY)
    assert fx.run() == "completed"
    fx.run_days(_DAY + timedelta(days=1), _DAY + timedelta(days=2))
    assert [(c.trigger, c.check_date.day) for c in _checks(fx)] == [
        (TRIGGER_OVERDUE_INITIAL, 15), (TRIGGER_AUTO, 16), (TRIGGER_AUTO, 17),
    ]


def test_refusal_of_the_refinement_inside_a_window_closes_that_period(fx):
    fx.receipt(term_end=date(2026, 11, 10))  # окно периода 1: 11.11–20.11
    fx.gc.outcomes = [OUTCOME_REFUSED]
    fx.at(_DAY, 9, 0)
    assert _immediate(fx) == 1
    fx.run_days(_DAY, _DAY + timedelta(days=2))
    # МВД отказало в оплате — проверки этого периода больше не нужны.
    assert [c.trigger for c in _checks(fx)] == [TRIGGER_OVERDUE_INITIAL]


# ---- 14. Устаревшие суммы номеров без клиента: не больше 5 в сутки, молча ----


def _stale_operator_receipts(fixture, count: int) -> list[tuple[str, str]]:
    keys = []
    for index in range(count):
        car, protocol = f"OP{index}00AA", f"S{index}"
        fixture.receipt(car=car, protocol=protocol, base=100.0, owner=None)
        fixture.amounts.store_amount(car_number=car, protocol_no=protocol, amount=150.0, currency="GEL",
                                     observed_at=_tbilisi(date(2026, 11, 2), 13, 5), source="initial", check_id=None)
        keys.append((car, protocol))
    return keys


def test_stale_amounts_of_cars_without_a_client_take_at_most_five_a_day_silently(tmp_path):
    fixture = _Fixture(tmp_path)
    keys = _stale_operator_receipts(fixture, 7)  # суммы 02.11 (период 1), 05.12 — окно периода 2
    for _, protocol in keys:
        fixture.gc.amounts[protocol] = 300.0
    day = date(2026, 12, 5)
    fixture.at(day)
    assert fixture.run() == "completed"
    assert [fixture.amounts.checks_for_receipt(*key)[-1].trigger for key in keys[:5]] == [TRIGGER_STALE_REFRESH] * 5
    assert len(fixture.gc.calls) == 5  # не больше 5 в сутки, остальные — завтра
    assert fixture.amounts.count_events() == 0  # догоняющее — без рассылки
    assert fixture.amounts.get_amount(*keys[0]).amount == 300.0  # сумма обновлена
    fixture.at(day, 16, 0)
    assert _immediate(fixture) == 0  # немедленное уточнение их не берёт (сумма есть)

    # День 2: ещё 2 догоняющих. Уже догнанные: увеличение, найденное в окне,
    # закрывает период 2 (как любое увеличение в окне) — проверок нет.
    fixture.at(day + timedelta(days=1))
    assert fixture.run() == "completed"
    assert len(fixture.gc.calls) == 7
    assert [len(fixture.amounts.checks_for_receipt(*key)) for key in keys] == [1] * 7
    assert fixture.amounts.count_events() == 0

    # Период 3 (с 31.12): обычный мониторинг всех семи, увеличение рассылается.
    for _, protocol in keys:
        fixture.gc.amounts[protocol] = 450.0
    fixture.at(date(2026, 12, 31))
    assert fixture.run() == "completed"
    assert [fixture.amounts.checks_for_receipt(*key)[-1].trigger for key in keys] == [TRIGGER_AUTO] * 7
    assert fixture.amounts.count_events() == 7
    fixture.close()


def test_stale_catch_up_waits_for_the_other_parts_of_the_pass(tmp_path):
    fixture = _Fixture(tmp_path, max_sessions_per_day=3)
    _stale_operator_receipts(fixture, 3)
    for car, protocol in (("CC033DD", "C1"), ("CC333DD", "C2")):  # клиентские, окно периода 2 (срок 31.10)
        fixture.receipt(car=car, protocol=protocol)
    fixture.at(date(2026, 12, 5))
    assert fixture.run() == "stopped"  # общий лимит
    assert [protocol for _, protocol in fixture.gc.calls] == ["C1", "C2", "S0"]
    fixture.close()


def test_stale_refresh_insert_guards(fx):
    since = _tbilisi(date(2026, 12, 1), 10, 0)
    fx.amounts.store_amount(car_number="AA111BB", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=_tbilisi(date(2026, 11, 2), 13, 5), source="initial", check_id=None)

    def begin(day, minute=5, **kwargs):
        return fx.amounts.begin_check(
            car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_STALE_REFRESH, period_index=None,
            requested_by=None, check_date=day, started_at=_tbilisi(day, 13, minute), max_sessions_per_day=40,
            stale_before=since, **kwargs,
        )

    day = date(2026, 12, 5)
    first = begin(day)
    assert isinstance(first, int)
    fx.amounts.finish_check(first, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(day, 13, 6))
    assert begin(day, 20) == REFUSAL_STALE_REFRESH_DONE  # раз в сутки
    for offset in range(1, STALE_REFRESH_MAX_ATTEMPTS):
        check_id = begin(day + timedelta(days=offset))
        fx.amounts.finish_check(check_id, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(day, 14, 0))
    assert begin(day + timedelta(days=10)) == REFUSAL_STALE_REFRESH_DONE  # попытки исчерпаны
    # сумма свежее отметки — догонять нечего
    fx.amounts.store_amount(car_number="BB222CC", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=_tbilisi(date(2026, 12, 2), 13, 5), source="auto", check_id=None)
    assert fx.amounts.begin_check(
        car_number="BB222CC", protocol_no="R1", trigger=TRIGGER_STALE_REFRESH, period_index=None,
        requested_by=None, check_date=day, started_at=_tbilisi(day, 13, 30), max_sessions_per_day=40,
        stale_before=since,
    ) == REFUSAL_STALE_REFRESH_DONE
    # доля в сутки
    for index, car in enumerate(("C1", "C2")):
        fx.amounts.store_amount(car_number=car, protocol_no="R1", amount=150.0, currency="GEL",
                                observed_at=_tbilisi(date(2026, 11, 2), 13, 5), source="initial", check_id=None)
    assert isinstance(fx.amounts.begin_check(
        car_number="C1", protocol_no="R1", trigger=TRIGGER_STALE_REFRESH, period_index=None, requested_by=None,
        check_date=day, started_at=_tbilisi(day, 13, 40), max_sessions_per_day=40, stale_before=since,
        max_stale_refresh_per_day=2,
    ), int)
    assert fx.amounts.begin_check(
        car_number="C2", protocol_no="R1", trigger=TRIGGER_STALE_REFRESH, period_index=None, requested_by=None,
        check_date=day, started_at=_tbilisi(day, 13, 41), max_sessions_per_day=40, stale_before=since,
        max_stale_refresh_per_day=2,
    ) == REFUSAL_STALE_REFRESH_DAILY_LIMIT


def test_stale_catch_up_is_not_pending_after_any_session_of_the_day(fx):
    since = _tbilisi(date(2026, 12, 1), 10, 0)
    day = date(2026, 12, 5)
    fx.amounts.store_amount(car_number="AA111BB", protocol_no="R1", amount=150.0, currency="GEL",
                            observed_at=_tbilisi(date(2026, 11, 2), 13, 5), source="initial", check_id=None)
    assert fx.amounts.stale_refresh_pending("AA111BB", "R1", day, stale_before=since)
    manual = fx.amounts.begin_check(  # ручное «🔄» сегодня с ошибкой — сумма осталась старой
        car_number="AA111BB", protocol_no="R1", trigger=TRIGGER_MANUAL, period_index=None, requested_by=_CLIENT,
        check_date=day, started_at=_tbilisi(day, 10, 0), max_sessions_per_day=40,
    )
    fx.amounts.finish_check(manual, outcome=OUTCOME_TIMEOUT, finished_at=_tbilisi(day, 10, 1))
    assert not fx.amounts.stale_refresh_pending("AA111BB", "R1", day, stale_before=since)
    assert fx.amounts.stale_refresh_pending("AA111BB", "R1", day + timedelta(days=1), stale_before=since)


def test_failed_catch_up_falls_back_to_silent_period_checks(tmp_path):
    fixture = _Fixture(tmp_path)
    keys = _stale_operator_receipts(fixture, 1)
    fixture.gc.outcomes = [OUTCOME_TIMEOUT] * STALE_REFRESH_MAX_ATTEMPTS
    fixture.gc.amounts["S0"] = 300.0
    fixture.run_days(date(2026, 12, 1), date(2026, 12, 4))
    triggers = [check.trigger for check in fixture.amounts.checks_for_receipt(*keys[0])]
    assert triggers == [TRIGGER_STALE_REFRESH] * STALE_REFRESH_MAX_ATTEMPTS + [TRIGGER_AUTO]
    assert fixture.amounts.get_amount(*keys[0]).amount == 300.0
    assert fixture.amounts.count_events() == 0  # сумма до включения — увеличение не рассылается
    fixture.close()


def test_switched_off_stale_catch_up_leaves_old_amounts_to_silent_period_checks(tmp_path):
    fixture = _Fixture(tmp_path, max_stale_refresh_per_day=0)
    keys = _stale_operator_receipts(fixture, 2)
    for _, protocol in keys:
        fixture.gc.amounts[protocol] = 300.0
    fixture.at(date(2026, 12, 5))
    fixture.run()
    # 0 — догоняющее уточнение выключено: обычные проверки периода 2, молча.
    assert sorted(fixture.gc.calls) == sorted(keys)
    assert {c.trigger for key in keys for c in fixture.amounts.checks_for_receipt(*key)} == {TRIGGER_AUTO}
    assert fixture.amounts.count_events() == 0
    fixture.close()


# ---- 15. 403/429: стоп, приостановка, лимиты не превышены ----


def test_gateway_block_stops_immediate_refinements_and_suspends_sessions(fx):
    _after_pass(fx)
    for protocol in ("R1", "R2", "R3"):
        fx.receipt(protocol=protocol)
    fx.gc.outcomes = [OUTCOME_BLOCKED]
    assert _immediate(fx) == 1
    assert len(fx.gc.calls) == 1 and fx.service.suspended()
    fx.at(_DAY, 18, 0)
    assert _immediate(fx) == 0
    fx.at(_DAY + timedelta(days=1))
    assert fx.run() == "stopped" and len(fx.gc.calls) == 1  # приостановка 24 ч держит и проход
    # блок не расходует попытку квитанции
    assert fx.amounts.overdue_initial_pending("AA111BB", sorted(p for _, p in fx.gc.calls)[0],
                                              _DAY + timedelta(days=2))


def test_errors_in_a_row_pause_immediate_refinements_until_tomorrow_even_after_a_restart(tmp_path):
    first = _Fixture(tmp_path)
    _after_pass(first)
    for protocol in ("R1", "R2", "R3"):
        first.receipt(protocol=protocol)
    first.gc.outcomes = [OUTCOME_TIMEOUT, OUTCOME_TIMEOUT]
    assert _immediate(first) == 2
    first.at(_DAY, 20, 0)
    assert _immediate(first) == 0  # пауза до конца дня
    first.close()
    second = _Fixture(tmp_path)  # перезапуск процесса — пауза в базе
    second.at(_DAY, 21, 0)
    assert _immediate(second) == 0 and second.gc.calls == []
    second.at(_DAY + timedelta(days=1), 9, 0)
    assert _immediate(second) == 3  # R3 и снова R1, R2 (по одной попытке потрачено)
    second.close()


def test_daily_pass_stopped_on_errors_keeps_immediate_refinements_off_until_tomorrow(fx):
    _period_and_initial_receipts(fx)
    fx.gc.outcomes = [OUTCOME_TIMEOUT, OUTCOME_TIMEOUT]  # клиентские проверки периодов — ошибки подряд
    fx.at(_DAY)
    assert fx.run() == "stopped" and fx.amounts.get_run(_DAY).stop_reason == "errors"
    fx.receipt(protocol="R1")  # новый просроченный штраф после прохода
    fx.at(_DAY, 13, 30)
    assert _immediate(fx) == 0
    fx.at(_DAY, 18, 0)
    assert _immediate(fx) == 0 and len(fx.gc.calls) == 2  # Georgian Card сегодня отвечал ошибками
    fx.at(_DAY + timedelta(days=1), 9, 0)
    assert _immediate(fx) == 3  # A1, B1 и R1 — на следующий день


def test_cars_without_a_client_leave_half_of_the_initial_share_to_clients(tmp_path):
    fixture = _Fixture(tmp_path, max_overdue_initial_per_day=4)
    _after_pass(fixture)
    for index in range(4):
        fixture.receipt(car=f"OP{index}00AA", protocol=f"M{index}", owner=None)
    assert _immediate(fixture) == 2  # половина доли (4) — номерам без клиента
    fixture.at(_DAY, 16, 0)
    assert _immediate(fixture) == 0
    fixture.receipt(car="AA111BB", protocol="R1")  # клиент добавил номер позже
    fixture.at(_DAY, 17, 0)
    assert _immediate(fixture) == 1 and fixture.gc.calls[-1] == ("AA111BB", "R1")
    fixture.at(_DAY + timedelta(days=1), 9, 0)
    assert _immediate(fixture) == 2  # остальные номера без клиента — на следующий день
    assert len(set(fixture.gc.calls)) == 5
    fixture.close()


def test_subscriptions_have_an_index_for_the_monitored_cars_query(fx):
    names = {row[0] for row in fx.subscriptions._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_fine_subscriptions_task_status" in names


def test_switched_off_immediate_keeps_the_daily_pass_only(fx):
    _after_pass(fx)
    fx.receipt()
    fx.service._immediate_enabled = False
    assert _immediate(fx) == 0
    fx.at(_DAY + timedelta(days=1))
    fx.run()
    assert [c.trigger for c in _checks(fx)] == [TRIGGER_OVERDUE_INITIAL]


# ---- Показ: «🔄 Уточнение суммы запланировано.» ----


def test_planned_line_follows_unknown_amounts_only():
    tz = _TBILISI
    planned = ReceiptAmount("P1", 100.0, None, None, overdue=True, planned=True)
    assert format_payable_lines(summarize([planned]), tz=tz) == [
        "💰 К оплате: требуется уточнение", "⚠️ Срок оплаты истёк.", PLANNED_REFRESH_TEXT,
    ]
    unplanned = ReceiptAmount("P1", 100.0, None, None, overdue=True)
    assert PLANNED_REFRESH_TEXT not in format_payable_lines(summarize([unplanned]), tz=tz)
    known = ReceiptAmount("P2", 50.0, 50.0, datetime(2026, 11, 15, 9, 0), overdue=True)
    lines = format_payable_lines(summarize([planned, known]), tz=tz)
    assert lines[-1] == PLANNED_REFRESH_TEXT and lines[0].startswith("💰 Предварительно к оплате")
    assert PLANNED_REFRESH_TEXT not in format_payable_lines(summarize([known]), tz=tz)


# ---- 11–12. Сквозные: карточка, молчаливое первое значение, последующее увеличение ----


@pytest.fixture()
def ui(tmp_path):
    fixture = _UiFixture(tmp_path)
    yield fixture
    fixture.close()


def _ui_at(ui, day: date, hh: int, mm: int) -> None:
    ui.service._auto_enabled = True
    ui.service._sleep = _instant
    ui.clock_now = datetime.combine(day, time(hh, mm), tzinfo=_TBILISI).astimezone(timezone.utc)


async def test_added_car_shows_planned_then_the_refined_amount_without_a_notification(ui):
    today = _today_tbilisi()
    ui.controller._today = lambda: today
    task, subscription = _dated_car(ui, _CAR, [("GE1", 100)], last_date=today - timedelta(days=15))
    await ui.check(task)
    _ui_at(ui, today, 15, 44)  # после дневного прохода
    reply = await ui.controller.handle_check_now_choice(subscription.id, telegram_user_id=_OWNER)
    assert reply.text.splitlines()[-4:] == [
        "🧾 Первоначальный штраф: 100 ₾", "💰 К оплате: требуется уточнение", "⚠️ Срок оплаты истёк.",
        PLANNED_REFRESH_TEXT,
    ]
    assert ui.gc.calls == []  # 🔎 сессий не открывает

    ui.gc.amounts["GE1"] = 300.0
    assert await ui.service.run_immediate_once() == 1
    refreshed = format_refreshed_at(ui.clock_now, tz=_TBILISI)
    reply = await ui.controller.handle_check_now_choice(subscription.id, telegram_user_id=_OWNER)
    assert reply.text.splitlines()[-4:] == [
        "🧾 Первоначальный штраф: 100 ₾", "💰 К оплате: 300 ₾", "⚠️ Срок оплаты истёк. Сумма штрафа увеличилась.",
        refreshed,
    ]
    assert ui.gc.calls == ["GE1"]

    ui.control.pause()
    ui.control.resume(client_excluded=0, operator_excluded=0, at=datetime(2026, 11, 1))
    channel = _OperatorChannel()
    operator = _operator(ui, channel)
    await ui.delivery.run_once()
    await operator.run_once()
    assert ui.amounts.count_events() == 0 and ui.sender.sent == [] and channel.texts == []


async def test_later_increase_after_an_immediate_refinement_reaches_the_client_and_the_operator(ui):
    today = _today_tbilisi()
    task, subscription = _dated_car(ui, _CAR, [("GE1", 50)], last_date=today - timedelta(days=31))
    await ui.check(task)
    _link_client(ui)
    ui.control.pause()
    ui.control.resume(client_excluded=0, operator_excluded=0, at=datetime(2026, 11, 1))
    channel = _OperatorChannel()
    operator = _operator(ui, channel)

    ui.gc.amounts["GE1"] = 150.0
    _ui_at(ui, today - timedelta(days=10), 16, 0)  # между окнами, после прохода
    ui.amounts.start_run(today - timedelta(days=10), at=ui.clock_now)
    ui.amounts.finish_run(today - timedelta(days=10), status="completed", stop_reason=None, at=ui.clock_now)
    assert await ui.service.run_immediate_once() == 1
    await ui.delivery.run_once()
    await operator.run_once()
    assert ui.sender.sent == [] and channel.texts == []  # первое значение — молча

    ui.gc.amounts["GE1"] = 300.0
    _ui_at(ui, today, 13, 5)  # окно периода 2: обычная проверка увеличения
    await ui.service.run_auto_once()
    checks = ui.amounts.checks_for_receipt(_CAR, "GE1")
    assert [(c.trigger, c.period_index) for c in checks] == [(TRIGGER_OVERDUE_INITIAL, None), (TRIGGER_AUTO, 2)]
    await ui.delivery.run_once()
    await operator.run_once()
    assert [chat_id for chat_id, _, _ in ui.sender.sent] == [_OWNER]
    assert len(channel.texts) == 1
    assert "💰 Было к оплате: 150 ₾" in channel.texts[0] and "💰 Стало к оплате: 300 ₾" in channel.texts[0]


# ---- Настройки ----


def test_settings_defaults_and_switches(tmp_path, monkeypatch):
    from test_settings_payable_amount import _load  # noqa: E402

    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    default = _load(tmp_path / "a", monkeypatch, {})
    assert default.payable_amount_immediate_enabled is True
    assert default.payable_amount_all_monitored_cars_enabled is True
    assert default.payable_amount_max_stale_refresh_per_day == 5
    custom = _load(tmp_path / "b", monkeypatch, {
        "payable_amount_immediate_enabled": False, "payable_amount_all_monitored_cars_enabled": False,
        "payable_amount_max_stale_refresh_per_day": 0,
    })
    assert custom.payable_amount_immediate_enabled is False
    assert custom.payable_amount_all_monitored_cars_enabled is False
    assert custom.payable_amount_max_stale_refresh_per_day == 0


def test_all_monitored_mark_is_set_once(fx):
    assert fx.amounts.all_monitored_since() is None
    fx.at(_DAY, 9, 0)
    _immediate(fx)
    first = fx.amounts.all_monitored_since()
    assert first == _tbilisi(_DAY, 9, 0).astimezone(timezone.utc).replace(tzinfo=None)
    fx.at(_DAY + timedelta(days=3))
    fx.run()
    assert fx.amounts.all_monitored_since() == first
