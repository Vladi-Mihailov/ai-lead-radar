"""
Повреждённый "BORCLAR" в ответе GİB — ошибка разбора, а не нулевой долг.

Раньше parser.py по "BORCLAR" не того типа (null, число, строка, объект)
или со списком некорректных элементов отдавал "no_debt" либо "has_debt" с
суммой 0 — ложное "оплачено"/"сумма изменилась" менеджеру и клиенту.
Теперь такой ответ — "unexpected": проверка GİB = ERROR, сохранённая сумма
не меняется, уведомлений и повторов нет. Значения синтетические, реальная
сеть не используется.
"""

import base64
import logging
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402

from reader.turkey_bot.gib.parser import borclar_problem, parse_submit_response  # noqa: E402
from reader.turkey_bot.gib.provider import GibProvider  # noqa: E402
from reader.turkey_bot.gib.session import GibSession  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import (  # noqa: E402
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.unified.check_service import (  # noqa: E402
    UnifiedTurkeyCheckService,
    _gib_outcome_to_result,
)
from reader.turkey_bot.unified.models import (  # noqa: E402
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402
from tests.test_turkey_client_linking import _CLIENT, _MANAGER, _PLATE, _T0, _Fixture  # noqa: E402

_NO_DEBT_TEXT = "Girdiğiniz plakaya ait borç bulunamadı."
_CAPTCHA_TEXT = "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."
_OWNER_ID = 111
_OWNER_CHAT = 1110


def _fine(borc="3000.00", *, protocol="XX00000001", late="0.00", discount="0.00", **overrides) -> dict:
    """Синтетическая запись с реальными именами полей (20 ключей, как во
    всех сохранённых ответах), значения выдуманы."""
    record = {
        "KK_ACIKLAMA": "Example location HarfSeriNo:XX00000001 Ceza Tarihi:2026-11-01 "
                       "Ceza Maddesi:51/2-B-2 Madde Açıklaması:Example violation",
        "KK_AD": "", "KK_BORC": borc, "KK_GECIKMEZAMMI": late, "KK_HASH": "SANITIZED-HASH",
        "KK_INDIRIM_MIKTARI": discount, "KK_KIMLIK": "SANITIZED-KIMLIK", "KK_KONTROL": "1",
        "KK_MIKTARODENEN": borc, "KK_MYS_ETTN": "00000000-0000-0000-0000-000000000000",
        "KK_MYS_KURUM_ADI": "EXAMPLE AUTHORITY", "KK_MYS_TAHSILAT_TURU": "Example collection type",
        "KK_ODEMETARIHI": "20261101", "KK_ODEMETURLERI": "111", "KK_ORGOID": "00000000000000",
        "KK_OZEL_PLAKA_KODU": "ZZ9999TST", "KK_PLAKA": "ZZ9999TST", "KK_SOYAD": "",
        "KK_TUTANAKNO": protocol, "KK_VDKODU": "000000",
    }
    record.update(overrides)
    return record


def _response(borclar) -> dict:
    """Реальная плоская форма ответа с "BORCLAR" ("messages": null)."""
    return {
        "BORCLAR": borclar, "BORC_SORGU_TARIHI": "20261101", "SPOS_ISLEM_TIPI": "7",
        "messages": None, "pageDetail": None,
    }


# ---- Парсер: допустимые формы ----

def test_empty_borclar_list_is_no_debt():
    outcome = parse_submit_response(_response([]))
    assert outcome.kind == "no_debt" and outcome.fines == ()


def test_valid_borclar_is_has_debt_with_the_full_amount():
    outcome = parse_submit_response(_response([
        _fine("3000.00"), _fine("1250.50", protocol="XX00000002", late="25.00", discount="5.50"),
    ]))
    assert outcome.kind == "has_debt" and len(outcome.fines) == 2
    gib = _gib_outcome_to_result(outcome, checked_at=_T0)
    assert gib.status == ProviderStatus.HAS_DEBT
    assert gib.total_amount == Decimal("4270.00") and gib.debt_count == 2


@pytest.mark.parametrize("value", ["3000.00", "0.01", "3000", "3000.5", "12345.67", " 3000.00 "])
def test_plain_decimal_amount_strings_are_accepted(value):
    assert borclar_problem([_fine(value)]) is None
    assert parse_submit_response(_response([_fine(value)])).kind == "has_debt"


def test_late_fee_only_record_and_a_zero_record_next_to_a_real_debt_are_accepted():
    late_fee_only = _response([_fine("0.00", late="50.00")])
    assert parse_submit_response(late_fee_only).kind == "has_debt"
    assert _gib_outcome_to_result(parse_submit_response(late_fee_only), checked_at=_T0).total_amount == 50
    with_zero = _response([_fine("3000.00"), _fine("0.00", protocol="XX00000002")])
    assert _gib_outcome_to_result(parse_submit_response(with_zero), checked_at=_T0).total_amount == 3000


# ---- Парсер: список долгов с итогом 0 или меньше — противоречие ----

@pytest.mark.parametrize("items, reason", [
    ([_fine("0.00")], "zero_total"),
    ([_fine("0.00"), _fine("0.00", protocol="XX00000002")], "zero_total"),
    ([_fine("100.00", discount="100.00")], "zero_total"),
    ([_fine("100.00", discount="500.00")], "negative_item_total"),
    ([_fine("3000.00"), _fine("100.00", protocol="XX00000002", discount="500.00")], "negative_item_total"),
], ids=["zero", "two_zeros", "fully_discounted", "discount_over_debt", "negative_item_next_to_debt"])
def test_debt_list_with_zero_or_negative_total_is_unexpected(items, reason):
    outcome = parse_submit_response(_response(items))
    assert outcome.kind == "unexpected" and outcome.fines == ()
    assert borclar_problem(items) == reason


def test_known_no_debt_text_still_wins_with_null_or_absent_borclar():
    message = {"type": "ERROR", "text": _NO_DEBT_TEXT}
    assert parse_submit_response({"messages": [message], "data": None}).kind == "no_debt"
    assert parse_submit_response({"messages": [message], "BORCLAR": None}).kind == "no_debt"
    assert parse_submit_response({"messages": [message], "BORCLAR": []}).kind == "no_debt"


# ---- Парсер: повреждённый "BORCLAR" — ошибка разбора ----

@pytest.mark.parametrize("borclar, reason", [
    (None, "not_list:null"), (0, "not_list:number"), (3000, "not_list:number"), (3000.0, "not_list:number"),
    (True, "not_list:bool"), ("", "not_list:string"), ("3000.00", "not_list:string"),
    ({}, "not_list:object"), ({"KK_BORC": "3000.00"}, "not_list:object"),
], ids=["null", "zero", "int", "float", "bool", "empty_str", "str", "empty_obj", "obj"])
def test_borclar_of_the_wrong_type_is_unexpected(borclar, reason):
    outcome = parse_submit_response(_response(borclar))
    assert outcome.kind == "unexpected" and outcome.fines == ()
    assert borclar_problem(borclar) == reason


@pytest.mark.parametrize("items, reason", [
    (["x"], "item_not_object:string"),
    ([1], "item_not_object:number"),
    ([None], "item_not_object:null"),
    ([["KK_BORC", "3000.00"]], "item_not_object:array"),
    ([_fine(), "x"], "item_not_object:string"),
    ([_fine(), None], "item_not_object:null"),
], ids=["str", "int", "null", "array", "valid_then_str", "valid_then_null"])
def test_borclar_with_non_object_items_is_unexpected(items, reason):
    assert parse_submit_response(_response(items)).kind == "unexpected"
    assert borclar_problem(items) == reason


_BAD_AMOUNTS = [
    (None, "null"), (3000, "number"), (3000.0, "number"), (True, "bool"), (["3000.00"], "array"),
    ({"v": "3000.00"}, "object"), ("", "string"), ("   ", "string"), ("abc", "string"),
    ("NaN", "string"), ("Infinity", "string"), ("-5.00", "string"), ("1,234.56", "string"),
    ("1.234", "string"), ("3000,00", "string"), ("1e3", "string"), ("3000.000", "string"),
    ("３０００.00", "string"), ("3 000.00", "string"),
]
_BAD_AMOUNT_IDS = [
    "null", "int", "float", "bool", "array", "object", "empty", "spaces", "text", "nan", "inf", "negative",
    "thousands_comma", "thousands_dot", "decimal_comma", "exponent", "three_decimals", "fullwidth", "inner_space",
]


@pytest.mark.parametrize("key", ["KK_BORC", "KK_GECIKMEZAMMI", "KK_INDIRIM_MIKTARI"])
@pytest.mark.parametrize("value, json_type", _BAD_AMOUNTS, ids=_BAD_AMOUNT_IDS)
def test_wrong_amount_field_is_unexpected(key, value, json_type):
    items = [_fine(), _fine(protocol="XX00000002", **{key: value})]
    outcome = parse_submit_response(_response(items))
    assert outcome.kind == "unexpected" and outcome.fines == ()
    assert borclar_problem(items) == f"bad_amount:{key}:{json_type}"


@pytest.mark.parametrize("key", ["KK_BORC", "KK_GECIKMEZAMMI", "KK_INDIRIM_MIKTARI"])
def test_missing_amount_field_is_unexpected(key):
    item = _fine()
    del item[key]
    assert parse_submit_response(_response([item])).kind == "unexpected"
    assert borclar_problem([item]) == f"bad_amount:{key}:missing"


def test_broken_borclar_wins_over_any_message():
    for message in ({"type": "ERROR", "text": _NO_DEBT_TEXT}, {"type": "ERROR", "text": _CAPTCHA_TEXT},
                    {"type": "INFO", "text": "ok"}):
        payload = {"messages": [message], "BORCLAR": {"KK_BORC": "3000.00"}}
        assert parse_submit_response(payload).kind == "unexpected"


def test_no_debt_text_next_to_a_debt_list_is_unexpected_not_paid():
    payload = {"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}], "BORCLAR": [_fine()]}
    assert parse_submit_response(payload).kind == "unexpected"


# ---- Безопасная диагностика PR #83 ----

@pytest.mark.parametrize("borclar, expected", [
    ({"KK_BORC": "3000.00"}, "borclar=not_list:object"),
    (None, "borclar=not_list:null"),
    ([_fine(), "x"], "borclar=item_not_object:string"),
    ([_fine(borc=None)], "borclar=bad_amount:KK_BORC:null"),
])
async def test_provider_logs_the_borclar_reason_without_values(caplog, borclar, expected):
    caplog.set_level(logging.INFO)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=_response(borclar))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    outcome = await GibProvider(GibSession(client)).submit(plate="ZZ9999TST", image_id="cid-1", captcha_code="abcde")

    assert outcome.kind == "unexpected" and len(requests) == 1
    [line] = [r.getMessage() for r in caplog.records if r.name == "reader.turkey_bot.gib.diagnostics"]
    assert "category=unknown_format signal=shape" in line
    assert f"messages=null types=- codes=- {expected} text=-" in line
    for leaked in ("ZZ9999TST", "3000", "XX00000001", "SANITIZED", "Example"):
        assert leaked not in line


# ---- Полная проверка GİB и мониторинг (настоящие репозитории SQLite) ----

class _FixedCaptcha:
    async def resolve(self, *, provider, image_png):
        return "ABCDE"


class _NeverCalled:
    def __call__(self):
        raise AssertionError("only GİB is checked in this test")


class _GibOnlyCheck:
    """Настоящий UnifiedTurkeyCheckService: GİB через MockTransport (CAPTCHA,
    submit, parser.py, _gib_outcome_to_result), Avrasya и KGM не вызываются."""

    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.submits = 0

    async def check(self, plate, **kwargs):
        payload = self.payloads.pop(0)

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/captcha/getnewcaptcha"):
                return httpx.Response(200, json={
                    "captchaImgBase64": base64.b64encode(b"PNG-BYTES").decode(), "cid": "cid-1", "messages": None,
                })
            if request.method == "POST":
                self.submits += 1
                return httpx.Response(200, json=payload)
            return httpx.Response(200, text="<html></html>")

        def gib_factory():
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            return client, GibProvider(GibSession(client))

        service = UnifiedTurkeyCheckService(gib_factory, _NeverCalled(), _NeverCalled(), captcha_resolver=_FixedCaptcha())
        return await service.check(plate, max_attempts=kwargs["max_attempts"], mode=kwargs["mode"], providers=("gib",))


class _Notifier:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


@pytest.fixture
def monitoring(tmp_path):
    db = tmp_path / "users.db"
    runs = TurkeyCheckRunRepository(db)
    subscriptions = TurkeyMonitoringSubscriptionRepository(db)
    yield runs, subscriptions
    runs.close()
    subscriptions.close()


def _stored_gib(runs):
    last_attempt, last_success = runs.get_latest_provider_results_for_plate(_PLATE, "gib")
    baseline = runs.get_last_successful_provider_result_for_subscriber(_PLATE, "gib", telegram_user_id=_OWNER_ID)
    return last_attempt.result, last_success.result, baseline


@pytest.mark.parametrize("broken", [
    _response(None), _response(3000), _response("3000.00"), _response({"KK_BORC": "3000.00"}),
    _response([_fine(), "x"]), _response([_fine(borc=None)]), _response([_fine(borc=3000)]),
    _response([_fine(late="abc")]), _response([_fine("0.00")]), _response([_fine("100.00", discount="500.00")]),
], ids=["null", "number", "string", "object", "bad_item", "null_amount", "number_amount", "text_late_fee",
        "zero_total", "negative_total"])
async def test_debt_3000_then_broken_response_keeps_3000_and_sends_nothing(monitoring, broken):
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
    last_attempt, last_success, baseline = _stored_gib(runs)
    assert last_attempt.status == ProviderStatus.ERROR
    assert last_success.status == ProviderStatus.HAS_DEBT and last_success.total_amount == Decimal("3000.00")
    assert baseline.status == ProviderStatus.HAS_DEBT and baseline.total_amount == Decimal("3000.00")


async def test_real_changes_after_a_broken_response_are_still_notified(monitoring):
    runs, subscriptions = monitoring
    check = _GibOnlyCheck(
        _response([_fine("3000.00")]),
        _response({"KK_BORC": "3000.00"}),
        _response([_fine("3000.00"), _fine("1500.00", protocol="XX00000002")]),
        _response([]),
    )
    notifier = _Notifier()
    service = TurkeyMonitoringService(check, runs, subscriptions, notifier)
    subscription = subscriptions.enable(telegram_user_id=_OWNER_ID, telegram_chat_id=_OWNER_CHAT, plate=_PLATE)

    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")  # новый долг 3000
    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")  # повреждённый ответ
    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")  # 4500
    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")  # погашено

    texts = [text for chat, text in notifier.sent if chat == _OWNER_CHAT]
    assert len(texts) == 3 and len(notifier.sent) == 3
    assert "Новая задолженность" in texts[0] and "3 000 ₺" in texts[0]
    assert "Изменение задолженности" in texts[1]
    assert "Было: 3 000 ₺" in texts[1] and "Стало: 4 500 ₺" in texts[1]
    assert "Задолженность погашена" in texts[2] and "Было: 4 500 ₺" in texts[2]


# ---- Привязанный клиент получает то же, что и менеджер ----

@pytest.fixture
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _full_result(gib_payload, at) -> UnifiedCheckResult:
    """Полная проверка: GİB — из настоящего разбора ответа, Avrasya и KGM без долга."""
    gib = _gib_outcome_to_result(parse_submit_response(gib_payload), checked_at=at)
    providers = (gib, *(
        ProviderCheckResult(
            provider=name, status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=Decimal(0),
            penalty_amount=Decimal(0), total_amount=Decimal(0), items=(), error_type=None, checked_at=at,
        )
        for name in ("avrasya", "kgm")
    ))
    return UnifiedCheckResult(
        plate=_PLATE, started_at=at, finished_at=at, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers), providers=providers,
    )


def _due_again(fx):
    subscription = fx.subscriptions.get(telegram_user_id=_MANAGER, plate=_PLATE)
    fx.subscriptions.mark_checked(subscription.id, checked_at=_T0, next_check_at=_T0)


# Каждый из этих ответов старый парсер превращал в ложное изменение:
# null -> "оплачено", объект / нулевая запись -> "3000 -> 0".
@pytest.mark.parametrize("broken", [
    _response(None), _response({"KK_BORC": "3000.00"}), _response([_fine("0.00")]),
], ids=["null", "object", "zero_total"])
async def test_linked_client_gets_nothing_from_a_broken_response_and_the_real_change_later(fx, broken):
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
    fx.check.results.append(_full_result(_response([_fine("3800.00")]), _T0 + timedelta(days=1)))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert sorted(chat for chat, _ in fx.notifier.sent) == [_CLIENT, _MANAGER]
    for _, text in fx.notifier.sent:
        assert "Было: 3 000 ₺" in text and "Стало: 3 800 ₺" in text
