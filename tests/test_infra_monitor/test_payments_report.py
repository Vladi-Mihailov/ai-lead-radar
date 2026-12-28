from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from infra_monitor import commands

from .conftest import crit


def at_tbilisi(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh - 4, mm, tzinfo=timezone.utc)


def _reminder_days(engine, sent):
    seen = []
    day = date(2027, 1, 1)
    while day <= date(2027, 1, 28):
        for hh in (8, 10, 15, 22):  # 08:00 and 22:00 Tbilisi are outside the sending window
            now = datetime(day.year, day.month, day.day, hh - 4, tzinfo=timezone.utc)
            before = len(sent)
            engine.payments_tick(now)
            for msg in sent[before:]:
                seen.append((day.isoformat(), hh, msg.splitlines()[0]))
        day += timedelta(days=1)
    return seen


def test_payment_reminders_default_7_3_1_due_day_then_overdue_daily(engine, sent):
    seen = _reminder_days(engine, sent)
    assert [s[0] for s in seen] == ["2027-01-18", "2027-01-22", "2027-01-24", "2027-01-25",
                                    "2027-01-26", "2027-01-27", "2027-01-28"], seen
    assert all(s[1] == 10 for s in seen)  # first slot inside 09:00–21:00 Tbilisi
    assert seen[0][2] == "🟡 ПРИБЛИЖАЕТСЯ СРОК ОПЛАТЫ"
    assert seen[3][2] == "🟡 СЕГОДНЯ ПОСЛЕДНИЙ ДЕНЬ ОПЛАТЫ"  # due day: not silent after the 1-day notice
    assert seen[4][2] == "🔴 СРОК ОПЛАТЫ ИСТЁК"
    assert "Осталось: 7 дней" in sent[0] and "Осталось: 3 дня" in sent[1] and "Осталось: 1 день" in sent[2]


def test_due_day_is_announced_even_without_stage_0(engine, sent):
    engine.payments[0].stages = (14, 7)
    seen = _reminder_days(engine, sent)
    assert [s[0] for s in seen][:3] == ["2027-01-11", "2027-01-18", "2027-01-25"], seen
    assert seen[2][2] == "🟡 СЕГОДНЯ ПОСЛЕДНИЙ ДЕНЬ ОПЛАТЫ"


def test_payment_reminders_custom_stages_14_7_3_1_0(engine, sent):
    engine.payments[0].stages = (14, 7, 3, 1, 0)
    seen = _reminder_days(engine, sent)
    assert [s[0] for s in seen] == ["2027-01-11", "2027-01-18", "2027-01-22", "2027-01-24", "2027-01-25",
                                    "2027-01-26", "2027-01-27", "2027-01-28"], seen
    assert seen[4][2] == "🟡 СЕГОДНЯ ПОСЛЕДНИЙ ДЕНЬ ОПЛАТЫ"


def test_two_servers_get_independent_reminders(engine, sent):
    from infra_monitor.model import PaymentItem

    engine.payments.append(PaymentItem("netlen", "Netlen Cloud-2 (tr-fines-vps)", date(2027, 1, 22),
                                       amount="$5.49", where="netlen.com.tr → Müşteri Paneli"))
    engine.payments_tick(at_tbilisi(2027, 1, 18, 10))   # REDNET 7 days left, Netlen 4 days -> its 7-day stage
    assert len(sent) == 2
    assert any("REDNET" in m and "Осталось: 7 дней" in m for m in sent)
    assert any("Netlen" in m and "Осталось: 4 дня" in m and "/paid netlen 2027-02-22" in m for m in sent)
    engine.payments_tick(at_tbilisi(2027, 1, 18, 15))   # same day: nothing new
    assert len(sent) == 2


def test_payment_message_content(engine, sent):
    engine.payments_tick(at_tbilisi(2027, 1, 11, 9, 30))
    assert sent == []  # 14 days left: not a default stage
    engine.payments_tick(at_tbilisi(2027, 1, 18, 9, 30))
    msg = sent[0]
    assert "Услуга: REDNET Georgia" in msg
    assert "Оплачено до: 25.01.2027" in msg
    assert "Осталось: 7 дней" in msg
    assert "/paid rednet 2027-02-25" in msg


