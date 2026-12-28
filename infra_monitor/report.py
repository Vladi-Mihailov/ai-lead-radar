"""Daily summary (09:00 Tbilisi) and the /status answer."""

from __future__ import annotations

from datetime import datetime, timedelta

from . import texts
from .model import Severity

PAYMENT_HORIZON_DAYS = 30
STALE_AFTER = timedelta(minutes=20)


def _counts(engine, now: datetime) -> tuple[int, int, int, list[str]]:
    crit = warn = ok = 0
    stale = []
    for st in engine.state.all_checks():
        limit = engine.spec(st.check_id).params.get("stale_after", STALE_AFTER)
        if st.last_seen_at and now - st.last_seen_at > limit:
            stale.append(st.check_id)
        if st.severity == Severity.CRITICAL:
            crit += 1
        elif st.severity == Severity.WARNING:
            warn += 1
        else:
            ok += 1
    return crit, warn, ok, stale


def open_problems(engine, now: datetime) -> list[str]:
    lines = []
    incs = sorted(engine.state.open_incidents(), key=lambda i: (-int(i.severity), i.opened_at))
    for i in incs:
        s = engine.spec(i.check_id)
        under = f" (из-за: {engine.spec(i.suppressed_by).title})" if i.suppressed_by else ""
        muted = engine.state.muted_until(i.check_id)
        mute = " 🔕" if muted and muted > now else ""
        lines.append(f"{texts.ICON[i.severity.name]} {s.kind_label}: {s.title} — {i.summary}, "
                     f"{texts.duration(now - i.opened_at)}{under}{mute}")
    return lines


def payments_block(engine, now: datetime, horizon: int = PAYMENT_HORIZON_DAYS) -> list[str]:
    today = now.astimezone(texts.TBILISI).date()
    lines = []
    for p in sorted(engine.payments, key=lambda x: engine.effective_due(x)):
        due = engine.effective_due(p)
        left = (due - today).days
        if left > horizon:
            continue
        icon = "🔴" if left < 0 else "🟡"
        when = f"просрочено {texts.days_word(-left)}" if left < 0 else "сегодня" if left == 0 else f"через {texts.days_word(left)}"
        lines.append(f"{icon} {p.title} — до {due.strftime('%d.%m.%Y')} ({when})")
    return lines


def daily_report(engine, now: datetime) -> str:
    crit, warn, ok, stale = _counts(engine, now)
    head = "🔴" if crit else "🟠" if warn else "🟢"
    lines = [f"📋 ЕЖЕДНЕВНАЯ СВОДКА — {texts.tbilisi(now)}", "",
             f"{head} Критических: {crit} · предупреждений: {warn} · в норме: {ok}"]
    problems = open_problems(engine, now)
    if problems:
        lines += ["", "Открытые проблемы:"] + problems
    day_ago = now - timedelta(hours=24)
    closed = [i for i in engine.state.incidents_since(day_ago) if i.closed_at and i.closed_at >= day_ago]
    opened = [i for i in engine.state.incidents_since(day_ago) if i.opened_at >= day_ago]
    if opened or closed:
        lines += ["", f"За сутки: новых сбоев {len(opened)}, устранено {len(closed)}"]
        for i in closed[:10]:
            lines.append(f"🟢 {engine.spec(i.check_id).title} — сбой длился {texts.duration(i.closed_at - i.opened_at)}")
    sources = []
    for st in engine.state.all_checks():
        spec = engine.spec(st.check_id)
        if spec.kind == "source":
            sources.append(f"{texts.ICON.get(st.severity.name, '🟢') if st.severity else '🟢'} {spec.title}: {st.summary}")
    if sources:
        lines += ["", "Поступление данных:"] + sorted(sources)
    pay = payments_block(engine, now)
    if pay:
        lines += ["", f"Оплаты на {PAYMENT_HORIZON_DAYS} дней:"] + pay
    if stale:
        lines += ["", f"⚠️ Давно не обновлялись ({len(stale)}): " + ", ".join(stale[:8])]
    pending = engine.state.pending_outbox()
    lines += ["", f"Мониторинг работает. Неотправленных сообщений: {pending}. Команды: /status /payments /help"]
    return "\n".join(lines)


def status_text(engine, now: datetime) -> str:
    crit, warn, ok, _ = _counts(engine, now)
    problems = open_problems(engine, now)
    lines = [f"Состояние на {texts.tbilisi(now)}", f"🔴 {crit} · 🟠 {warn} · 🟢 {ok}"]
    lines += ([""] + problems) if problems else ["", "Открытых проблем нет."]
    return "\n".join(lines)


def payments_text(engine, now: datetime) -> str:
    lines = ["Сроки оплаты:"]
    lines += payments_block(engine, now, horizon=10_000) or ["(не настроены)"]
    lines += ["", "Отметить оплату: /paid <id> [ГГГГ-ММ-ДД]", "id: " + ", ".join(p.id for p in engine.payments)]
    return "\n".join(lines)
