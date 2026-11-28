"""
Ответ GİB только с "data" — ошибка разбора, а не "долга нет" или "долг 0 ₺".

Раньше parser.py отдавал "no_debt" для пустого/null "data" без известного
текста (ложное "оплачено" после долга) и "has_debt" без записей для
непустого "data" (ложное "3000 -> 0 ₺"). Ни один сохранённый реальный
ответ через эту ветку не проходил. Теперь — "unexpected": проверка GİB =
ERROR, сохранённая сумма не меняется, уведомлений и повторов нет. Значения
синтетические, реальная сеть не используется.
"""

import logging
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402

from reader.turkey_bot.gib.parser import parse_submit_response  # noqa: E402
from reader.turkey_bot.gib.provider import GibProvider  # noqa: E402
from reader.turkey_bot.gib.session import GibSession  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import (  # noqa: E402
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.unified.models import ProviderStatus  # noqa: E402
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402
from tests.test_turkey_client_linking import _CLIENT, _MANAGER, _PLATE, _T0, _Fixture  # noqa: E402
from tests.test_turkey_gib_borclar_guard import (  # noqa: E402
    _CAPTCHA_TEXT,
    _NO_DEBT_TEXT,
    _OWNER_CHAT,
    _OWNER_ID,
    _fine,
    _full_result,
    _GibOnlyCheck,
    _Notifier,
    _response,
)

_NO_DEBT_MESSAGE = {"type": "ERROR", "text": _NO_DEBT_TEXT}

_DATA_ONLY = [
    {"data": None},
    {"data": None, "messages": None},
    {"data": None, "messages": []},
    {"data": []},
    {"data": {}},
    {"data": ""},
    {"data": [{"KK_BORC": "3000.00"}]},
    {"data": {"count": 1}},
    {"data": 0},
    {"data": 3000},
    {"data": True},
    {"data": "3000.00"},
    {"messages": [{"type": "INFO", "text": "ok"}], "data": []},
    {"messages": [{"type": "SUCCESS", "text": "ok"}], "data": None},
]
_DATA_ONLY_IDS = [
    "null", "null_messages_null", "null_messages_empty", "empty_list", "empty_obj", "empty_str", "list", "obj",
    "zero", "number", "bool", "str", "info_message", "success_message",
]


# ---- Парсер ----

@pytest.mark.parametrize("payload", _DATA_ONLY, ids=_DATA_ONLY_IDS)
def test_data_without_the_known_no_debt_text_is_unexpected(payload):
    outcome = parse_submit_response(payload)
    assert outcome.kind == "unexpected" and outcome.fines == ()


@pytest.mark.parametrize("payload", [
    {"messages": [_NO_DEBT_MESSAGE], "data": None},
    {"messages": [_NO_DEBT_MESSAGE]},
    {"messages": [_NO_DEBT_MESSAGE], "data": []},
    {"messages": [_NO_DEBT_MESSAGE], "data": {}},
], ids=["data_null", "data_absent", "data_empty_list", "data_empty_obj"])
def test_known_no_debt_text_with_null_absent_or_empty_data_is_still_no_debt(payload):
    assert parse_submit_response(payload).kind == "no_debt"


@pytest.mark.parametrize("data", [[{"KK_BORC": "3000.00"}], {"count": 1}, 0, 3000, True, "", "x"],
                         ids=["list", "obj", "zero", "number", "bool", "empty_str", "str"])
def test_known_no_debt_text_next_to_unexpected_data_is_unexpected_not_paid(data):
    assert parse_submit_response({"messages": [_NO_DEBT_MESSAGE], "data": data}).kind == "unexpected"


@pytest.mark.parametrize("payload, kind", [
    ({"messages": [{"type": "ERROR", "text": _CAPTCHA_TEXT}], "data": None}, "rejected"),
    ({"messages": [{"type": "ERROR", "text": _CAPTCHA_TEXT}]}, "rejected"),
    (_response([]), "no_debt"),
    (_response([_fine("3000.00")]), "has_debt"),
], ids=["captcha_data_null", "captcha_no_data", "borclar_empty", "borclar_debt"])
def test_other_known_formats_are_unchanged(payload, kind):
    assert parse_submit_response(payload).kind == kind


# ---- Безопасная диагностика PR #83 ----

@pytest.mark.parametrize("payload, expected", [
    ({"data": None}, "data=null"),
    ({"data": []}, "data=array:empty"),
    ({"data": [{"KK_BORC": "3000.00", "KK_PLAKA": "ZZ9999TST"}]}, "data=array"),
    ({"data": {"count": 1}}, "data=object"),
    ({"data": 3000}, "data=scalar"),
])
async def test_provider_logs_only_the_data_shape(caplog, payload, expected):
    caplog.set_level(logging.INFO)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    outcome = await GibProvider(GibSession(client)).submit(plate="ZZ9999TST", image_id="cid-1", captcha_code="abcde")

    assert outcome.kind == "unexpected" and len(requests) == 1
    [line] = [r.getMessage() for r in caplog.records if r.name == "reader.turkey_bot.gib.diagnostics"]
    assert f"codes=- {expected} text=-" in line
    for leaked in ("ZZ9999TST", "3000", "count"):
        assert leaked not in line


# ---- Мониторинг: долг 3000 ₺, затем ответ только с "data" ----

@pytest.fixture
def monitoring(tmp_path):
    db = tmp_path / "users.db"
    runs = TurkeyCheckRunRepository(db)
    subscriptions = TurkeyMonitoringSubscriptionRepository(db)
    yield runs, subscriptions
    runs.close()
    subscriptions.close()


@pytest.mark.parametrize("broken", [
    {"data": None}, {"data": []}, {"data": {}}, {"data": [{"KK_BORC": "3000.00"}]}, {"data": {"count": 1}},
    {"messages": [{"type": "INFO", "text": "ok"}], "data": []},
    {"messages": [_NO_DEBT_MESSAGE], "data": [{"KK_BORC": "3000.00"}]},
], ids=["null", "empty_list", "empty_obj", "list", "obj", "info_message", "no_debt_text_with_list"])
async def test_debt_3000_then_data_only_response_keeps_3000_and_sends_nothing(monitoring, broken):
    runs, subscriptions = monitoring
    check = _GibOnlyCheck(_response([_fine("3000.00")]), broken)
    notifier = _Notifier()
    service = TurkeyMonitoringService(check, runs, subscriptions, notifier)
    subscription = subscriptions.enable(telegram_user_id=_OWNER_ID, telegram_chat_id=_OWNER_CHAT, plate=_PLATE)

    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")
    assert len(notifier.sent) == 1 and "Новая задолженность" in notifier.sent[0][1]
    notifier.sent.clear()

    result = await service.check_now_and_notify_if_changed(subscription, initiator="21:00")

    gib = result.provider_result("gib")
    assert gib.status == ProviderStatus.ERROR and gib.error_type == "unexpected"
    assert notifier.sent == []
    assert check.submits == 2  # одна отправка на проверку, без повторов
    assert not service.has_due_retries(_T0 + timedelta(days=365))
    last_attempt, last_success = runs.get_latest_provider_results_for_plate(_PLATE, "gib")
    baseline = runs.get_last_successful_provider_result_for_subscriber(_PLATE, "gib", telegram_user_id=_OWNER_ID)
    assert last_attempt.result.status == ProviderStatus.ERROR
    assert last_success.result.total_amount == Decimal("3000.00")
    assert baseline.status == ProviderStatus.HAS_DEBT and baseline.total_amount == Decimal("3000.00")


async def test_real_payment_after_a_data_only_response_is_still_notified(monitoring):
    runs, subscriptions = monitoring
    check = _GibOnlyCheck(
        _response([_fine("3000.00")]),
        {"data": None},
        {"messages": [_NO_DEBT_MESSAGE], "data": None},
    )
    notifier = _Notifier()
    service = TurkeyMonitoringService(check, runs, subscriptions, notifier)
    subscription = subscriptions.enable(telegram_user_id=_OWNER_ID, telegram_chat_id=_OWNER_CHAT, plate=_PLATE)

    sent_after_each_check = []
    for _ in range(3):
        await service.check_now_and_notify_if_changed(subscription, initiator="21:00")
        sent_after_each_check.append(len(notifier.sent))

    # Ответ только с "data" ничего не отправляет; погашение приходит от
    # реального ответа "долг не найден".
    assert sent_after_each_check == [1, 1, 2]
    texts = [text for _, text in notifier.sent]
    assert "Новая задолженность" in texts[0]
    assert "Задолженность погашена" in texts[1] and "Было: 3 000 ₺" in texts[1]


# ---- Привязанный клиент ----

@pytest.fixture
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _due_again(fx):
    subscription = fx.subscriptions.get(telegram_user_id=_MANAGER, plate=_PLATE)
    fx.subscriptions.mark_checked(subscription.id, checked_at=_T0, next_check_at=_T0)


@pytest.mark.parametrize("broken", [{"data": None}, {"data": []}, {"data": {"count": 1}}],
                         ids=["null", "empty_list", "obj"])
async def test_linked_client_gets_nothing_from_a_data_only_response_and_the_real_payment_later(fx, broken):
    car, _ = await fx.manager_car()
    fx.runs.save(_full_result(_response([_fine("3000.00")]), _T0 - timedelta(hours=12)),
                 telegram_user_id=_MANAGER, telegram_chat_id=_MANAGER, initiator="monitoring_21:00")
    await fx.link_client(car)
    fx.notifier.sent.clear()

    fx.check.results.append(_full_result(broken, _T0 + timedelta(hours=1)))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert fx.check.results == []  # проверка действительно прошла
    last_attempt, last_success = fx.runs.get_latest_provider_results_for_plate(_PLATE, "gib")
    assert last_attempt.result.status == ProviderStatus.ERROR
    assert last_success.result.total_amount == Decimal("3000.00")
    assert fx.notifier.sent == []

    _due_again(fx)
    fx.check.results.append(_full_result({"messages": [_NO_DEBT_MESSAGE], "data": None}, _T0 + timedelta(days=1)))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert sorted(chat for chat, _ in fx.notifier.sent) == [_CLIENT, _MANAGER]
    for _, text in fx.notifier.sent:
        assert "Задолженность погашена" in text and "Было: 3 000 ₺" in text


# ---- Тестовый клон использует тот же парсер ----

def test_test_clone_uses_the_shared_parser_and_models():
    import reader.turkey_bot.gib.fine_parser as shared_fine_parser
    import reader.turkey_bot.gib.models as shared_models
    import reader.turkey_bot.gib.parser as shared_parser
    import reader.turkey_bot_test.gib.fine_parser as clone_fine_parser
    import reader.turkey_bot_test.gib.models as clone_models
    import reader.turkey_bot_test.gib.parser as clone_parser
    import reader.turkey_bot_test.gib.provider as clone_provider

    assert clone_parser.parse_submit_response is shared_parser.parse_submit_response
    assert clone_provider.parse_submit_response is shared_parser.parse_submit_response
    assert clone_fine_parser.parse_fine_records is shared_fine_parser.parse_fine_records
    assert clone_models.GibSubmitOutcome is shared_models.GibSubmitOutcome
    assert clone_models.GibFineRecord is shared_models.GibFineRecord
    assert clone_parser.parse_submit_response({"data": None}).kind == "unexpected"


# ---- Review: "BORCLAR" рядом с "data" и текст "долг не найден" среди других сообщений ----

@pytest.mark.parametrize("payload", [
    {"BORCLAR": [], "messages": None, "data": [{"KK_BORC": "3000.00"}]},
    {"BORCLAR": [], "messages": None, "data": {"count": 1}},
    {"BORCLAR": [], "messages": None, "data": 3000},
    {"BORCLAR": [_fine("3000.00")], "messages": None, "data": [{"KK_BORC": "500.00"}]},
], ids=["empty_borclar_list_data", "empty_borclar_obj_data", "empty_borclar_scalar_data", "debt_with_list_data"])
def test_borclar_next_to_unexpected_data_is_unexpected(payload):
    assert parse_submit_response(payload).kind == "unexpected"


@pytest.mark.parametrize("payload, kind", [
    ({"BORCLAR": [], "messages": None, "data": None}, "no_debt"),
    ({"BORCLAR": [], "messages": None, "data": []}, "no_debt"),
    ({"BORCLAR": [_fine("3000.00")], "messages": None, "data": None}, "has_debt"),
], ids=["empty_borclar_data_null", "empty_borclar_data_empty", "debt_data_null"])
def test_borclar_next_to_null_or_empty_data_is_unchanged(payload, kind):
    assert parse_submit_response(payload).kind == kind


_OTHER_ERROR = {"type": "ERROR", "text": "Sistem hatası oluştu."}
_CAPTCHA_MESSAGE = {"type": "ERROR", "text": _CAPTCHA_TEXT}


@pytest.mark.parametrize("messages", [
    [_NO_DEBT_MESSAGE, _OTHER_ERROR],
    [_OTHER_ERROR, _NO_DEBT_MESSAGE],
    [_NO_DEBT_MESSAGE, _CAPTCHA_MESSAGE],
    [_NO_DEBT_MESSAGE, _NO_DEBT_MESSAGE],
    [{"type": "INFO", "text": _NO_DEBT_TEXT}],
    [{"type": "WARNING", "text": _NO_DEBT_TEXT}],
    [_NO_DEBT_MESSAGE, {"type": "INFO", "text": "ok"}],
], ids=["with_other_error", "after_other_error", "with_captcha_text", "twice", "info_type", "warning_type",
        "with_info"])
def test_no_debt_text_that_is_not_the_sole_error_message_is_unexpected(messages):
    assert parse_submit_response({"messages": messages, "data": None}).kind == "unexpected"


@pytest.mark.parametrize("broken", [
    {"BORCLAR": [], "messages": None, "pageDetail": None, "data": [{"KK_BORC": "3000.00"}]},
    {"messages": [_NO_DEBT_MESSAGE, _OTHER_ERROR], "data": None},
    {"messages": [{"type": "INFO", "text": _NO_DEBT_TEXT}], "data": None},
], ids=["empty_borclar_with_data", "no_debt_with_other_error", "no_debt_info_type"])
async def test_debt_3000_then_contradictory_response_sends_no_false_payment(monitoring, broken):
    runs, subscriptions = monitoring
    check = _GibOnlyCheck(_response([_fine("3000.00")]), broken)
    notifier = _Notifier()
    service = TurkeyMonitoringService(check, runs, subscriptions, notifier)
    subscription = subscriptions.enable(telegram_user_id=_OWNER_ID, telegram_chat_id=_OWNER_CHAT, plate=_PLATE)

    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")
    notifier.sent.clear()
    result = await service.check_now_and_notify_if_changed(subscription, initiator="21:00")

    assert result.provider_result("gib").error_type == "unexpected"
    assert notifier.sent == []
    _, last_success = runs.get_latest_provider_results_for_plate(_PLATE, "gib")
    assert last_success.result.total_amount == Decimal("3000.00")
