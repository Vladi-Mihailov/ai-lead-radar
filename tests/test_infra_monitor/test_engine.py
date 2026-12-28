from __future__ import annotations

from datetime import timedelta

from infra_monitor.engine import FLAP_MUTE_AFTER, add_months
from infra_monitor.model import Severity

from .conftest import crit, ok, warn

GE_UP = ["net.monitor", "server.ge", "probe.ge", "ge.unit.georgia-collector", "ge.unit.kgm-relay"]


def all_ok(engine, clock, ids=GE_UP):
    return engine.process([ok(i) for i in ids], clock())


def ge_down(engine, clock):
    return engine.process([ok("net.monitor"), crit("server.ge"), crit("probe.ge", "зонд не отвечает"),
                           crit("ge.unit.georgia-collector"), crit("ge.unit.kgm-relay")], clock())


def test_single_failure_is_not_reported(engine, clock, sent):
    all_ok(engine, clock)
    clock.advance(minutes=1)
    ge_down(engine, clock)
    assert sent == []  # fail_threshold = 2: one bad sample is noise


def test_server_down_one_message_in_the_requested_format(engine, clock, sent):
    all_ok(engine, clock)
    clock.advance(minutes=1)
    ge_down(engine, clock)
    clock.advance(minutes=1)
    ge_down(engine, clock)
    assert len(sent) == 1, sent  # children are folded into the server message, no flood
    msg = sent[0]
    assert msg.startswith("🔴 КРИТИЧЕСКАЯ ОШИБКА")
    assert "Сервер: REDNET Georgia" in msg
    assert "Статус: недоступен" in msg
    assert "Продолжительность: 1 минута" in msg  # counted from the first failed sample
    assert "Затронутые сервисы:" in msg
    for name in ("ProtocolGEbot", "KGM", "SS.ge", "police.ge коллектор", "KGM relay"):
        assert name in msg
    assert "Последняя успешная проверка:\n24.12.2026 23:50 Тбилиси" in msg


def test_recovery_message_and_children_recover_silently(engine, clock, sent):
    all_ok(engine, clock)
    for _ in range(3):
        clock.advance(minutes=1)
        ge_down(engine, clock)
    sent.clear()
    clock.advance(minutes=1)
    all_ok(engine, clock)
    assert sent == []  # recover_threshold = 2
    clock.advance(minutes=1)
    all_ok(engine, clock)
    assert len(sent) == 1
    msg = sent[0]
    assert msg.startswith("🟢 ВОССТАНОВЛЕНО")
    assert "Сервер: REDNET Georgia" in msg
    assert "Длительность сбоя: 4 минуты" in msg
    assert "Также восстановлены:" in msg and "police.ge коллектор" in msg
    assert engine.state.open_incidents() == []


def test_child_still_down_after_parent_recovers_gets_grace_then_alert(engine, clock, sent):
    all_ok(engine, clock)
    for _ in range(2):
        clock.advance(minutes=1)
        ge_down(engine, clock)
    sent.clear()
    # server and probe come back, the collector does not start
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([ok("net.monitor"), ok("server.ge"), ok("probe.ge"), crit("ge.unit.georgia-collector"),
                        ok("ge.unit.kgm-relay")], clock())
    assert len(sent) == 1 and sent[0].startswith("🟢 ВОССТАНОВЛЕНО")
    assert "police.ge коллектор" not in sent[0]  # it did not recover
    sent.clear()
    clock.advance(minutes=5)
    engine.process([crit("ge.unit.georgia-collector")], clock())
    assert sent == []  # inside RELEASE_GRACE
    clock.advance(minutes=6)
    engine.process([crit("ge.unit.georgia-collector")], clock())
    assert len(sent) == 1
    assert "Сервис: police.ge коллектор" in sent[0] and sent[0].startswith("🔴")


def test_child_failure_alone_is_reported_with_its_own_kind(engine, clock, sent):
    all_ok(engine, clock)
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([ok("server.ge"), ok("probe.ge"), crit("ge.unit.kgm-relay", "остановлен")], clock())
    assert len(sent) == 1
    assert "Сервис: KGM relay" in sent[0] and "Статус: остановлен" in sent[0]


def test_critical_reminders_follow_backoff_without_spam(engine, clock, sent):
    all_ok(engine, clock)
    for _ in range(2):
        clock.advance(minutes=1)
        ge_down(engine, clock)
    assert len(sent) == 1
    times = []
    for minute in range(1, 26 * 60):
        clock.advance(minutes=1)
        before = len(sent)
        ge_down(engine, clock)
        if len(sent) > before:
            times.append(minute)
            assert "НЕ УСТРАНЕНО" in sent[-1]
    # +1h, +3h, +6h, +12h, +24h after the first message
    assert times == [60, 180, 360, 720, 1440], times