def test_monitor_started_late_sends_the_nearest_stage_once(engine, sent):
    engine.payments_tick(at_tbilisi(2027, 1, 20, 12))  # 5 days left: the 7-day notice was never sent
    engine.payments_tick(at_tbilisi(2027, 1, 20, 18))
    engine.payments_tick(at_tbilisi(2027, 1, 21, 12))
    assert len(sent) == 1 and "Осталось: 5 дней" in sent[0]


def test_paid_command_moves_due_date_and_stops_reminders(engine, sent):
    now = at_tbilisi(2027, 1, 24, 12)
    engine.payments_tick(now)
    assert len(sent) == 1
    answer = commands.handle(engine, "/paid rednet", now)
    assert "оплачено до 25.02.2027" in answer
    assert "Напоминания начнутся за 7 дней" in answer  # follows the item's stages, not a fixed 14
    engine.payments_tick(at_tbilisi(2027, 1, 25, 12))
    engine.payments_tick(at_tbilisi(2027, 1, 26, 12))
    assert len(sent) == 1  # no "last day"/"overdue" after the payment was recorded
    engine.payments_tick(at_tbilisi(2027, 2, 18, 12))
    assert len(sent) == 2 and "Оплачено до: 25.02.2027" in sent[-1]


def test_paid_command_validation(engine):
    now = at_tbilisi(2027, 1, 10, 12)
    assert "Неизвестный id" in commands.handle(engine, "/paid nope", now)
    assert "ГГГГ-ММ-ДД" in commands.handle(engine, "/paid rednet 25.02.2027", now)
    assert "в будущем" in commands.handle(engine, "/paid rednet 2027-01-01", now)
    assert "25.03.2027" in commands.handle(engine, "/paid rednet 2027-03-25", now)


def test_daily_report_once_per_day_at_0900_tbilisi(engine, clock, sent):
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 28, 8, 59)) is None
    text = engine.daily_report_tick(at_tbilisi(2026, 12, 28, 9, 0))
    assert text and text.startswith("📋 ЕЖЕДНЕВНАЯ СВОДКА — 28.12.2026 09:00 Тбилиси")
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 28, 15, 0)) is None
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 29, 9, 1)) is not None
    assert len(sent) == 2
    # started late in the evening: no report until the next morning
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 30, 23, 0)) is None
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 30, 12, 30)) is None
    assert engine.daily_report_tick(at_tbilisi(2026, 12, 30, 11, 59)) is not None


def test_daily_report_lists_open_problems_and_payments(engine, sent):
    t = at_tbilisi(2027, 1, 1, 8)
    for i in range(2):
        engine.process([crit("server.ge")], t + timedelta(minutes=i))
    text = engine.daily_report_tick(at_tbilisi(2027, 1, 1, 9))
    assert "Открытые проблемы:" in text and "Сервер: REDNET Georgia — недоступен" in text
    assert "REDNET Georgia — до 25.01.2027 (через 24 дня)" in text


def test_status_and_mute_commands(engine, clock, sent):
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([crit("ge.unit.kgm-relay", "остановлен")], clock())
    status = commands.handle(engine, "/status", clock())
    assert "KGM relay — остановлен" in status
    assert "🔕" in commands.handle(engine, "/mute ge.unit 2", clock())
    sent.clear()
    clock.advance(hours=1, minutes=5)
    engine.process([crit("ge.unit.kgm-relay", "остановлен")], clock())
    assert sent == []  # muted: no reminder
    assert "🔕" in commands.handle(engine, "/status", clock())
    commands.handle(engine, "/unmute ge.unit", clock())
    clock.advance(minutes=1)
    engine.process([crit("ge.unit.kgm-relay", "остановлен")], clock())
    assert len(sent) == 1 and "НЕ УСТРАНЕНО" in sent[0]
