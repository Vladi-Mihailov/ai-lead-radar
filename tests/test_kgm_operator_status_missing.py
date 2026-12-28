"""
KGM: label оператора без статуса — только его название, без "N kayıt" и
без "Kayıt yok." (см. reader/turkey_bot/kgm/parser.py::_OPERATOR_LABEL_NAMES).

Повод: 17.12.2026 в проходе 21:00 (Стамбул) у 95 машин из 98 label otoyol
не распознан (лог "section_label_unrecognized detail=otoyol chars=62
digits=0 keywords=-"), то же 18.12 в 03:44 UTC; 15–16.12 — label kgm
(chars=27). Длины совпадают с названием оператора без статуса (сам текст не
логировался, поэтому это вывод, а не факт; у названия Avrasya тоже 62
символа). Контрольный ответ KGM 18.12.2026 09:35 UTC пришёл в прежнем
формате — "...(GEBZE-ORHANGAZİ-İZMİR OTOYOLU): Kayıt yok.".

Требования: такой оператор НЕ ПРОВЕРЕН (kind="partial", никогда не
"no_debt"), остальные секции, суммы и сверки — как раньше; отличается только
diagnostics (code=section_status_missing). Уведомлений о погашении или новой
задолженности частичный ответ не вызывает. Никаких реальных HTTP/CAPTCHA.
"""

