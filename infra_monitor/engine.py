"""Incident engine: debounce, dependency suppression, re-notification, flapping, payments, daily report.

The engine is pure with respect to time and I/O: every entry point takes `now`, and messages go through the
`send` callable (the Telegram outbox in production, a list in tests). Collectors (TCP/TLS/SSH probe...) live
elsewhere and only produce `Result` objects.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta

from . import texts
from .model import CheckSpec, Incident, PaymentItem, Result, Severity
from .state import State

log = logging.getLogger(__name__)

H = timedelta(hours=1)
# Reminder gaps after the first message, per severity; the last gap repeats.
DEFAULT_RENOTIFY = {
    Severity.CRITICAL: [1 * H, 2 * H, 3 * H, 6 * H, 12 * H],   # +1h, +3h, +6h, +12h, then every 12h
    Severity.WARNING: [6 * H, 18 * H, 24 * H],                  # +6h, +24h, then daily
}
FLAP_WINDOW = timedelta(minutes=15)
# After a parent (e.g. a server) recovers, its children get this long to recover before being reported
# on their own (services start a little later than the host answers).
RELEASE_GRACE = timedelta(minutes=10)
FLAP_MUTE_AFTER = 3          # reopenings inside FLAP_WINDOW before the check is muted
FLAP_MUTE_FOR = timedelta(hours=1)
MAX_SEPARATE_MESSAGES = 4    # more new incidents in one cycle -> one combined message
DEFAULT_PAYMENT_STAGES = (7, 3, 1)  # owner 28.12: reminders 7, 3 and 1 day before; per item: `stages`
PAYMENT_WINDOW = (time(9, 0), time(21, 0))  # Tbilisi local time when payment reminders may be sent
DAILY_REPORT_LATE = timedelta(hours=3)  # a monitor started after 12:00 skips that day's report


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    raise ValueError(d)


class Engine:
    def __init__(self, *, specs: dict[str, CheckSpec], state: State, send: Callable[[str], None],
                 payments: list[PaymentItem] | None = None, daily_report_at: time = time(9, 0),
                 report_builder: Callable[["Engine", datetime], str] | None = None,
                 dynamic_defaults: Callable[[str], CheckSpec] | None = None):
        self.specs = specs
        self.state = state
        self._send = send
        self.payments = payments or []
        self.daily_report_at = daily_report_at
        self._report_builder = report_builder
        self._dynamic_defaults = dynamic_defaults

    # ------------------------------------------------------------------ specs
    def spec(self, check_id: str) -> CheckSpec:
        s = self.specs.get(check_id)
        if s is None:
            s = self._dynamic_defaults(check_id) if self._dynamic_defaults else CheckSpec(check_id, check_id)
            self.specs[check_id] = s
        return s

    def _ancestors(self, check_id: str) -> list[str]:
        seen, order, stack = set(), [], list(self.spec(check_id).depends_on)
        while stack:
            cid = stack.pop(0)
            if cid in seen:
                continue
            seen.add(cid)
            order.append(cid)
            stack.extend(self.spec(cid).depends_on)
        return order

    # --------------------------------------------------------------- results
    def process(self, results: list[Result], now: datetime) -> list[str]:
        """Apply one cycle of results; returns the messages sent in this call."""
        sent: list[str] = []
        recovered: list[Incident] = []
        changed: list[tuple[Incident, str]] = []  # (incident, "escalated" | "downgraded")
        for r in results:
            spec = self.spec(r.check_id)
            st = self.state.get_check(r.check_id)
            st.last_seen_at = now
            st.summary, st.detail = r.summary, r.detail
            inc = self.state.open_incident(r.check_id)
            if r.severity == Severity.OK:
                st.consecutive_ok += 1
                st.consecutive_fail = 0
                st.fail_since = None
                st.last_ok_at = now
                st.severity = Severity.OK
                if inc and st.consecutive_ok >= spec.recover_threshold:
                    inc.closed_at = now
                    self.state.save_incident(inc)
                    recovered.append(inc)
            else:
                if st.consecutive_fail == 0:
                    st.fail_since = now
                st.consecutive_fail += 1
                st.consecutive_ok = 0
                st.severity = r.severity
                if inc is None and st.consecutive_fail >= spec.fail_threshold:
                    self._open(r, st.fail_since or now, now)
                elif inc is not None:
                    if r.severity != inc.severity and inc.notified:
                        changed.append((inc, "escalated" if r.severity > inc.severity else "downgraded"))
                    inc.severity, inc.summary = r.severity, r.summary
                    self.state.save_incident(inc)
            self.state.put_check(st)

        self._recompute_suppression(now)
        sent += self._notify_recovered(recovered, now)
        sent += self._notify_changes(changed, now)
        sent += self._notify_new(now)
        sent += self._notify_reminders(now)
        return sent

    def _open(self, r: Result, fail_since: datetime, now: datetime) -> None:
        last = self.state.last_closed(r.check_id)
        if last and last.closed_at and now - last.closed_at <= FLAP_WINDOW:
            # Flapping: reopen the same incident, keep its start time.
            last.closed_at = None
            last.flaps += 1
            last.severity, last.summary = r.severity, r.summary
            last.notified = False
            self.state.save_incident(last)
            if last.flaps >= FLAP_MUTE_AFTER:
                self.state.mute(r.check_id, now + FLAP_MUTE_FOR)
                self._emit(f"🟠 НЕСТАБИЛЬНАЯ РАБОТА\n\n{self.spec(r.check_id).kind_label}: "
                           f"{self.spec(r.check_id).title}\nСбой повторился {last.flaps} раз(а) за короткое время.\n"
                           f"Уведомления по нему приостановлены на 1 ч (виден в сводке и /status).", now)
            return
        self.state.create_incident(Incident(0, r.check_id, r.severity, r.summary, fail_since))

    def _recompute_suppression(self, now: datetime) -> None:
        open_inc = {i.check_id: i for i in self.state.open_incidents()}
        for inc in open_inc.values():
            parent = None
            for anc in self._ancestors(inc.check_id):
                a = open_inc.get(anc)
                if a is not None and a.severity == Severity.CRITICAL:
                    parent = anc  # keep walking: report under the top-most failing ancestor
            if parent is None and not inc.notified:
                # A parent that has just recovered: give the child time to come back before reporting it.
                for anc in self._ancestors(inc.check_id):
                    closed = self.state.last_closed(anc)
                    if (closed and closed.closed_at and closed.severity == Severity.CRITICAL
                            and now - closed.closed_at < RELEASE_GRACE):
                        parent = anc
                        break
            if parent != inc.suppressed_by:
                inc.suppressed_by = parent
                self.state.save_incident(inc)

    def _muted(self, check_id: str, now: datetime) -> bool:
        until = self.state.muted_until(check_id)
        return until is not None and now < until

    def _affected(self, inc: Incident) -> list[str]:
        spec = self.spec(inc.check_id)
        names = list(spec.affects)
        for child in self.state.open_incidents():
            if child.suppressed_by == inc.check_id:
                cs = self.spec(child.check_id)
                label = f"{cs.title} — {child.summary}" if child.summary else cs.title
                if cs.title not in names:
                    names.append(label)
        return names

    def _incident_text(self, inc: Incident, now: datetime, *, reminder: int = 0, repeat: bool = False) -> str:
        spec = self.spec(inc.check_id)
        st = self.state.get_check(inc.check_id)
        return texts.incident_message(
            severity=inc.severity.name, kind_label=spec.kind_label, title=spec.title, summary=inc.summary,
            opened_at=inc.opened_at, now=now, last_ok_at=st.last_ok_at, affected=self._affected(inc),
            detail=st.detail, reminder=reminder, repeat=repeat)

    def _notify_new(self, now: datetime) -> list[str]:
        pending = [i for i in self.state.open_incidents()
                   if not i.notified and i.suppressed_by is None and not self._muted(i.check_id, now)]
        if not pending:
            return []
        pending.sort(key=lambda i: (-int(i.severity), i.opened_at))
        if len(pending) > MAX_SEPARATE_MESSAGES:
            lines = [f"🔴 МНОЖЕСТВЕННЫЕ СБОИ: {len(pending)}", ""]
            for i in pending:
                s = self.spec(i.check_id)
                lines.append(f"{texts.ICON[i.severity.name]} {s.kind_label}: {s.title} — {i.summary} "
                             f"({texts.duration(now - i.opened_at)})")
            lines += ["", "Подробности: /status"]
            texts_out = ["\n".join(lines)]
        else:
            texts_out = [self._incident_text(i, now, repeat=i.flaps > 0) for i in pending]
        for i in pending:
            i.notified, i.last_notified_at, i.notify_count = True, now, 1
            self.state.save_incident(i)
        return [self._emit(t, now) for t in texts_out]

    def _notify_reminders(self, now: datetime) -> list[str]:
        due: list[Incident] = []
        for i in self.state.open_incidents():
            if not i.notified or i.suppressed_by or self._muted(i.check_id, now) or i.last_notified_at is None:
                continue
            gaps = self.spec(i.check_id).renotify or DEFAULT_RENOTIFY[i.severity]
            gap = gaps[min(i.notify_count - 1, len(gaps) - 1)]
            if now - i.last_notified_at >= gap:
                due.append(i)
        if not due:
            return []
        if len(due) == 1:
            i = due[0]
            out = [self._incident_text(i, now, reminder=i.notify_count)]
        else:
            lines = [f"⏰ НЕ УСТРАНЕНО: {len(due)}", ""]
            for i in sorted(due, key=lambda x: (-int(x.severity), x.opened_at)):
                s = self.spec(i.check_id)
                lines.append(f"{texts.ICON[i.severity.name]} {s.kind_label}: {s.title} — {i.summary}, "
                             f"уже {texts.duration(now - i.opened_at)}")
            out = ["\n".join(lines)]
        for i in due:
            i.last_notified_at, i.notify_count = now, i.notify_count + 1
            self.state.save_incident(i)
        return [self._emit(t, now) for t in out]

    def _notify_changes(self, changed: list[tuple[Incident, str]], now: datetime) -> list[str]:
        out = []
        for inc, how in changed:
            inc = self.state.open_incident(inc.check_id) or inc
            if inc.suppressed_by or self._muted(inc.check_id, now):
                continue
            spec = self.spec(inc.check_id)
            if how == "escalated":
                text = self._incident_text(inc, now)
            else:
                text = texts.downgrade_message(kind_label=spec.kind_label, title=spec.title, summary=inc.summary,
                                               opened_at=inc.opened_at, now=now)
            inc.last_notified_at, inc.notify_count = now, 1
            self.state.save_incident(inc)
            out.append(self._emit(text, now))
        return out

    def _notify_recovered(self, recovered: list[Incident], now: datetime) -> list[str]:
        out = []
        announced = {i.check_id for i in recovered if i.notified and not i.suppressed_by}
        by_parent: dict[str, list[str]] = {}
        for inc in recovered:
            if inc.suppressed_by in announced:
                by_parent.setdefault(inc.suppressed_by, []).append(self.spec(inc.check_id).title)
        for inc in recovered:
            if not inc.notified or inc.suppressed_by in announced:
                continue  # never announced -> silent; or listed in its parent's recovery message
            spec = self.spec(inc.check_id)
            out.append(self._emit(texts.recovered_message(
                kind_label=spec.kind_label, title=spec.title, opened_at=inc.opened_at, now=now,
                was=inc.summary, also_recovered=by_parent.get(inc.check_id, [])), now))
        return out

    def _emit(self, text: str, now: datetime) -> str:
        self._send(text)
        return text

    # -------------------------------------------------------------- payments
    def effective_due(self, item: PaymentItem) -> date:
        override = self.state.payment_override(item.id)
        return max(item.due, override) if override else item.due

    def mark_paid(self, item_id: str, new_due: date | None, now: datetime, by: str = "") -> date:
        item = next(p for p in self.payments if p.id == item_id)
        due = new_due or add_months(self.effective_due(item), item.period_months)
        self.state.set_payment_override(item_id, due, now, by)
        return due

    def payments_tick(self, now: datetime) -> list[str]:
        local = now.astimezone(texts.TBILISI)
        if not (PAYMENT_WINDOW[0] <= local.time() < PAYMENT_WINDOW[1]):
            return []
        today = local.date()
        out = []
        for item in self.payments:
            due = self.effective_due(item)
            left = (due - today).days
            if left < 0:
                stage = f"overdue:{today.isoformat()}"
            elif left == 0:
                stage = "d0"  # the due day itself is always announced, whatever the stages
            else:
                applicable = [s for s in (item.stages or DEFAULT_PAYMENT_STAGES) if left <= s]
                if not applicable:
                    continue
                stage = f"d{min(applicable)}"
            if self.state.payment_notice_sent(item.id, due, stage):
                continue
            text = texts.payment_message(title=item.title, due=due, days_left=left, amount=item.amount,
                                         where=item.where, item_id=item.id,
                                         next_due=add_months(due, item.period_months))
            self.state.mark_payment_notice(item.id, due, stage, now)
            out.append(self._emit(text, now))
        return out

    # ---------------------------------------------------------- daily report
    def daily_report_tick(self, now: datetime) -> str | None:
        local = now.astimezone(texts.TBILISI)
        start = local.replace(hour=self.daily_report_at.hour, minute=self.daily_report_at.minute, second=0,
                              microsecond=0)
        if not start <= local < start + DAILY_REPORT_LATE:
            return None
        key = local.date().isoformat()
        if self.state.get("daily_report_date") == key:
            return None
        text = self._report_builder(self, now) if self._report_builder else "Сводка недоступна"
        self.state.set("daily_report_date", key)
        return self._emit(text, now)
