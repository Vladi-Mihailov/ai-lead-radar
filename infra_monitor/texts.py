"""Russian message texts for Telegram (plain text, no Markdown, so no escaping problems)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo

try:
    from zoneinfo import ZoneInfo

    TBILISI: tzinfo = ZoneInfo("Asia/Tbilisi")
except Exception:  # noqa: BLE001 - no tzdata: Georgia has been UTC+4 without DST since 2005
    TBILISI = timezone(timedelta(hours=4), "Тбилиси")

ICON = {"CRITICAL": "🔴", "WARNING": "🟠", "PAYMENT": "🟡", "RECOVERED": "🟢"}


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def duration(td: timedelta) -> str:
    """10 минут · 2 ч 15 мин · 3 дня 4 ч."""
    minutes = max(0, int(td.total_seconds() // 60))
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days} {plural(days, 'день', 'дня', 'дней')}" + (f" {hours} ч" if hours else "")
    if hours:
        return f"{hours} ч" + (f" {mins} мин" if mins else "")
    return f"{mins} {plural(mins, 'минута', 'минуты', 'минут')}"


def tbilisi(dt: datetime | None) -> str:
    if dt is None:
        return "нет данных"
    return dt.astimezone(TBILISI).strftime("%d.%m.%Y %H:%M") + " Тбилиси"


def days_word(n: int) -> str:
    return f"{n} {plural(n, 'день', 'дня', 'дней')}"


def incident_message(*, severity: str, kind_label: str, title: str, summary: str, opened_at: datetime,
                     now: datetime, last_ok_at: datetime | None, affected: list[str], detail: str = "",
                     reminder: int = 0, repeat: bool = False) -> str:
    head = {"CRITICAL": "КРИТИЧЕСКАЯ ОШИБКА", "WARNING": "ЧАСТИЧНАЯ ДЕГРАДАЦИЯ"}[severity]
    if reminder:
        head += f" — НЕ УСТРАНЕНО (напоминание {reminder})"
    elif repeat:
        head += " — ПОВТОРНО"
    lines = [f"{ICON[severity]} {head}", "", f"{kind_label}: {title}", f"Статус: {summary}",
             f"Продолжительность: {duration(now - opened_at)}"]
    if detail:
        lines.append(f"Подробности: {detail}")
    if affected:
        lines += ["", "Затронутые сервисы:"] + [f"- {a}" for a in affected]
    lines += ["", "Последняя успешная проверка:", tbilisi(last_ok_at)]
    return "\n".join(lines)


def recovered_message(*, kind_label: str, title: str, opened_at: datetime, now: datetime, was: str,
                      also_recovered: list[str]) -> str:
    lines = [f"{ICON['RECOVERED']} ВОССТАНОВЛЕНО", "", f"{kind_label}: {title}", f"Было: {was}",
             f"Длительность сбоя: {duration(now - opened_at)}", f"Начало: {tbilisi(opened_at)}",
             f"Восстановлено: {tbilisi(now)}"]
    if also_recovered:
        lines += ["", "Также восстановлены:"] + [f"- {a}" for a in also_recovered]
    return "\n".join(lines)


def downgrade_message(*, kind_label: str, title: str, summary: str, opened_at: datetime, now: datetime) -> str:
    return "\n".join([f"{ICON['WARNING']} ЧАСТИЧНО ВОССТАНОВЛЕНО", "", f"{kind_label}: {title}",
                      f"Статус: {summary}", f"Продолжительность сбоя: {duration(now - opened_at)}"])


def payment_message(*, title: str, due: date, days_left: int, amount: str, where: str, item_id: str,
                    next_due: date) -> str:
    if days_left > 0:
        head, left = "🟡 ПРИБЛИЖАЕТСЯ СРОК ОПЛАТЫ", f"Осталось: {days_word(days_left)}"
    elif days_left == 0:
        head, left = "🟡 СЕГОДНЯ ПОСЛЕДНИЙ ДЕНЬ ОПЛАТЫ", "Осталось: сегодня"
    else:
        head, left = "🔴 СРОК ОПЛАТЫ ИСТЁК", f"Просрочено: {days_word(-days_left)}"
    lines = [head, "", f"Услуга: {title}", f"Оплачено до: {due.strftime('%d.%m.%Y')}", left]
    if amount:
        lines.append(f"Сумма: {amount}")
    if where:
        lines.append(f"Где оплатить: {where}")
    lines += ["", f"После оплаты отправьте: /paid {item_id} {next_due.isoformat()}"]
    return "\n".join(lines)
