"""Тексты уведомлений мониторинга (см. design report п.11 задачи
"Перестроить UX Turkey test bot") — построены ТОЛЬКО из уже нормализованных
ChangeDetector.ProviderChange (и, для разбивки KGM, текущего результата того
же провайдера), никогда из сырых provider-ответов напрямую (тот же принцип
"не выводить сырые данные пользователю", что и в reader/turkey_bot/texts.py).

Названия — те же категории, что на экране результата (задача 28.12.2026
«понятный результат проверки»): ответ KGM включает раздел Евразийского
тоннеля, поэтому уведомление KGM показывает разбивку «тоннель / дороги и
мосты» — одна сумма, без задвоения."""

from __future__ import annotations

from decimal import Decimal

from reader.turkey_bot.monitoring.change_detector import ChangeType, ProviderChange
from reader.turkey_bot.unified.categories import CategoryState, split_kgm
from reader.turkey_bot.unified.models import ProviderCheckResult, ProviderStatus

_PROVIDER_DISPLAY_NAMES = {
    "gib": "👮 Штрафы ГИБДД Турции",
    "avrasya": "🚇 Евразийский тоннель",
    "kgm": "🛣 Платные дороги, мосты и Евразийский тоннель",
}
_KGM_BREAKDOWN_LABELS = ("🚇 Евразийский тоннель", "🛣 Платные дороги и мосты")


def _format_try_amount(amount: Decimal) -> str:
    """Тот же формат, что и reader/turkey_bot/texts.py::
    _format_try_amount (не импортирую оттуда напрямую, чтобы
    monitoring/ не зависел от texts.py, но алгоритм намеренно идентичен —
    единственный источник истины для формата сумм в проекте)."""
    quantized = amount.quantize(Decimal("0.01"))
    if quantized == quantized.to_integral_value():
        return f"{int(quantized):,}".replace(",", " ") + " ₺"
    formatted = f"{quantized:,.2f}".replace(",", " ").replace(".", ",")
    return f"{formatted} ₺"


def _kgm_breakdown(current: ProviderCheckResult | None) -> list[str]:
    """«🚇 Евразийский тоннель — …» и «🛣 Платные дороги и мосты — …» из
    текущего ответа KGM с долгом; сумма строк равна сумме KGM."""
    if current is None or current.provider != "kgm" or current.status != ProviderStatus.HAS_DEBT:
        return []
    tunnel, roads = split_kgm(current)
    if tunnel.state != CategoryState.OK or roads.state != CategoryState.OK:
        return []
    return [f"{label} — {_format_try_amount(category.amount)}"
            for label, category in zip(_KGM_BREAKDOWN_LABELS, (tunnel, roads))]


def format_change_notification(
    plate: str, change: ProviderChange, *, current: ProviderCheckResult | None = None,
) -> str:
    """current — текущий результат того же провайдера (для KGM — разбивка на
    тоннель и дороги); без него — прежний текст без разбивки."""
    provider_name = _PROVIDER_DISPLAY_NAMES.get(change.provider, change.provider)

    if change.change_type == ChangeType.NEW_DEBT:
        header = "🔔 Новая задолженность"
    elif change.change_type == ChangeType.DEBT_RESOLVED:
        header = "✅ Задолженность погашена"
    else:
        header = "🔔 Изменение задолженности"

    lines = [header, "", f"🚗 {plate}", provider_name, ""]

    if change.change_type == ChangeType.NEW_DEBT:
        lines.append(f"Сумма: {_format_try_amount(change.current_total)}")
    elif change.change_type == ChangeType.DEBT_RESOLVED:
        lines.append(f"Было: {_format_try_amount(change.previous_total)}")
    else:
        diff = change.current_total - change.previous_total
        change_str = f"+{_format_try_amount(diff)}" if diff >= 0 else f"-{_format_try_amount(-diff)}"
        lines.append(f"Было: {_format_try_amount(change.previous_total)}")
        lines.append(f"Стало: {_format_try_amount(change.current_total)}")
        lines.append(f"Изменение: {change_str}")

    if change.change_type != ChangeType.DEBT_RESOLVED:
        breakdown = _kgm_breakdown(current)
        if breakdown:
            lines += ["", "Из них:", *breakdown]

    return "\n".join(lines)
