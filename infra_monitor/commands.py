"""Admin commands in the monitor bot. Only the configured admin chat is obeyed; everything else is ignored."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from . import report, texts

log = logging.getLogger(__name__)

HELP = """Команды мониторинга:
/status — открытые проблемы
/payments — сроки оплаты серверов и доменов
/paid <id> [ГГГГ-ММ-ДД] — отметить оплату (без даты — продлить на период)
/mute <проверка> <часы> — временно не присылать уведомления по проверке
/unmute <проверка> — вернуть уведомления
/report — сводка сейчас"""


def handle(engine, text: str, now: datetime, by: str = "") -> str:
    parts = text.strip().split()
    if not parts:
        return HELP
    cmd = parts[0].split("@", 1)[0].lower()
    args = parts[1:]
    if cmd == "/status":
        return report.status_text(engine, now)
    if cmd == "/report":
        return report.daily_report(engine, now)
    if cmd == "/payments":
        return report.payments_text(engine, now)
    if cmd == "/paid":
        if not args:
            return "Формат: /paid <id> [ГГГГ-ММ-ДД]\n" + report.payments_text(engine, now)
        ids = {p.id: p for p in engine.payments}
        if args[0] not in ids:
            return f"Неизвестный id «{args[0]}». Есть: {', '.join(ids)}"
        new_due = None
        if len(args) > 1:
            try:
                new_due = date.fromisoformat(args[1])
            except ValueError:
                return "Дата в формате ГГГГ-ММ-ДД, например 2027-02-25"
            if new_due <= now.astimezone(texts.TBILISI).date():
                return "Новая дата должна быть в будущем."
        due = engine.mark_paid(args[0], new_due, now, by)
        first = max(ids[args[0]].stages or (0,))
        return (f"✅ {ids[args[0]].title}: оплачено до {due.strftime('%d.%m.%Y')}. "
                f"Напоминания начнутся за {texts.days_word(first)}.")
    if cmd == "/mute":
        if len(args) != 2 or not args[1].isdigit():
            return "Формат: /mute <проверка> <часы>"
        matched = [c for c in engine.specs if c == args[0] or c.startswith(args[0] + ".")]
        if not matched:
            return f"Проверка «{args[0]}» не найдена."
        until = now + timedelta(hours=min(int(args[1]), 24 * 14))
        for c in matched:
            engine.state.mute(c, until)
        return f"🔕 Без уведомлений до {texts.tbilisi(until)}: {len(matched)} проверок."
    if cmd == "/unmute":
        if len(args) != 1:
            return "Формат: /unmute <проверка>"
        matched = [c for c in engine.specs if c == args[0] or c.startswith(args[0] + ".")]
        for c in matched:
            engine.state.mute(c, now)
        return f"🔔 Уведомления включены: {len(matched)} проверок."
    return HELP


def poll(engine, tg, admin_chat_id: str, now: datetime, timeout: int = 0) -> int:
    """One getUpdates round; returns how many commands were handled, or -1 if Telegram is unreachable."""
    offset = int(engine.state.get("tg_offset", "0"))
    try:
        updates = tg.call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": '["message"]'})
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram getUpdates failed: %s", exc)
        return -1
    handled = 0
    for u in updates:
        engine.state.set("tg_offset", str(u["update_id"] + 1))
        msg = u.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        if chat != str(admin_chat_id) or not str(msg.get("text", "")).startswith("/"):
            continue
        try:
            answer = handle(engine, msg["text"], now, by=str((msg.get("from") or {}).get("id", "")))
        except Exception as exc:  # noqa: BLE001
            log.exception("command failed")
            answer = f"Ошибка команды: {type(exc).__name__}"
        engine._send(answer)
        handled += 1
    return handled
