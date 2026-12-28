"""
Сохранённый результат GİB в «🔎 Проверить сейчас» и 📜 История: посторонний,
просто добавивший госномер, не видит чужих проверок; владелец видит свои,
привязанный клиент — проверки машины менеджера, менеджер — все. Виденный
сохранённый долг GİB входит в базу сравнения: после включения мониторинга
первая плановая проверка не присылает его как новый. Без сети.
"""

import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.turkey_bot.conversation import ConversationController  # noqa: E402
from reader.turkey_bot.gib.daily_queue import GibDailyBudget  # noqa: E402
from reader.turkey_bot.statistics_service import TurkeyStatisticsService  # noqa: E402
from reader.turkey_bot.unified.models import ProviderStatus  # noqa: E402
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository  # noqa: E402
from tests.test_turkey_client_linking import _CLIENT, _MANAGER  # noqa: E402
from tests.test_turkey_client_linking import _Fixture as _LinkFixture  # noqa: E402
from tests.test_turkey_client_linking import _PLATE as _LINK_PLATE  # noqa: E402
from tests.test_turkey_client_linking import _T0 as _LINK_T0  # noqa: E402
from tests.test_turkey_gib_daily_queue import (  # noqa: E402
    _DAY1,
    _NO_DEBT,
    _PLATE,
    _Clock,
    _Fixture,
    _Gib,
    _ProvidersAwareCheck,
    _Repos,
    _borclar,
    _seed_gib_run,
    _service,
)
from tests.test_turkey_gib_rate_limit import _linked_result  # noqa: E402

_OWNER = 101
_STRANGER = 202
_TRUSTED = 909

# Экран результата (задача 28.12.2026): штрафы — категория «👮 Штрафы ГИБДД
# Турции»; сохранённый результат GİB — с моментом той проверки («· данные на
# …», дата — если не сегодня), без сохранённых данных — «нет данных».
_FINES = "👮 Штрафы ГИБДД Турции"
_SAVED_3000 = f"{_FINES} — 3 000 ₺ · данные на"
# Своих данных нет, своего мониторинга нет (не 0 ₺ и не чужие данные).
_NO_SAVED_LINE = f"{_FINES} — нет данных · нужен мониторинг"


def _fines_line(reply):
    [line] = [line for line in reply.text.split("\n") if line.startswith(_FINES)]
    return line


def _controller(repos, service, *, trusted=frozenset()):
    return ConversationController(
        repos.states, repos.garage, repos.runs, repos.subscriptions, repos.statistics, service,
        gib_scheduled_only=True, trusted_operator_user_ids=frozenset(trusted),
    )


def _seen_ids(runs, user_id, plate):
    return runs._conn.execute(
        "SELECT provider_result_id FROM turkey_seen_provider_results WHERE telegram_user_id = ? AND plate = ?",
        (user_id, plate),
    ).fetchall()


def _owner_with_saved_debt(tmp_path):
    repos = _Repos(tmp_path)
    service, _, _ = _service(_Gib({_PLATE: [_NO_DEBT]}), budget=GibDailyBudget(repos.db, clock=_Clock()))
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_DAY1 - timedelta(days=1))
    return repos, service


# ---- Доступ к сохранённым результатам ----

async def test_a_stranger_who_adds_the_plate_sees_no_foreign_saved_gib_and_no_foreign_history(tmp_path):
    repos, service = _owner_with_saved_debt(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_STRANGER, car_number=_PLATE)
    controller = _controller(repos, service)

    reply = await controller.handle_car_action("check", car.id, chat_id=_STRANGER, telegram_user_id=_STRANGER)
    assert _fines_line(reply) == _NO_SAVED_LINE
    assert "3 000" not in reply.text and "28.11" not in reply.text
    # И в «📋 Подробнее» той же проверки — ни чужой суммы, ни даты.
    details = await controller.handle_result_action(
        "details", car.id, reply.result_screen.run_id, chat_id=_STRANGER, telegram_user_id=_STRANGER,
    )
    assert "данных о штрафах нет" in details.text
    assert "3 000" not in details.text and "28.11" not in details.text
    assert _seen_ids(repos.runs, _STRANGER, _PLATE) == []

    history = await controller.handle_car_action("history", car.id, chat_id=_STRANGER, telegram_user_id=_STRANGER)
    text = "\n".join((history.text, *history.extra_texts))
    assert "3 000" not in text and "28.11" not in text  # чужой проверки владельца в истории нет
    [own] = text.split("\n")[2:]  # только своя ручная проверка
    assert own.endswith(" — ✅ задолженностей нет · штрафы не проверялись")


