"""
Regression tests for the new unified check result format and overall
total calculation (see task "Улучшить формат unified Turkey check и
расчёт итоговой суммы"). Builds real GibFineRecord/AvrasyaDebtItem/
KgmDebtItem (the actual structured models already returned by the
providers) and runs them through the REAL conversion helpers in
reader/turkey_bot/unified/check_service.py — not synthetic DebtItem
objects — so a future regression in field extraction would be caught
here, not just a layout regression. No real HTTP/CAPTCHA anywhere."""

import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.turkey_bot import texts
from reader.turkey_bot.avrasya.models import AvrasyaDebtItem
from reader.turkey_bot.gib.models import GibFineRecord
from reader.turkey_bot.kgm.models import KgmDebtItem
from reader.turkey_bot.unified.check_service import (
    _avrasya_item_description,
    _gib_fine_description,
    _kgm_item_description,
)
from reader.turkey_bot.unified.models import (
    DebtItem,
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)

_NOW = datetime(2026, 9, 20, 15, 43, tzinfo=timezone.utc)


def _provider_result(name, status, *, items=(), total=Decimal(0), principal=None, penalty=None, error_type=None):
    return ProviderCheckResult(
        provider=name, status=status, debt_count=len(items),
        principal_amount=principal if principal is not None else total,
        penalty_amount=penalty if penalty is not None else Decimal(0),
        total_amount=total, items=items, error_type=error_type, checked_at=_NOW,
    )


def _unified(*providers) -> UnifiedCheckResult:
    return UnifiedCheckResult(
        plate="M295YB196", started_at=_NOW, finished_at=_NOW,
        overall_status=derive_overall_status(providers), total_amount=total_amount_for(providers),
        providers=providers,
    )


def _build_example_result() -> UnifiedCheckResult:
    """Ровно сценарий из задачи: GIB=80, Avrasya=2580, KGM=2660."""
    gib_fine = GibFineRecord(
        protocol_no="TR12345", plate="M295YB196", amount=Decimal(80), description="d",
        violation_date=date(2026, 9, 10), authority="Istanbul Trafik", late_fee=None, discount=None,
        location="ISTANBUL", violation_description="Hiz siniri ihlali",
        location_ru="Стамбул", violation_description_ru="Превышение скорости",
    )
    gib = _provider_result(
        "gib", ProviderStatus.HAS_DEBT, total=Decimal(80),
        items=(DebtItem(reference=gib_fine.protocol_no, amount=Decimal(80), description=_gib_fine_description(gib_fine)),),
    )

    avrasya_raw = AvrasyaDebtItem(principal_amount=Decimal(2580), total_amount=Decimal(2580), service_file_type="HGS")
    avrasya = _provider_result(
        "avrasya", ProviderStatus.HAS_DEBT, total=Decimal(2580),
        items=(DebtItem(reference=None, amount=Decimal(2580), description=_avrasya_item_description(avrasya_raw)),),
    )

    kgm_item_1 = KgmDebtItem(
        operator="kgm", date_time=datetime(2025, 10, 9, 13, 41), entry_station="DİLİSKELESİ",  # noqa: DTZ001
        exit_station="LİMAN SGS", vehicle_class="1", base_toll=Decimal(32), payable_amount=Decimal(160),
        penalty_free_deadline=date(2025, 11, 18),
    )
    kgm_item_2 = KgmDebtItem(
        operator="kgm", date_time=datetime(2026, 8, 31, 15, 44), entry_station="GEREDE",  # noqa: DTZ001
        exit_station="TOPAĞAÇ SGS", vehicle_class="1", base_toll=Decimal(237), payable_amount=Decimal(474),
        penalty_free_deadline=date(2026, 9, 15),
    )
    kgm = _provider_result(
        "kgm", ProviderStatus.HAS_DEBT, total=Decimal(2660), principal=Decimal(269), penalty=Decimal(1391),
        items=(
            DebtItem(reference=None, amount=Decimal(160), description=_kgm_item_description(kgm_item_1)),
            DebtItem(reference=None, amount=Decimal(474), description=_kgm_item_description(kgm_item_2)),
        ),
    )

    return _unified(gib, avrasya, kgm)