def test_warning_reminders_are_rarer(engine, clock, sent):
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([warn("de.timer.rent-backup", "последний запуск завершился ошибкой")], clock())
    assert len(sent) == 1 and sent[0].startswith("🟠 ЧАСТИЧНАЯ ДЕГРАДАЦИЯ")
    times = []
    for minute in range(1, 49 * 60, 5):
        clock.advance(minutes=5)
        before = len(sent)
        engine.process([warn("de.timer.rent-backup", "последний запуск завершился ошибкой")], clock())
        if len(sent) > before:
            times.append(minute + 4)
    assert times == [360, 1440, 2880], times  # +6h, +24h, +48h


def test_escalation_and_downgrade(engine, clock, sent):
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([warn("ge.unit.kgm-relay", "перезапускался")], clock())
    clock.advance(minutes=1)
    engine.process([crit("ge.unit.kgm-relay", "остановлен")], clock())
    assert sent[-1].startswith("🔴 КРИТИЧЕСКАЯ ОШИБКА") and "остановлен" in sent[-1]
    clock.advance(minutes=1)
    engine.process([warn("ge.unit.kgm-relay", "перезапускался")], clock())
    assert sent[-1].startswith("🟠 ЧАСТИЧНО ВОССТАНОВЛЕНО")
    assert len(sent) == 3


def test_flapping_is_merged_and_then_muted(engine, clock, sent):
    def cycle(result):
        for _ in range(2):
            clock.advance(minutes=1)
            engine.process([result], clock())

    for _ in range(FLAP_MUTE_AFTER + 1):
        cycle(crit("ge.unit.kgm-relay", "остановлен"))
        cycle(ok("ge.unit.kgm-relay"))
    incidents = engine.state.incidents_since(clock.now - timedelta(days=1))
    assert len(incidents) == 1  # the same incident is reopened, not a new one each time
    assert any("НЕСТАБИЛЬНАЯ РАБОТА" in m for m in sent)
    assert any("ПОВТОРНО" in m for m in sent)
    after_mute = sent[[i for i, m in enumerate(sent) if "НЕСТАБИЛЬНАЯ" in m][0] + 1:]
    assert not any(m.startswith("🔴") for m in after_mute)


def test_many_unrelated_failures_are_batched(engine, clock, sent):
    from infra_monitor.model import CheckSpec

    for i in range(7):
        engine.specs[f"x.{i}"] = CheckSpec(f"x.{i}", f"Сервис {i}")
    for _ in range(2):
        clock.advance(minutes=1)
        engine.process([crit(f"x.{i}") for i in range(7)], clock())
    assert len(sent) == 1 and sent[0].startswith("🔴 МНОЖЕСТВЕННЫЕ СБОИ: 7")


def test_monitor_without_internet_suppresses_everything(engine, clock, sent):
    for _ in range(3):
        clock.advance(minutes=1)
        engine.process([crit("net.monitor", "у сервера мониторинга нет интернета"), crit("server.ge"),
                        crit("server.de")], clock())
    assert len(sent) == 1
    assert "Сеть: Интернет сервера мониторинга" in sent[0]
    assert "REDNET Georgia" in sent[0] and "DE prod" in sent[0]  # listed as affected, not separate alerts


def test_cert_expiry_alert(engine, clock, sent):
    engine.process([warn("tls.osagogo24", "истекает через 15 дней")], clock())
    assert len(sent) == 1 and "SSL-сертификат: osagogo24.ru" in sent[0] and sent[0].startswith("🟠")
    clock.advance(days=9)
    engine.process([crit("tls.osagogo24", "истекает через 6 дней")], clock())
    assert sent[-1].startswith("🔴") and "истекает через 6 дней" in sent[-1]


def test_add_months():
    from datetime import date

    assert add_months(date(2027, 1, 25), 1) == date(2027, 2, 25)
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2026, 12, 18), 12) == date(2027, 12, 18)


def test_severity_ok_does_not_open(engine, clock, sent):
    for _ in range(5):
        clock.advance(minutes=1)
        all_ok(engine, clock)
    assert sent == [] and engine.state.open_incidents() == []
    assert engine.state.get_check("server.ge").severity == Severity.OK


def test_child_announced_before_parent_gets_its_own_recovery(engine, clock, sent):
    for _ in range(2):  # the relay fails alone first and is announced
        clock.advance(minutes=1)
        engine.process([ok("server.ge"), ok("probe.ge"), crit("ge.unit.kgm-relay", "остановлен")], clock())
    assert len(sent) == 1
    for _ in range(2):  # then the whole server goes down: the relay is folded under it
        clock.advance(minutes=1)
        ge_down(engine, clock)
    for _ in range(2):  # the server recovers, the relay is still down
        clock.advance(minutes=1)
        engine.process([ok("net.monitor"), ok("server.ge"), ok("probe.ge"), ok("ge.unit.georgia-collector"),
                        crit("ge.unit.kgm-relay", "остановлен")], clock())
    sent.clear()
    for _ in range(2):  # the relay comes back later
        clock.advance(minutes=1)
        engine.process([ok("ge.unit.kgm-relay")], clock())
    assert len(sent) == 1 and sent[0].startswith("🟢 ВОССТАНОВЛЕНО") and "Сервис: KGM relay" in sent[0]
