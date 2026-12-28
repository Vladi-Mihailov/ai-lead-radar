"""End-to-end: the 24–27.12.2026 REDNET outage replayed through the real Monitor loop with a fake clock."""

from __future__ import annotations

import ipaddress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from infra_monitor.collect import HostCfg
from infra_monitor.config import load
from infra_monitor.model import Result, Severity
from infra_monitor.runner import Monitor

from .conftest import Clock

CONFIG = """
[monitor]
state_db = "{db}"
tick = "1m"
daily_report = "09:00"

[telegram]
token_env = "NO_SUCH_ENV"
chat_id = 1

[[check]]
id = "net.monitor"
type = "internet"
title = "Интернет сервера мониторинга"
kind = "network"

[[check]]
id = "server.ge"
type = "tcp"
title = "REDNET Georgia"
kind = "server"
host = "203.0.113.10"
port = 22
depends_on = ["net.monitor"]
affects = ["ProtocolGEbot", "KGM", "SS.ge"]

[[check]]
id = "server.de"
type = "tcp"
title = "DE prod (Hetzner)"
kind = "server"
host = "203.0.113.20"
port = 22
depends_on = ["net.monitor"]

[[check]]
id = "tls.osagogo24"
type = "tls"
title = "osagogo24.ru"
kind = "cert"
host = "osagogo24.ru"
every = "6h"
fail_threshold = 1
recover_threshold = 1

[[host]]
id = "ge"
title = "REDNET Georgia"
address = "203.0.113.10"
every = "2m"

[[payment]]
id = "rednet"
title = "REDNET Georgia"
due = 2027-01-25
"""


class World:
    """Fake network: what each check sees at a given moment."""

    def __init__(self, clock):
        self.clock = clock
        self.ge_down = (datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc),
                        datetime(2026, 12, 27, 18, 45, tzinfo=timezone.utc))
        self.collector_stays_down_until = datetime(2026, 12, 27, 18, 52, tzinfo=timezone.utc)

    def ge_is_down(self):
        return self.ge_down[0] <= self.clock() < self.ge_down[1]

    def check(self, c, now):
        if c.spec.id == "server.ge":
            return Result("server.ge", Severity.CRITICAL if self.ge_is_down() else Severity.OK,
                          "недоступен" if self.ge_is_down() else "доступен")
        if c.type == "tls":
            return Result(c.spec.id, Severity.OK, "ещё 22 дня")
        return Result(c.spec.id, Severity.OK, "доступен")

    def collect(self, h: HostCfg):
        from infra_monitor.model import CheckSpec

        if self.ge_is_down():
            return [Result("probe.ge", Severity.CRITICAL, "зонд не отвечает")], []
        specs = [CheckSpec("ge.unit.georgia-collector", "police.ge коллектор", depends_on=["probe.ge"]),
                 CheckSpec("ge.timer.backup-in", "Приём резервных копий", kind="backup", depends_on=["probe.ge"])]
        # after the reboot the collector needs a few more minutes than the host
        collector_ok = not (self.ge_down[1] <= self.clock() < self.collector_stays_down_until)
        return ([Result("probe.ge", Severity.OK, "ответил"),
                 Result("ge.unit.georgia-collector", Severity.OK if collector_ok else Severity.CRITICAL,
                        "работает" if collector_ok else "остановлен"),
                 Result("ge.timer.backup-in", Severity.OK, "успешно")], specs)


def test_rednet_outage_replay(tmp_path: Path):
    cfg_path = tmp_path / "monitor.toml"
    cfg_path.write_text(CONFIG.format(db=(tmp_path / "state.db").as_posix()), encoding="utf-8")
    cfg = load(cfg_path, env={})
    clock = Clock(datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc))
    world = World(clock)
    mon = Monitor(cfg, clock=clock, check_runner=world.check, host_collector=world.collect)
    messages: list[tuple[datetime, str]] = []
    end = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)
    while clock() < end:
        for text in mon.tick():
            messages.append((clock(), text))
        clock.advance(minutes=1)

    heads = [(t.strftime("%d.%m %H:%M"), m.splitlines()[0]) for t, m in messages]
    first = [m for t, m in messages if m.splitlines()[0] == "🔴 КРИТИЧЕСКАЯ ОШИБКА"]
    reminders = [m for t, m in messages if "НЕ УСТРАНЕНО" in m.splitlines()[0]]
    recovered = [m for t, m in messages if m.startswith("🟢 ВОССТАНОВЛЕНО")]
    reports = [t for t, m in messages if m.startswith("📋 ЕЖЕДНЕВНАЯ СВОДКА")]

    # 1) the outage is reported within 2 minutes, once, with the affected services
    assert first, heads
    t_first = next(t for t, m in messages if m is first[0])
    assert t_first - world.ge_down[0] <= timedelta(minutes=2), heads
    assert "Сервер: REDNET Georgia" in first[0] and "SS.ge" in first[0]
    # the probe on the dead server fails too, but is suppressed under the server: never a separate alert
    assert not any("Мониторинг: Зонд на сервере REDNET Georgia" in m for _, m in messages
                   if not m.startswith("📋")), heads
    # 2) about 2.9 days down: +1h, +3h, +6h, +12h, then every 12 h -> 8 reminders, not hundreds
    assert 6 <= len(reminders) <= 9, heads
    # 3) recovery of the server, then the collector that came up 15 minutes later is reported on its own
    assert any("Сервер: REDNET Georgia" in m for m in recovered), heads
    assert not any(m.splitlines()[0] == "🔴 КРИТИЧЕСКАЯ ОШИБКА" and "Сервис: police.ge коллектор" in m
                   for _, m in messages), "collector came back inside the grace period: no separate alert"
    # 4) daily reports at 09:00 Tbilisi = 05:00 UTC on 25, 26, 27.12
    assert [t.strftime("%d.%m %H:%M") for t in reports] == ["25.12 05:00", "26.12 05:00", "27.12 05:00"]
    # 5) in total: a handful of messages for a 3-day outage
    assert len(messages) <= 16, heads