# ---- 1. GIB=80, Avrasya=2580, KGM=2660 -> overall total=2740 ----

def test_overall_total_excludes_avrasya_matching_task_example():
    result = _build_example_result()

    assert result.provider_result("gib").total_amount == Decimal(80)
    assert result.provider_result("avrasya").total_amount == Decimal(2580)
    assert result.provider_result("kgm").total_amount == Decimal(2660)
    assert result.total_amount == Decimal(2740)
    assert result.overall_status == OverallStatus.HAS_DEBT


# ---- 2. Summary shows translated provider names with the exact labels ----

def test_main_screen_shows_three_categories_and_the_total():
    """Тоннель — раздел KGM (в примере строк тоннеля нет): прямая проверка
    Avrasya в итог не добавляется — итог 2 740 ₺, как сохранённый
    total_amount, без задвоения."""
    lines = texts.format_unified_check_result(_build_example_result()).split("\n")

    assert lines[2] == texts.RESULT_STATUS_HAS_DEBT
    assert lines[4:7] == [
        "👮 Штрафы ГИБДД Турции — 80 ₺", "🚇 Евразийский тоннель — 0 ₺", "🛣 Платные дороги и мосты — 2 660 ₺",
    ]
    assert "💰 Итого к оплате — 2 740 ₺" in lines
    assert not any("5 320" in line for line in lines)


# ---- 3. "Детализация:" section is present ----

def test_details_screen_has_its_header_and_the_main_screen_has_no_rows():
    result = _build_example_result()

    assert texts.format_unified_check_details(result).startswith(texts.DETAILS_HEADER)
    main = texts.format_unified_check_result(result)
    assert "Стоимость" not in main and "Сумма:" not in main


def test_detail_section_absent_when_nothing_to_detail():
    """Ни у одного провайдера нет строк — в «Подробнее» только категории."""
    result = _unified(
        _provider_result("gib", ProviderStatus.NO_DEBT),
        _provider_result("avrasya", ProviderStatus.NO_DEBT),
        _provider_result("kgm", ProviderStatus.ERROR, error_type="transport_error"),
    )
    details = texts.format_unified_check_details(result)

    assert "📅" not in details and "Стоимость" not in details


# ---- 4. KGM structured item shows date/time, route, Стоимость, К оплате,
# Без штрафа до, exactly as specified in the task ----

def test_kgm_item_detail_shows_all_structured_fields_when_present():
    kgm_item = KgmDebtItem(
        operator="kgm", date_time=datetime(2025, 10, 9, 13, 41), entry_station="DİLİSKELESİ",  # noqa: DTZ001
        exit_station="LİMAN SGS", vehicle_class="1", base_toll=Decimal(32), payable_amount=Decimal(160),
        penalty_free_deadline=date(2025, 11, 18),
    )

    description = _kgm_item_description(kgm_item)

    assert description == (
        "09.10.2025 13:41\n"
        "DİLİSKELESİ → LİMAN SGS\n"
        "Стоимость: 32 ₺\n"
        "Штраф: 128 ₺\n"
        "К оплате: 160 ₺\n"
        "Без штрафа до: 18.11.2025"
    )


def test_kgm_item_detail_omits_deadline_when_absent_never_invents_it():
    kgm_item = KgmDebtItem(
        operator="kgm", date_time=datetime(2025, 10, 9, 13, 41), entry_station="A",  # noqa: DTZ001
        exit_station="B", vehicle_class=None, base_toll=Decimal(32), payable_amount=Decimal(160),
        penalty_free_deadline=None,
    )

    description = _kgm_item_description(kgm_item)

    assert "Без штрафа до" not in description