async def test_the_owner_sees_the_own_saved_gib_and_it_counts_as_seen(tmp_path):
    repos, service = _owner_with_saved_debt(tmp_path)
    car = repos.garage.get_owned_car_by_number(_OWNER, _PLATE)
    controller = _controller(repos, service)

    reply = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    assert _fines_line(reply) == f"{_SAVED_3000} 28.11 21:00"
    assert len(_seen_ids(repos.runs, _OWNER, _PLATE)) == 1
    details = await controller.handle_result_action(
        "details", car.id, reply.result_screen.run_id, chat_id=_OWNER, telegram_user_id=_OWNER,
    )
    assert (
        "ℹ️ В этой проверке штрафы не запрашивались: показан результат последней проверки штрафов — "
        "28.11.2026 21:00. Мониторинг выключен — штрафы больше не обновляются. Включите мониторинг автомобиля."
    ) in details.text.split("\n")
    assert len(_seen_ids(repos.runs, _OWNER, _PLATE)) == 1  # «Подробнее» ничего не отмечает повторно

    history = await controller.handle_car_action("history", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    assert "28.11 21:00 — 🔴 3 000 ₺ · проверялись только штрафы" in history.text.split("\n")


async def test_a_manager_sees_saved_gib_of_any_owner(tmp_path):
    repos, service = _owner_with_saved_debt(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_TRUSTED, car_number=_PLATE)
    controller = _controller(repos, service, trusted={_TRUSTED})

    reply = await controller.handle_car_action("check", car.id, chat_id=_TRUSTED, telegram_user_id=_TRUSTED)
    assert _fines_line(reply) == f"{_SAVED_3000} 28.11 21:00"


async def test_a_linked_client_sees_the_saved_gib_of_the_manager_car(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()
        fx.runs.save(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3000.00"), _LINK_T0 - timedelta(hours=12)),
                     telegram_user_id=_MANAGER, telegram_chat_id=_MANAGER, initiator="monitoring_21:00")
        await fx.link_client(car)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        controller = ConversationController(
            fx.states, fx.garage, fx.runs, fx.subscriptions,
            TurkeyStatisticsService(fx.known, fx.runs, fx.subscriptions), _ProvidersAwareCheck(fx.check),
            trusted_operator_user_ids=frozenset({_MANAGER}), client_link_service=fx.service, gib_scheduled_only=True,
        )
        fx.check.results.append(_linked_result(ProviderStatus.NO_DEBT, Decimal(0), _LINK_T0))

        reply = await controller.handle_car_action("check", client_car.id, chat_id=_CLIENT, telegram_user_id=_CLIENT)
        # Проверка менеджера — 20.11 09:00 по Стамбулу, ручная — в тот же день.
        assert _fines_line(reply) == f"{_SAVED_3000} 09:00"
    finally:
        fx.close()


# ---- Исходное состояние долга при включении мониторинга ----

async def _enable_after_manual_check(tmp_path, *, gib_answer, check_first):
    """Своя давняя плановая проверка — долг 2000 (база сравнения); затем
    менеджер обновил машину — 3000 (сама по себе не база: владелец её не
    видел); владелец видел сохранённые 3000 в ручной проверке (или нет) и
    включил мониторинг."""
    fx = _Fixture(tmp_path, {_PLATE: [gib_answer]})
    car = TurkeyUserCarsRepository(fx.db).add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    _seed_gib_run(fx.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("2000.00"),
                  at=_DAY1 - timedelta(days=5))
    _seed_gib_run(fx.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_DAY1 - timedelta(days=1), initiator="manager_refresh")
    if check_first:
        repos = _Repos(tmp_path)
        controller = _controller(repos, fx.service)
        reply = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
        assert _fines_line(reply).startswith(_SAVED_3000)
    fx.subscribe(_OWNER, _PLATE)
    await fx.run_day()
    return fx


async def test_a_seen_saved_debt_is_not_sent_as_new_by_the_first_scheduled_check(tmp_path):
    fx = await _enable_after_manual_check(tmp_path, gib_answer=_borclar("3000.00"), check_first=True)
    assert fx.gib.submits == [_PLATE]
    assert fx.notifier.sent == []


async def test_a_confirmed_change_after_enabling_is_still_notified(tmp_path):
    fx = await _enable_after_manual_check(tmp_path, gib_answer=_borclar("3800.00"), check_first=True)
    assert len(fx.notifier.sent) == 1
    assert "3 800" in fx.notifier.sent[0][1]


async def test_without_seeing_it_the_existing_rule_is_unchanged(tmp_path):
    """Изменение, которого пользователь не видел, — как и раньше приходит
    уведомлением (2000 → 3000)."""
    fx = await _enable_after_manual_check(tmp_path, gib_answer=_borclar("3000.00"), check_first=False)
    assert len(fx.notifier.sent) == 1
    assert "3 000" in fx.notifier.sent[0][1]


async def test_a_linked_client_who_saw_the_saved_debt_does_not_get_it_after_unmuting(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()  # долг GİB 500 до привязки
        await fx.link_client(car)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        fx.service.set_client_muted(telegram_user_id=_CLIENT, plate=_LINK_PLATE, muted=True)
        fx.notifier.sent.clear()

        # Пока клиент заглушён, мониторинг менеджера находит 3000.
        fx.check.results.append(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3000.00"), _LINK_T0 + timedelta(hours=1)))
        await fx.monitoring.run_scheduled_batch("21:00")
        assert _CLIENT not in [chat for chat, _ in fx.notifier.sent]

        controller = ConversationController(
            fx.states, fx.garage, fx.runs, fx.subscriptions,
            TurkeyStatisticsService(fx.known, fx.runs, fx.subscriptions), _ProvidersAwareCheck(fx.check),
            trusted_operator_user_ids=frozenset({_MANAGER}), client_link_service=fx.service, gib_scheduled_only=True,
        )
        fx.check.results.append(_linked_result(ProviderStatus.NO_DEBT, Decimal(0), _LINK_T0 + timedelta(hours=2)))
        reply = await controller.handle_car_action("check", client_car.id, chat_id=_CLIENT, telegram_user_id=_CLIENT)
        assert _fines_line(reply).startswith(_SAVED_3000)

        fx.service.set_client_muted(telegram_user_id=_CLIENT, plate=_LINK_PLATE, muted=False)
        subscription = fx.subscriptions.get(telegram_user_id=_MANAGER, plate=_LINK_PLATE)
        fx.subscriptions.mark_checked(subscription.id, checked_at=_LINK_T0, next_check_at=_LINK_T0)
        fx.notifier.sent.clear()
        fx.check.results.append(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3000.00"), _LINK_T0 + timedelta(days=1)))
        await fx.monitoring.run_scheduled_batch("21:00")
        assert _CLIENT not in [chat for chat, _ in fx.notifier.sent]  # виденный долг не пришёл как изменение
    finally:
        fx.close()


# ---- Отозванная и неподтверждённая привязка, порядок баз сравнения ----

def _gib_controller(fx):
    return ConversationController(
        fx.states, fx.garage, fx.runs, fx.subscriptions,
        TurkeyStatisticsService(fx.known, fx.runs, fx.subscriptions), _ProvidersAwareCheck(fx.check),
        trusted_operator_user_ids=frozenset({_MANAGER}), client_link_service=fx.service, gib_scheduled_only=True,
    )


async def test_after_unlinking_the_client_no_longer_sees_the_manager_checks(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()  # долг GİB 500 у машины менеджера
        await fx.controller.handle_text(_LINK_PLATE, chat_id=_CLIENT, telegram_user_id=_CLIENT)  # своя строка
        await fx.link_client(car)
        fx.action("unlink_yes", car)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        controller = _gib_controller(fx)
        fx.check.results.append(_linked_result(ProviderStatus.NO_DEBT, Decimal(0), _LINK_T0))

        reply = await controller.handle_car_action("check", client_car.id, chat_id=_CLIENT, telegram_user_id=_CLIENT)
        assert _fines_line(reply) == _NO_SAVED_LINE
        assert "500 ₺" not in reply.text  # долг GİB машины менеджера
        history = await controller.handle_car_action("history", client_car.id, chat_id=_CLIENT, telegram_user_id=_CLIENT)
        assert "500" not in "\n".join((history.text, *history.extra_texts))
    finally:
        fx.close()


async def test_an_opened_but_unconfirmed_invite_gives_no_access(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()
        await fx.controller.handle_text(_LINK_PLATE, chat_id=_CLIENT, telegram_user_id=_CLIENT)
        token, _ = await fx.invite_token(car)
        await fx.controller.handle_text(f"/start trlink_{token}", chat_id=_CLIENT, telegram_user_id=_CLIENT)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        fx.check.results.append(_linked_result(ProviderStatus.NO_DEBT, Decimal(0), _LINK_T0))

        reply = await _gib_controller(fx).handle_car_action(
            "check", client_car.id, chat_id=_CLIENT, telegram_user_id=_CLIENT,
        )
        assert _fines_line(reply) == _NO_SAVED_LINE
        assert "500 ₺" not in reply.text  # долг GİB машины менеджера
    finally:
        fx.close()


def _runs_with_two_gib_results(tmp_path):
    repos = _Repos(tmp_path)
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("2000.00"),
                  at=_DAY1 - timedelta(days=5), initiator="manager_refresh")
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_DAY1 - timedelta(days=1), initiator="manager_refresh")
    ids = [row[0] for row in repos.runs._conn.execute(
        "SELECT pr.id FROM turkey_provider_results pr ORDER BY pr.checked_at",
    )]
    return repos, ids


def test_the_seen_mark_never_moves_back_to_an_older_result(tmp_path):
    repos, (older, newer) = _runs_with_two_gib_results(tmp_path)
    repos.runs.mark_seen(telegram_user_id=_OWNER, plate=_PLATE, provider="gib", provider_result_id=newer)
    repos.runs.mark_seen(telegram_user_id=_OWNER, plate=_PLATE, provider="gib", provider_result_id=older)
    baseline = repos.runs.get_last_successful_provider_result_for_subscriber(_PLATE, "gib", telegram_user_id=_OWNER)
    assert baseline.total_amount == Decimal("3000.00")


def test_a_newer_own_check_beats_an_older_seen_result(tmp_path):
    repos, (older, _newer) = _runs_with_two_gib_results(tmp_path)
    repos.runs.mark_seen(telegram_user_id=_OWNER, plate=_PLATE, provider="gib", provider_result_id=older)
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3800.00"),
                  at=_DAY1, initiator="monitoring_21:00")
    baseline = repos.runs.get_last_successful_provider_result_for_subscriber(_PLATE, "gib", telegram_user_id=_OWNER)
    assert baseline.total_amount == Decimal("3800.00")


async def test_a_failed_seen_mark_still_answers_the_user(tmp_path):
    repos, service = _owner_with_saved_debt(tmp_path)
    car = repos.garage.get_owned_car_by_number(_OWNER, _PLATE)

    def broken(**_kwargs):
        raise RuntimeError("database is locked")

    repos.runs.mark_seen = broken
    reply = await _controller(repos, service).handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    assert _fines_line(reply).startswith(_SAVED_3000)