def test_config_example_loads():
    path = Path(__file__).resolve().parents[2] / "deploy" / "infra-monitor" / "monitor.example.toml"
    cfg = load(path, env={"INFRA_MONITOR_BOT_TOKEN": "x"})
    ids = {c.spec.id for c in cfg.checks}
    assert {"net.monitor", "server.de", "server.ge"} <= ids
    rednet = next(p for p in cfg.payments if p.id == "rednet")
    assert rednet.due == date(2027, 1, 25)
    assert rednet.stages == (7, 3, 1)
    assert [h.id for h in cfg.hosts] == ["de", "ge", "tr"]
    assert {"probe.de", "probe.ge", "probe.tr"} <= set(cfg.specs)
    for c in cfg.checks:
        for dep in c.spec.depends_on:
            assert dep in cfg.specs, f"{c.spec.id} depends on unknown {dep}"


def test_probe_examples_parse():
    import tomllib

    for name in ("probe.de.example.toml", "probe.ge.example.toml", "probe.tr.example.toml"):
        path = Path(__file__).resolve().parents[2] / "deploy" / "infra-monitor" / name
        with open(path, "rb") as fh:
            cfg = tomllib.load(fh)
        assert cfg["host"] in ("de", "ge", "tr")
        # the probe prefixes ids by section (de.unit.x, de.bot.x), so uniqueness is per section prefix
        prefixes = {"unit": "unit", "timer": "timer", "container": "container", "freshness": "fresh",
                    "metric": "metric", "journal_errors": "errors", "telegram_bot": "bot", "openai_model": "api",
                    "wireguard": "net", "resolve": "dns", "tcp": "tcp"}
        ids = [f"{cfg['host']}.{prefix}.{x['id']}" for section, prefix in prefixes.items()
               for x in cfg.get(section, [])]
        assert len(ids) == len(set(ids)), f"duplicate ids in {name}"
        for r in cfg.get("resolve", []):
            assert all(ipaddress.ip_address(x) for x in r.get("compare_with", []))
        for t in cfg.get("tcp", []):
            assert 0 < int(t["port"]) < 65536 and t["host"]


def test_payment_stages_from_config(tmp_path: Path):
    base = ("[monitor]\nstate_db = 'x.db'\n[telegram]\nchat_id = 1\n"
            "[[payment]]\nid = 'netlen'\ntitle = 'Netlen'\ndue = 2027-01-28\n")
    path = tmp_path / "m.toml"
    path.write_text(base, encoding="utf-8")
    assert load(path, env={}).payments[0].stages == (7, 3, 1)  # default
    path.write_text(base + "stages = [1, 14, 7, 7, 0]\n", encoding="utf-8")
    assert load(path, env={}).payments[0].stages == (14, 7, 1, 0)
    path.write_text(base + "stages = []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="stages"):
        load(path, env={})
    path.write_text(base + "stages = [7, -1]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="stages"):
        load(path, env={})
    path.write_text(base + "stages = [7, true]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="stages"):
        load(path, env={})


@pytest.mark.parametrize("chat, expected", [("0", ""), ("''", ""), ("123456", "123456"), ("'-100500'", "-100500")])
def test_chat_id_placeholder_counts_as_not_set(tmp_path: Path, chat, expected):
    path = tmp_path / "m.toml"
    path.write_text(f"[monitor]\nstate_db = 'x.db'\n[telegram]\nchat_id = {chat}\n", encoding="utf-8")
    assert load(path, env={}).admin_chat_id == expected