def test_multiple_kgm_items_all_shown_in_detail_section():
    result = _build_example_result()
    details = texts.format_unified_check_details(result)

    for expected in (
        "📅 09.10.2025 13:41", "DİLİSKELESİ → LİMAN SGS", "Оплатить без штрафа до: 18.11.2025",
        "📅 31.08.2026 15:44", "GEREDE → TOPAĞAÇ SGS", "Оплатить без штрафа до: 15.09.2026",
    ):
        assert expected in details
        assert expected not in texts.format_unified_check_result(result)


# ---- 5. Avrasya is not lost from the detail section despite being
# excluded from the overall total ----

def test_a_different_direct_avrasya_answer_is_explained_but_never_added_to_the_total():
    result = _build_example_result()
    details = texts.format_unified_check_details(result)

    assert texts.TUNNEL_SOURCES_DIFFER_NOTE.format(amount="2 580 ₺") in details
    assert "💰 Итого к оплате — 2 740 ₺" in details
    assert "5 320" not in details


def test_avrasya_provider_result_keeps_its_own_total_amount_unchanged():
    """Явное требование задачи: "provider result Avrasya должен
    по-прежнему хранить собственные 2580 ₺ — меняется только overall
    total"."""
    result = _build_example_result()

    assert result.provider_result("avrasya").total_amount == Decimal(2580)


# ---- 6. PARTIAL/ERROR formatting is not broken ----

def test_partial_formatting_still_safe_with_new_layout():
    result = _unified(
        _provider_result("gib", ProviderStatus.ERROR, error_type="captcha_unavailable"),
        _provider_result("avrasya", ProviderStatus.NO_DEBT),
        _provider_result(
            "kgm", ProviderStatus.HAS_DEBT, total=Decimal(160),
            items=(DebtItem(reference=None, amount=Decimal(160), description="09.10.2025 13:41\nA → B\nСтоимость: 32 ₺\nК оплате: 160 ₺"),),
        ),
    )
    lines = texts.format_unified_check_result(result).split("\n")

    assert f"👮 Штрафы ГИБДД Турции — {texts.CATEGORY_UNAVAILABLE_TEXT}" in lines
    assert "💰 Итого к оплате — не менее 160 ₺" in lines
    assert texts.RESULT_INCOMPLETE_WARNING in lines
    details = texts.format_unified_check_details(result)
    assert "📅 09.10.2025 13:41" in details  # KGM всё ещё детализирован
    assert "Причина: сайт не пропустил автоматическую проверку." in details


def test_error_formatting_still_safe_with_new_layout():
    result = _unified(
        _provider_result("gib", ProviderStatus.ERROR, error_type="captcha_unavailable"),
        _provider_result("avrasya", ProviderStatus.ERROR, error_type="captcha_unavailable"),
        _provider_result("kgm", ProviderStatus.ERROR, error_type="captcha_unavailable"),
    )
    rendered = texts.format_unified_check_result(result)

    assert texts.RESULT_STATUS_FAILED in rendered
    assert "💰 Итого к оплате — не определено" in rendered
    assert "🕐 Попытка проверки" in rendered
    assert "0 ₺" not in rendered
    assert "Стоимость" not in texts.format_unified_check_details(result)


# ---- Cross-check: production formula must never re-introduce GIB +
# Avrasya + KGM without excluding Avrasya ----

def test_total_amount_for_never_sums_gib_avrasya_kgm_naively():
    gib = _provider_result("gib", ProviderStatus.HAS_DEBT, total=Decimal(80))
    avrasya = _provider_result("avrasya", ProviderStatus.HAS_DEBT, total=Decimal(2580))
    kgm = _provider_result("kgm", ProviderStatus.HAS_DEBT, total=Decimal(2660))

    total = total_amount_for((gib, avrasya, kgm))

    naive_sum = Decimal(80) + Decimal(2580) + Decimal(2660)
    assert total == Decimal(2740)
    assert total != naive_sum
