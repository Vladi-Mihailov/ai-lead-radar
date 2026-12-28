"""Нормализованная, provider-агностичная модель результата проверки —
единая для GIB/Avrasya/KGM (см. reader/turkey_bot/unified/check_service.py).

ВАЖНО (см. задачу "Перестроить UX Turkey test bot"): captcha_code — входной
технический параметр для providerов (см. captcha_resolver.py), сама эта
модель ничего не знает про CAPTCHA/OCR — только конечный статус проверки.
ERROR (включая "captcha недоступна/отклонена") НИКОГДА не эквивалентен
NO_DEBT — это разные статусы, не путать местами нигде в вызывающем коде."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

_KNOWN_PROVIDERS = ("gib", "avrasya", "kgm")


class ProviderStatus(StrEnum):
    HAS_DEBT = "has_debt"
    NO_DEBT = "no_debt"
    ERROR = "error"


class OverallStatus(StrEnum):
    HAS_DEBT = "has_debt"
    NO_DEBT = "no_debt"
    PARTIAL = "partial"
    ERROR = "error"


@dataclass(frozen=True)
class DebtItem:
    """Нормализованный элемент долга — для истории/change detection.

    reference — стабильный natural key провайдера, ТОЛЬКО если он реально
    существует (см. design report: "не придумывать искусственный id,
    который может быть нестабилен") — сейчас заполняется ТОЛЬКО для GIB
    (GibFineRecord.protocol_no — настоящий номер протокола). У Avrasya/KGM
    (AvrasyaDebtItem/KgmDebtItem) стабильного id нет вообще — reference
    остаётся None, item-level diff для них невозможен (см.
    reader/turkey_bot/monitoring/change_detector.py — сравнение
    падает обратно на provider-level: status/debt_count/principal/
    penalty/total)."""

    reference: str | None
    amount: Decimal
    description: str | None
    # Ключ оператора KGM (kgm/models.py::OPERATOR_DISPLAY_NAMES: "kgm",
    # "avrasya", "otoyol", ...) — только у строк KGM и только с 28.12.2026
    # (у сохранённых раньше строк его нет: None, см. unified/categories.py).
    # Нужен лишь для отображения — тоннель отдельно от дорог; сравнение
    # результатов (change_detector.py) его не использует.
    operator: str | None = None


@dataclass(frozen=True)
class ProviderCheckResult:
    provider: str  # "gib" | "avrasya" | "kgm"
    status: ProviderStatus
    debt_count: int
    principal_amount: Decimal | None
    penalty_amount: Decimal | None
    total_amount: Decimal
    items: tuple[DebtItem, ...]
    error_type: str | None  # None, если status != ERROR
    checked_at: datetime

    def __post_init__(self) -> None:
        if self.provider not in _KNOWN_PROVIDERS:
            raise ValueError(f"Неизвестный provider: {self.provider!r}")
        if self.status == ProviderStatus.ERROR and self.error_type is None:
            raise ValueError("ProviderCheckResult со статусом ERROR должен иметь error_type")


# Частичный ответ провайдера (сейчас только KGM, см. kgm/models.py::
# KgmSubmitOutcome, kind == "partial"): часть секций не проверена. Такой
# результат — status ERROR, а НЕ HAS_DEBT/NO_DEBT: "последние успешные"
# выборки (status != 'error', см. run_repository.py), baseline мониторинга,
# change_detector.py, total_amount_for() и список долгов его не используют,
# поэтому непроверенный оператор не может ни обнулить известную
# задолженность, ни вызвать уведомление о погашении. Разобранные секции при
# этом сохраняются: items/debt_count/total_amount — только по проверенным
# секциям (нижняя граница; principal/penalty — None), а список непроверенных
# секций — в error_type (отдельной колонки в БД нет).
PARTIAL_ERROR_TYPE_PREFIX = "partial_unchecked:"
_SECTION_KEY_RE = re.compile(r"[a-z_]{1,40}")


def partial_error_type(unchecked_sections: Iterable[str]) -> str:
    keys = tuple(unchecked_sections)
    if not keys or not all(_SECTION_KEY_RE.fullmatch(key) for key in keys):
        raise ValueError(f"Некорректный список непроверенных секций: {keys!r}")
    return PARTIAL_ERROR_TYPE_PREFIX + ",".join(keys)


def unchecked_sections_from_error_type(error_type: str | None) -> tuple[str, ...]:
    """Ключи непроверенных секций из error_type (см. partial_error_type);
    () для любого другого error_type и для None."""
    if not error_type or not error_type.startswith(PARTIAL_ERROR_TYPE_PREFIX):
        return ()
    keys = error_type[len(PARTIAL_ERROR_TYPE_PREFIX):].split(",")
    return tuple(key for key in keys if _SECTION_KEY_RE.fullmatch(key))


def unchecked_sections(result: ProviderCheckResult) -> tuple[str, ...]:
    """Непроверенные секции частичного результата; () для полного
    результата и для обычной ошибки."""
    if result.status != ProviderStatus.ERROR:
        return ()
    return unchecked_sections_from_error_type(result.error_type)


@dataclass(frozen=True)
class UnifiedCheckResult:
    plate: str
    started_at: datetime
    finished_at: datetime
    overall_status: OverallStatus
    total_amount: Decimal
    providers: tuple[ProviderCheckResult, ...]

    def provider_result(self, provider: str) -> ProviderCheckResult | None:
        return next((p for p in self.providers if p.provider == provider), None)


SWITCHED_OFF_ERROR_TYPE = "disabled"


def is_switched_off(result: ProviderCheckResult) -> bool:
    """Источник выключен выключателем и в этой проверке не запрашивался
    (см. check_service.py::_check_avrasya, avrasya/switch.py)."""
    return result.status == ProviderStatus.ERROR and result.error_type == SWITCHED_OFF_ERROR_TYPE


def derive_overall_status(providers: tuple[ProviderCheckResult, ...]) -> OverallStatus:
    """Правило (см. задачу):
      - все ERROR -> ERROR;
      - хотя бы один ERROR, но не все -> PARTIAL;
      - все успешны, хотя бы один HAS_DEBT -> HAS_DEBT;
      - все успешны и все NO_DEBT -> NO_DEBT.
    ERROR никогда не интерпретируется как NO_DEBT (см. задачу п.4/п.7).
    Частичный результат провайдера (см. partial_error_type) — тоже ERROR:
    run с ним — PARTIAL, а не HAS_DEBT/NO_DEBT. Run, где ВСЕ провайдеры
    ERROR, остаётся ERROR, даже если один из них частичный: выборки
    "overall_status != 'error'" не должны принимать run без единого
    полного ответа за достоверный.

    Источник, выключенный выключателем (error_type "disabled", сейчас прямая
    проверка Avrasya, см. avrasya/switch.py), в правило не входит: его не
    запрашивали, это не сбой. Долг тоннеля при этом проверяется разделом
    Avrasya внутри KGM (см. unified/categories.py), поэтому одна лишь
    выключенная прямая проверка не делает run частичным. Run, в котором
    кроме выключенных источников ничего нет, — ERROR."""
    statuses = [p.status for p in providers if not is_switched_off(p)]
    if not statuses or all(s == ProviderStatus.ERROR for s in statuses):
        return OverallStatus.ERROR
    if any(s == ProviderStatus.ERROR for s in statuses):
        return OverallStatus.PARTIAL
    if any(s == ProviderStatus.HAS_DEBT for s in statuses):
        return OverallStatus.HAS_DEBT
    return OverallStatus.NO_DEBT


# См. задачу "Улучшить формат unified Turkey check и расчёт итоговой
# суммы": задолженность Avrasya Tüneli УЖЕ входит в KGM ("Платные дороги,
# включая тунели" — сам KGM-портал агрегирует Avrasya как одного из своих
# операторов, см. reader/turkey_bot/texts.py::_KGM_OPERATOR_EMOJI/
# format_kgm_has_debt_messages — "Avrasya Tüneli" уже встречался как ИМЯ
# ОПЕРАТОРА внутри KGM-ответа) — прибавлять Avrasya's total_amount ЕЩЁ РАЗ
# к общему "Итого" задвоило бы задолженность. Avrasya's СОБСТВЕННЫЙ
# ProviderCheckResult.total_amount этим НЕ затрагивается — исключается
# ТОЛЬКО из этой агрегированной суммы, в своей строке/детализации Avrasya
# по-прежнему показывает полную сумму (см. design report примера: GIB=80,
# Avrasya=2580, KGM=2660 -> Итого=2740, а не 5320).
_EXCLUDED_FROM_OVERALL_TOTAL = frozenset({"avrasya"})


def total_amount_for(providers: tuple[ProviderCheckResult, ...]) -> Decimal:
    """Сумма total_amount у HAS_DEBT-провайдеров (NO_DEBT/ERROR вносят 0),
    ИСКЛЮЧАЯ providers из _EXCLUDED_FROM_OVERALL_TOTAL (см. выше — сейчас
    только Avrasya, её долг уже учтён внутри KGM)."""
    return sum(
        (
            p.total_amount for p in providers
            if p.status == ProviderStatus.HAS_DEBT and p.provider not in _EXCLUDED_FROM_OVERALL_TOTAL
        ),
        Decimal(0),
    )