import copy
import logging
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.turkey_bot.kgm import parser as kgm_parser  # noqa: E402
from reader.turkey_bot.kgm.parser import parse_submit_response  # noqa: E402
from reader.turkey_bot.kgm.provider import KgmProvider  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import TurkeyMonitoringSubscriptionRepository  # noqa: E402
from reader.turkey_bot.texts import format_unified_check_details, format_unified_check_result  # noqa: E402
from reader.turkey_bot.unified.check_service import _kgm_outcome_to_result  # noqa: E402
from reader.turkey_bot.unified.models import (  # noqa: E402
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402

_FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"
_SUCCESS_FIXTURES = sorted(_FIXTURES_DIR.glob("kgm_sorgulama_*_success.html"))
assert len(_SUCCESS_FIXTURES) == 1, _SUCCESS_FIXTURES
# Живая страница с долгом: KGM 2 строки (80 ₺), Avrasya 3 строки (2.580 ₺).
_DEBT_HTML = _SUCCESS_FIXTURES[0].read_text(encoding="utf-8")
# Живая страница без долга: все 10 секций "Kayıt yok.".
_LIVE_NO_DEBT_HTML = (_FIXTURES_DIR / "kgm_sorgulama_a123aa180_no_debt.html").read_text(encoding="utf-8")
_SYNTHETIC_NO_DEBT_HTML = (_FIXTURES_DIR / "kgm_sorgulama_no_debt_synthetic.html").read_text(encoding="utf-8")

_OTOYOL_NAME = "OTOYOL YATIRIM VE İŞLETME A.Ş. (GEBZE-ORHANGAZİ-İZMİR OTOYOLU)"
_OTOYOL_NO_DEBT = _OTOYOL_NAME + ": Kayıt yok."
_KGM_NAME = "KARAYOLLARI GENEL MÜDÜRLÜĞÜ"
_KGM_NO_DEBT = _KGM_NAME + ": Kayıt yok."
_KGM_DEBT = _KGM_NAME + ": 2 kayıt"
_AYDIN_NO_DEBT = "FERNAS OTOYOL İŞLETMESİ A.Ş. (AYDIN-DENİZLİ OTOYOLU): Kayıt yok."

_PLATE = "TEST0001"
_LOGGER = "reader.turkey_bot.kgm.provider"
_NOW = datetime(2026, 12, 17, 18, 5, 0, tzinfo=timezone.utc)
# Тот же контракт, что в test_kgm_partial_sections.py.
_SAFE_DIAGNOSTICS_RE = re.compile(r"[a-z_]+ [a-z_]+ [A-Za-z0-9_=+#,. -]*")
_FORBIDDEN_IN_DIAGNOSTICS = ("OTOYOL", "KARAYOLLARI", "GEBZE", "FERNAS", _PLATE, "<", ">", "'", "?")


def _replace_once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _panel(html: str) -> str:
    return f"{len(html)}|updatePanel|pnlSayfa|{html}|"


def _parse(html: str):
    return parse_submit_response(_panel(html))


def _assert_safe(outcome) -> None:
    diagnostics = outcome.diagnostics
    rendered = f"{diagnostics.category} {diagnostics.code} {diagnostics.detail}"
    assert _SAFE_DIAGNOSTICS_RE.fullmatch(rendered), rendered
    for forbidden in _FORBIDDEN_IN_DIAGNOSTICS:
        assert forbidden not in rendered


def _otoyol_name_only(html: str) -> str:
    return _replace_once(html, _OTOYOL_NO_DEBT, _OTOYOL_NAME)


def _debt_page_with_otoyol_debt() -> str:
    """Живая страница с долгом + долг Otoyol в ТЕКУЩЕМ формате label: строки
    Avrasya (те же колонки и порядок, см. живой ответ 18.12) скопированы в
    gvOtoyol, label "...: 3 kayıt", подытог и итоги YİD/общий пересчитаны."""
    soup = BeautifulSoup(_DEBT_HTML, "html.parser")
    rows = soup.find(id="gvAvrasya").find("tbody")
    table = soup.find(id="gvOtoyol")
    assert table.find("tbody") is None
    table.append(copy.copy(rows))
    soup.find(id="lblOtoyol").string = _OTOYOL_NAME + ": 3 kayıt"
    soup.find(id="lblOtoyolCezaToplam").string = "2.580,00 ₺"
    soup.find(id="lblYidToplamParaCezası").string = "5.160,00 ₺"
    soup.find(id="lblGenelCezaToplam").string = "5.240,00 ₺"
    return str(soup)


# ---- текущий формат label (старый и, как показал контрольный ответ, нынешний) ----

def test_current_label_format_without_debt_is_complete_no_debt():
    for html in (_LIVE_NO_DEBT_HTML, _SYNTHETIC_NO_DEBT_HTML):
        outcome = _parse(html)
        assert outcome.kind == "no_debt"
        assert outcome.unchecked_operators == ()
        assert (outcome.kgm_total, outcome.yid_total, outcome.grand_total) == (0, 0, 0)


def test_current_label_format_with_debt_reads_every_section():
    outcome = _parse(_DEBT_HTML)

    assert outcome.kind == "has_debt"
    assert {op.operator_key: op.subtotal for op in outcome.operators} == {
        "kgm": Decimal("80.00"), "avrasya": Decimal("2580.00"),
    }


def test_otoyol_debt_in_the_current_label_format_is_read():
    # Сериализация BeautifulSoup сама по себе разбор не меняет.
    assert _parse(str(BeautifulSoup(_DEBT_HTML, "html.parser"))).kind == "has_debt"

    outcome = _parse(_debt_page_with_otoyol_debt())

    assert outcome.kind == "has_debt"
    by_key = {op.operator_key: op for op in outcome.operators}
    assert list(by_key) == ["kgm", "avrasya", "otoyol"]
    assert len(by_key["otoyol"].items) == 3
    assert by_key["otoyol"].subtotal == Decimal("2580.00")
    assert outcome.grand_total == Decimal("5240.00")


# ---- label без статуса: 17.12.2026 ----

def test_otoyol_name_only_on_live_no_debt_page_is_partial_never_no_debt():
    outcome = _parse(_otoyol_name_only(_LIVE_NO_DEBT_HTML))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol",)
    assert outcome.operators == ()
    assert (outcome.diagnostics.category, outcome.diagnostics.code) == ("result_structure", "section_status_missing")
    assert outcome.diagnostics.detail == "otoyol status_missing remainder=no"
    assert outcome.message == f"unchecked operator sections: otoyol: {_OTOYOL_NAME!r}"
    _assert_safe(outcome)


def test_otoyol_name_only_keeps_debts_of_other_sections_and_their_checks():
    outcome = _parse(_otoyol_name_only(_DEBT_HTML))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol",)
    assert [op.operator_key for op in outcome.operators] == ["kgm", "avrasya"]
    assert sum(len(op.items) for op in outcome.operators) == 5
    assert (outcome.kgm_total, outcome.yid_total, outcome.grand_total) == (
        Decimal("80.00"), Decimal("2580.00"), Decimal("2660.00"),
    )
    assert outcome.diagnostics.code == "section_status_missing"
    assert outcome.diagnostics.detail == "otoyol status_missing remainder=no"


def test_rows_under_a_name_only_label_are_never_read():
    html = _replace_once(_debt_page_with_otoyol_debt(), _OTOYOL_NAME + ": 3 kayıt", _OTOYOL_NAME)

    outcome = _parse(html)

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol",)
    assert [op.operator_key for op in outcome.operators] == ["kgm", "avrasya"]
    # Итог страницы больше разобранных секций: сайт знает долг непроверенного
    # оператора, и это видно в detail (без суммы).
    assert outcome.diagnostics.detail == "otoyol status_missing remainder=yes"


def test_kgm_name_only_15_12_case_is_partial_with_status_missing():
    outcome = _parse(_replace_once(_LIVE_NO_DEBT_HTML, _KGM_NO_DEBT, _KGM_NAME))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("kgm",)
    assert outcome.diagnostics.code == "section_status_missing"
    assert outcome.diagnostics.detail == "kgm status_missing remainder=no"


@pytest.mark.parametrize(
    "label",
    [
        _OTOYOL_NAME + ":",
        "  " + _OTOYOL_NAME.replace(" ", "\n   ") + " ",
        _OTOYOL_NAME.lower(),
    ],
    ids=["trailing-colon", "whitespace", "lower-case"],
)
def test_name_only_detection_ignores_colon_whitespace_and_case(label):
    outcome = _parse(_replace_once(_LIVE_NO_DEBT_HTML, _OTOYOL_NO_DEBT, label))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol",)
    assert outcome.diagnostics.code == "section_status_missing"
    assert outcome.diagnostics.detail == "otoyol status_missing remainder=no"


def test_kgm_name_only_on_debt_page_never_reads_its_rows_and_marks_remainder():
    """Под label без статуса у KGM на странице с долгом остаются его 2 строки:
    они не читаются, итог KGM сверяется только как верхняя граница, а
    remainder=yes показывает, что сайт знает долг непроверенного оператора."""
    outcome = _parse(_replace_once(_DEBT_HTML, _KGM_DEBT, _KGM_NAME))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("kgm",)
    assert [op.operator_key for op in outcome.operators] == ["avrasya"]
    assert (outcome.kgm_total, outcome.grand_total) == (Decimal("80.00"), Decimal("2660.00"))
    assert outcome.diagnostics.code == "section_status_missing"
    assert outcome.diagnostics.detail == "kgm status_missing remainder=yes"
    result = _kgm_outcome_to_result(outcome, checked_at=_NOW)
    assert (result.status, result.error_type) == (ProviderStatus.ERROR, "partial_unchecked:kgm")
    assert (result.debt_count, result.total_amount) == (3, Decimal("2580.00"))


def test_every_operator_name_matches_its_label_on_the_live_pages():
    """Таблица названий взята из живых ответов: label каждой секции — это
    название + статус. Если сайт переименует оператора, тест покажет, какое
    название обновить (классификация от этого не зависит)."""
    for html in (_LIVE_NO_DEBT_HTML, _DEBT_HTML):
        soup = BeautifulSoup(html, "html.parser")
        for key, (label_id, _table_id, _subtotal_id) in kgm_parser._OPERATOR_SECTIONS.items():
            label = re.sub(r"\s+", " ", soup.find(id=label_id).get_text()).strip()
            name = kgm_parser._OPERATOR_LABEL_NAMES[key]
            assert label.startswith(name), (key, label)
            assert re.fullmatch(r":?\s*(Kayıt yok\.|\d+ kayıt)", label[len(name):].strip()), (key, label)


# ---- неизвестный label: прежнее поведение ----

@pytest.mark.parametrize(
    ("label", "keywords"),
    [
        (_OTOYOL_NAME + ": Sorgulama yapılamadı", "sorgu+yapilamadi"),
        ("Sistem bakımda", "bakim+sistem"),
        (_KGM_NAME, "-"),  # название ДРУГОГО оператора — не "без статуса"
    ],
    ids=["error-after-name", "other-text", "other-operator-name"],
)
def test_unknown_otoyol_label_is_still_unrecognized_and_unchecked(label, keywords):
    outcome = _parse(_replace_once(_LIVE_NO_DEBT_HTML, _OTOYOL_NO_DEBT, label))

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol",)
    assert outcome.diagnostics.code == "section_label_unrecognized"
    assert outcome.diagnostics.detail.startswith(f"otoyol chars={len(label)} ")
    assert f"keywords={keywords} " in outcome.diagnostics.detail
    _assert_safe(outcome)


def test_name_only_and_unknown_label_together_report_unrecognized_with_both_details():
    html = _replace_once(_otoyol_name_only(_LIVE_NO_DEBT_HTML), _AYDIN_NO_DEBT, "Sorgulama yapılamadı")

    outcome = _parse(html)

    assert outcome.kind == "partial"
    assert outcome.unchecked_operators == ("otoyol", "aydin_denizli")
    assert outcome.diagnostics.code == "section_label_unrecognized"
    assert outcome.diagnostics.detail.startswith("otoyol status_missing, aydin_denizli chars=20 ")
    _assert_safe(outcome)


def test_all_sections_without_status_is_unexpected_not_partial():
    """Без статуса сразу у всех — скорее смена формата страницы: code прежний,
    detail помечает каждую секцию status_missing."""
    html = _LIVE_NO_DEBT_HTML
    for name in kgm_parser._OPERATOR_LABEL_NAMES.values():
        html = re.sub(re.escape(name) + r":?\s*Kayıt yok\.", name, html)
    assert "Kayıt yok." not in html

    outcome = _parse(html)

    assert outcome.kind == "unexpected"
    assert outcome.diagnostics.code == "section_label_unrecognized"
    assert outcome.diagnostics.detail == ", ".join(
        f"{key} status_missing" for key in kgm_parser._OPERATOR_SECTIONS
    )
    assert outcome.operators == ()
    _assert_safe(outcome)


# ---- лог провайдера ----

class _FakeSession:
    def __init__(self, response_text: str):
        self._response_text = response_text
        self.last_submit_seconds: float | None = None

    async def submit(self, *, plate: str, captcha_code: str) -> str:
        self.last_submit_seconds = 0.64
        return self._response_text


async def test_provider_log_names_the_missing_status_without_site_text_or_plate(caplog):
    response = _panel(_otoyol_name_only(_LIVE_NO_DEBT_HTML))

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        outcome = await KgmProvider(_FakeSession(response)).submit(plate=_PLATE, captcha_code="22 03713")

    assert outcome.kind == "partial"
    warnings = [r.getMessage() for r in caplog.records if r.name == _LOGGER and r.levelno == logging.WARNING]
    assert warnings == [
        "KGM partial response: category=result_structure code=section_status_missing "
        f"detail=otoyol status_missing remainder=no submit_seconds=0.64 response_chars={len(response)}"
    ]
    for forbidden in (_PLATE, "OTOYOL", "GEBZE", "22 03713"):
        assert forbidden not in warnings[0]


# ---- статус, суммы, тексты и уведомления ----

def _provider(name: str, status: ProviderStatus, total: Decimal = Decimal(0)) -> ProviderCheckResult:
    return ProviderCheckResult(
        provider=name, status=status, debt_count=1 if status == ProviderStatus.HAS_DEBT else 0,
        principal_amount=total, penalty_amount=Decimal(0), total_amount=total,
        items=(), error_type=None, checked_at=_NOW,
    )


def _unified(kgm: ProviderCheckResult) -> UnifiedCheckResult:
    providers = (
        _provider("gib", ProviderStatus.NO_DEBT),
        ProviderCheckResult(
            provider="avrasya", status=ProviderStatus.ERROR, debt_count=0, principal_amount=None,
            penalty_amount=None, total_amount=None, items=(), error_type="disabled", checked_at=_NOW,
        ),
        kgm,
    )
    return UnifiedCheckResult(
        plate=_PLATE, started_at=_NOW, finished_at=_NOW,
        overall_status=derive_overall_status(providers), total_amount=total_amount_for(providers),
        providers=providers,
    )


def _kgm_from_page(html: str) -> ProviderCheckResult:
    return _kgm_outcome_to_result(_parse(html), checked_at=_NOW)


def test_name_only_page_becomes_kgm_error_with_partial_type_and_parsed_sums():
    no_debt = _kgm_from_page(_otoyol_name_only(_LIVE_NO_DEBT_HTML))
    with_debt = _kgm_from_page(_otoyol_name_only(_DEBT_HTML))

    assert (no_debt.status, no_debt.error_type) == (ProviderStatus.ERROR, "partial_unchecked:otoyol")
    assert (no_debt.debt_count, no_debt.total_amount) == (0, Decimal(0))
    assert (with_debt.status, with_debt.error_type) == (ProviderStatus.ERROR, "partial_unchecked:otoyol")
    assert (with_debt.debt_count, with_debt.total_amount) == (5, Decimal("2660.00"))
    assert (with_debt.principal_amount, with_debt.penalty_amount) == (None, None)

    run = _unified(no_debt)
    assert run.overall_status == OverallStatus.PARTIAL
    assert run.overall_status not in (OverallStatus.NO_DEBT, OverallStatus.HAS_DEBT)


def test_text_names_the_unchecked_otoyol_section_and_never_says_no_debt():
    run = _unified(_kgm_from_page(_otoyol_name_only(_LIVE_NO_DEBT_HTML)))
    text = format_unified_check_result(run)

    assert "🛣 Платные дороги и мосты — ⚠️ проверены не все дороги" in text.split("\n")
    assert "🛣 Платные дороги и мосты — 0 ₺" not in text
    assert "Не ответили: Otoyol (Gebze-Orhangazi-İzmir)." in format_unified_check_details(run)


class _ScriptedCheckService:
    def __init__(self, results):
        self._results = list(results)

    async def check(self, plate, **kwargs):
        return self._results.pop(0)


class _RecordingNotifier:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


def _monitoring(results, baseline: UnifiedCheckResult):
    runs = TurkeyCheckRunRepository(":memory:")
    subscriptions = TurkeyMonitoringSubscriptionRepository(":memory:")
    notifier = _RecordingNotifier()
    service = TurkeyMonitoringService(_ScriptedCheckService(results), runs, subscriptions, notifier)
    subscription = subscriptions.enable(telegram_user_id=111, telegram_chat_id=1110, plate=_PLATE)
    runs.save(baseline, telegram_user_id=111, telegram_chat_id=1110, initiator="monitoring_21:00")
    return service, runs, notifier, subscription


@pytest.mark.parametrize(
    ("baseline_page", "partial_page"),
    [
        (_DEBT_HTML, _otoyol_name_only(_LIVE_NO_DEBT_HTML)),  # известный долг -> "ничего не найдено"
        (_LIVE_NO_DEBT_HTML, _otoyol_name_only(_DEBT_HTML)),  # без долга -> долг в проверенных секциях
        (_DEBT_HTML, _otoyol_name_only(_DEBT_HTML)),          # тот же долг
    ],
    ids=["known-debt-then-nothing", "no-debt-then-debt", "same-debt"],
)
async def test_name_only_partial_never_notifies_and_keeps_the_last_complete_kgm_result(baseline_page, partial_page):
    baseline_kgm = _kgm_from_page(baseline_page)
    service, runs, notifier, subscription = _monitoring(
        [_unified(_kgm_from_page(partial_page))], baseline=_unified(baseline_kgm),
    )

    await service.check_now_and_notify_if_changed(subscription, initiator="21:00")

    assert notifier.sent == []
    last_ok = runs.get_last_successful_provider_result_for_subscriber(_PLATE, "kgm", telegram_user_id=111)
    assert (last_ok.status, last_ok.total_amount) == (baseline_kgm.status, baseline_kgm.total_amount)
