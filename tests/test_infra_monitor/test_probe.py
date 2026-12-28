"""Host probe: stopped services, stalled background jobs, stale data, bots and the OpenAI model."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from infra_monitor.probe import CRITICAL, OK, WARNING, Probe, human_age, parse_duration, parse_ts

NOW = datetime(2026, 12, 27, 19, 30, tzinfo=timezone.utc).timestamp()
TOKEN = "123456:SECRET-TOKEN-VALUE"


def systemd_ts(hours_ago: float) -> str:
    dt = datetime.fromtimestamp(NOW - hours_ago * 3600, timezone.utc)
    return dt.strftime("Sun %Y-%m-%d %H:%M:%S UTC")


class FakeRunner:
    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, cmd, timeout=20.0, user=None):
        self.calls.append((cmd, user))
        for key, value in self.table.items():
            if key in " ".join(cmd):
                return value
        return 1, ""


def make(cfg, table=None, http=None, tmp_path=None):
    base = {"host": "ge", "title": "REDNET Georgia", "cache_file": str(tmp_path / "cache.json") if tmp_path else "/nonexistent/c"}
    return Probe({**base, **cfg}, now=NOW, runner=FakeRunner(table or {}), http=http)


def by_id(items):
    return {i["id"]: i for i in items}


def test_parse_helpers():
    assert parse_duration("26h") == 93600 and parse_duration("15m") == 900
    assert parse_ts("2026-12-27 19:08:23") == datetime(2026, 12, 27, 19, 8, 23, tzinfo=timezone.utc).timestamp()
    assert parse_ts(1766862503) == 1766862503.0
    assert parse_ts(None) is None
    assert human_age(3 * 86400 + 4 * 3600) == "3 дня 4 ч"


def test_stopped_service_is_critical(tmp_path):
    p = make({"unit": [{"id": "georgia-collector", "unit": "georgia-collector.service", "title": "police.ge коллектор"}]},
             {"show georgia-collector.service": (0, "ActiveState=inactive\nSubState=dead\nNRestarts=0\nResult=success\nLoadState=loaded\n")},
             tmp_path=tmp_path)
    p.check_units()
    item = by_id(p.items)["ge.unit.georgia-collector"]
    assert item["severity"] == CRITICAL and item["summary"] == "остановлен"


def test_running_service_and_restart_detection(tmp_path):
    running = "ActiveState=active\nSubState=running\nNRestarts={n}\nResult=success\nLoadState=loaded\n"
    cfg = {"unit": [{"id": "kgm-relay", "unit": "kgm-relay.service"}]}
    p = make(cfg, {"show kgm-relay.service": (0, running.format(n=2))}, tmp_path=tmp_path)
    p.check_units()
    p.save()
    assert p.items[0]["severity"] == OK
    p2 = make(cfg, {"show kgm-relay.service": (0, running.format(n=5))}, tmp_path=tmp_path)
    p2.check_units()
    assert p2.items[0]["severity"] == WARNING and "3 раз" in p2.items[0]["summary"]


def test_stalled_background_job_is_critical(tmp_path):
    cfg = {"timer": [{"id": "rent-backup", "service": "rent-agency-backup.service", "max_age": "7h",
                      "title": "Резервная копия рент-бота"}]}
    p = make(cfg, {"show rent-agency-backup.timer": (0, "ActiveState=active\n"),
                   "show rent-agency-backup.service": (0, f"Result=success\nExecMainExitTimestamp={systemd_ts(30)}\n"
                                                          "ExecMainStatus=0\nActiveState=inactive\n")}, tmp_path=tmp_path)
    p.check_timers()
    item = p.items[0]
    assert item["severity"] == CRITICAL and item["summary"] == "не выполнялся 1 день 6 ч"


def test_failed_background_job_is_critical(tmp_path):
    cfg = {"timer": [{"id": "rent-backup", "service": "rent-agency-backup.service", "max_age": "7h"}]}
    p = make(cfg, {"show rent-agency-backup.timer": (0, "ActiveState=active\n"),
                   "show rent-agency-backup.service": (0, f"Result=exit-code\nExecMainExitTimestamp={systemd_ts(5)}\n"
                                                          "ExecMainStatus=1\nActiveState=failed\n")}, tmp_path=tmp_path)
    p.check_timers()
    assert p.items[0]["severity"] == CRITICAL
    assert p.items[0]["summary"] == "последний запуск завершился ошибкой"


def test_disabled_timer_is_critical(tmp_path):
    cfg = {"timer": [{"id": "ss-relay-guard", "service": "ss-relay-guard.service"}]}
    p = make(cfg, {"show ss-relay-guard.timer": (0, "ActiveState=inactive\n"),
                   "show ss-relay-guard.service": (0, "Result=success\n")}, tmp_path=tmp_path)
    p.check_timers()
    assert p.items[0]["severity"] == CRITICAL and p.items[0]["summary"] == "таймер не активен"


def test_freshness_sqlite_runs_as_owner_and_flags_stale_data(tmp_path):
    cfg = {"freshness": [{"id": "kgm", "title": "TR: KGM", "engine": "sqlite", "db": "/srv/users.db",
                          "run_as": "leadradar", "query": "SELECT 1", "warn_after": "26h", "crit_after": "50h",
                          "label": "последний полный результат KGM"}]}
    p = make(cfg, {"python3 -I -c": (0, json.dumps("2026-12-20 21:47:00"))}, tmp_path=tmp_path)
    p.check_freshness()
    item = p.items[0]
    assert item["severity"] == CRITICAL and item["summary"].startswith("нет свежих данных 6 дней")
    assert item["kind"] == "source"
    assert p.run.calls[0][1] == "leadradar"  # never as root: root would create a root-owned -shm


def test_freshness_ok_and_warning(tmp_path):
    cfg = {"freshness": [{"id": "police", "engine": "sqlite", "db": "x", "query": "q", "warn_after": "2h",
                          "crit_after": "26h", "label": "последняя перепроверка"}]}
    p = make(cfg, {"python3": (0, json.dumps("2026-12-27 19:08:23"))}, tmp_path=tmp_path)
    p.check_freshness()
    assert p.items[0]["severity"] == OK and p.items[0]["summary"] == "последняя перепроверка 21 минута назад"
    p = make(cfg, {"python3": (0, json.dumps("2026-12-27 10:00:00"))}, tmp_path=tmp_path)
    p.check_freshness()
    assert p.items[0]["severity"] == WARNING


def test_freshness_journal_no_match_is_no_data(tmp_path):
    cfg = {"freshness": [{"id": "feed", "engine": "journal", "unit": "georgia-collector", "pattern": "feed poll finished",
                          "crit_after": "26h"}]}
    p = make(cfg, {"journalctl": (1, "")}, tmp_path=tmp_path)
    p.check_freshness()
    assert p.items[0]["severity"] == CRITICAL and "нет данных" in p.items[0]["summary"]


def test_journal_errors_counts_only_never_lines(tmp_path):
    lines = "\n".join(f"openai 404 for plate AA-{i:03d}-BB" for i in range(60))
    cfg = {"journal_errors": [{"id": "openai404", "unit": "ai-lead-radar-geshtrafbot", "pattern": "404",
                               "warn_at": 1, "crit_at": 50, "label": "ошибок перевода"}]}
    p = make(cfg, {"journalctl": (0, lines)}, tmp_path=tmp_path)
    p.check_journal_errors()
    item = p.items[0]
    assert item["severity"] == CRITICAL and item["summary"] == "ошибок перевода: 60 за 1 ч"
    assert "AA-" not in json.dumps(item, ensure_ascii=False)


def test_failed_postgres_query_is_warning_not_ok(tmp_path):
    cfg = {"freshness": [{"id": "ss", "engine": "postgres", "container": "rent-agency-db-1", "db": "rent", "query": "q"}]}
    p = make(cfg, {"docker exec": (1, "connection refused")}, tmp_path=tmp_path)
    p.check_freshness()
    assert p.items[0]["severity"] == WARNING and p.items[0]["summary"] == "не удалось проверить свежесть"


def _http(responses):
    def fake(url, headers=None, timeout=15.0):
        for key, value in responses.items():
            if key in url:
                return value
        raise OSError(f"unexpected {url}")
    return fake


def test_bot_token_rejected_and_token_never_leaks(tmp_path):
    env = tmp_path / "bot.env"
    env.write_text(f"GE_BOT_TOKEN={TOKEN}\n", encoding="utf-8")
    cfg = {"telegram_bot": [{"id": "ge", "title": "ProtocolGEbot", "env_file": str(env), "env_key": "GE_BOT_TOKEN"}]}
    p = make(cfg, http=_http({"getMe": (401, b'{"ok":false}')}), tmp_path=tmp_path)
    p.check_bots()
    assert p.items[0]["severity"] == CRITICAL
    assert TOKEN not in json.dumps(p.items)


def test_bot_not_consuming_updates(tmp_path):
    env = tmp_path / "bot.env"
    env.write_text(f'export GE_BOT_TOKEN="{TOKEN}"\n', encoding="utf-8")
    cfg = {"telegram_bot": [{"id": "ge", "env_file": str(env), "env_key": "GE_BOT_TOKEN"}]}
    p = make(cfg, http=_http({"getMe": (200, b'{"ok":true,"result":{"username":"ProtocolGEbot"}}'),
                              "getWebhookInfo": (200, b'{"ok":true,"result":{"url":"","pending_update_count":250}}')}),
             tmp_path=tmp_path)
    p.check_bots()
    assert p.items[0]["severity"] == CRITICAL and "250" in p.items[0]["summary"]


def test_bot_transport_error_scrubs_token(tmp_path):
    env = tmp_path / "bot.env"
    env.write_text(f"T={TOKEN}\n", encoding="utf-8")

    def boom(url, headers=None, timeout=15.0):
        raise OSError(f"failed {url}")

    p = make({"telegram_bot": [{"id": "x", "env_file": str(env), "env_key": "T"}]}, http=boom, tmp_path=tmp_path)
    p.check_bots()
    assert p.items[0]["severity"] == WARNING and TOKEN not in json.dumps(p.items)


def test_openai_retired_model_is_critical(tmp_path):
    env = tmp_path / "ai.env"
    env.write_text("OPENAI_API_KEY=sk-test-secret\n", encoding="utf-8")
    cfg = {"openai_model": [{"id": "openai", "title": "OpenAI", "env_file": str(env), "env_key": "OPENAI_API_KEY",
                             "models": ["gpt-5-mini"]}]}
    p = make(cfg, http=_http({"gpt-5-mini": (404, b"{}")}), tmp_path=tmp_path)
    p.check_openai()
    assert p.items[0]["severity"] == CRITICAL and p.items[0]["id"] == "ge.api.openai.gpt-5-mini"


def test_openai_shutdown_date_warns_in_advance(tmp_path):
    env = tmp_path / "ai.env"
    env.write_text("OPENAI_API_KEY=sk-test-secret\n", encoding="utf-8")
    soon = int(NOW + 20 * 86400)
    cfg = {"openai_model": [{"id": "openai", "env_file": str(env), "env_key": "OPENAI_API_KEY", "models": ["m"]}]}
    p = make(cfg, http=_http({"/models/m": (200, json.dumps({"id": "m", "shutdown_date": soon}).encode())}),
             tmp_path=tmp_path)
    p.check_openai()
    assert p.items[0]["severity"] == WARNING and "модель отключат" in p.items[0]["summary"]


def test_wireguard_stale_handshake(tmp_path):
    cfg = {"wireguard": [{"id": "wg0", "title": "WireGuard DE↔GE", "max_handshake_age": "5m"}]}
    p = make(cfg, {"latest-handshakes": (0, f"peerkey= {int(NOW - 3600)}\n")}, tmp_path=tmp_path)
    p.check_wireguard()
    assert p.items[0]["severity"] == CRITICAL and "1 ч" in p.items[0]["summary"]


def test_resolve_failure_on_host(tmp_path):
    cfg = {"resolve": [{"id": "kgm", "title": "DNS: webihlaltakip.kgm.gov.tr", "name": "webihlaltakip.kgm.gov.tr"}]}
    p = make(cfg, {"getent": (2, "")}, tmp_path=tmp_path)
    p.check_resolve()
    assert p.items[0]["severity"] == CRITICAL


def test_one_broken_section_does_not_hide_others(tmp_path):
    cfg = {"unit": [{"id": "a"}],  # missing "unit" key -> KeyError inside check_units
           "resources": {"disk": [{"path": str(tmp_path)}], "reboot_required": False}}
    p = make(cfg, tmp_path=tmp_path)
    out = p.collect()
    ids = [i["id"] for i in out["items"]]
    assert "ge.probe.check_units" in ids
    assert any(i.startswith("ge.res.disk") for i in ids)


def test_timer_waiting_for_first_run_after_boot(tmp_path, monkeypatch):
    cfg = {"timer": [{"id": "rent-backup", "service": "rent-agency-backup.service", "max_age": "7h"}]}
    table = {"show rent-agency-backup.timer": (0, "ActiveState=active\n"),
             "show rent-agency-backup.service": (0, "Result=success\nExecMainExitTimestamp=\nActiveState=inactive\n")}
    p = make(cfg, table, tmp_path=tmp_path)
    monkeypatch.setattr(Probe, "uptime", lambda self: 3600.0)
    p.check_timers()
    assert p.items[0]["severity"] == OK
    p = make(cfg, table, tmp_path=tmp_path)
    monkeypatch.setattr(Probe, "uptime", lambda self: 9 * 3600.0)
    p.check_timers()
    assert p.items[0]["severity"] == CRITICAL and p.items[0]["summary"] == "ни разу не выполнялся с загрузки"


def test_backup_freshness_uses_newest_file_not_directory(tmp_path):
    import os

    d = tmp_path / "backups"
    d.mkdir()
    old = d / "rent-20261224T142009Z.dump.gpg"
    old.write_bytes(b"x")
    os.utime(old, (NOW - 3 * 86400, NOW - 3 * 86400))
    (d / "heartbeat").write_text("fresh")  # touches the directory, must not count
    cfg = {"freshness": [{"id": "backup-in", "engine": "mtime", "path": str(d / "rent-*.dump.gpg"),
                          "warn_after": "7h", "crit_after": "13h", "label": "последняя полученная копия"}]}
    p = make(cfg, tmp_path=tmp_path)
    p.check_freshness()
    assert p.items[0]["severity"] == CRITICAL and p.items[0]["summary"].startswith("нет свежих данных 3 дня")


# ------------------------------------------------------------------ TCP from the host, DNS vs public resolvers
class _Conn:
    def close(self):
        pass


def test_tcp_from_host_ok_and_down(tmp_path):
    calls = []

    def connector(addr, timeout):
        calls.append((addr, timeout))
        if addr[1] == 3128:
            return _Conn()
        raise ConnectionRefusedError(111, "refused")

    cfg = {"tcp": [{"id": "kgm-egress", "host": "10.60.0.2", "port": 3128, "title": "Прокси KGM на TR"},
                   {"id": "kgm-relay", "host": "10.50.0.2", "port": 8767, "severity": 1}]}
    p = Probe({"host": "de", "cache_file": str(tmp_path / "c.json"), **cfg}, now=NOW, runner=FakeRunner({}),
              connector=connector)
    p.check_tcp()
    items = by_id(p.items)
    assert items["de.tcp.kgm-egress"]["severity"] == OK and items["de.tcp.kgm-egress"]["kind"] == "network"
    assert items["de.tcp.kgm-relay"]["severity"] == WARNING
    assert items["de.tcp.kgm-relay"]["summary"] == "нет TCP-соединения"
    assert "10.50.0.2:8767" in items["de.tcp.kgm-relay"]["detail"]
    assert calls[0] == (("10.60.0.2", 3128), 5.0)


def test_tcp_check_is_cached_when_every_is_set(tmp_path):
    n = []

    def connector(addr, timeout):
        n.append(addr)
        return _Conn()

    cfg = {"host": "tr", "cache_file": str(tmp_path / "c.json"),
           "tcp": [{"id": "kgm", "host": "webihlaltakip.kgm.gov.tr", "port": 443, "every": "30m"}]}
    p = Probe(cfg, now=NOW, runner=FakeRunner({}), connector=connector)
    p.check_tcp()
    p.save()
    p2 = Probe(cfg, now=NOW + 600, runner=FakeRunner({}), connector=connector)
    p2.check_tcp()
    assert len(n) == 1 and by_id(p2.items)["tr.tcp.kgm"]["severity"] == OK


def test_resolve_compared_with_public_dns_flags_stale_pin(tmp_path):
    table = {"getent ahostsv4 webihlaltakip.kgm.gov.tr": (0, "95.0.225.139 STREAM webihlaltakip.kgm.gov.tr\n"),
             "@8.8.8.8 webihlaltakip.kgm.gov.tr": (0, "95.0.225.140\n"),
             "@9.9.9.9 webihlaltakip.kgm.gov.tr": (0, "95.0.225.140\n")}
    p = make({"resolve": [{"id": "kgm", "name": "webihlaltakip.kgm.gov.tr", "compare_with": ["8.8.8.8", "9.9.9.9"]}]},
             table, tmp_path=tmp_path)
    p.check_resolve()
    item = by_id(p.items)["ge.dns.kgm"]
    assert item["severity"] == WARNING and "95.0.225.140" in item["detail"] and "/etc/hosts" in item["detail"]


def test_stale_pin_severity_is_configurable_while_the_relay_is_the_only_route(tmp_path):
    table = {"getent ahostsv4 webihlaltakip.kgm.gov.tr": (0, "95.0.225.139 STREAM webihlaltakip.kgm.gov.tr\n"),
             "@8.8.8.8 webihlaltakip.kgm.gov.tr": (0, "95.0.225.140\n")}
    cfg = {"resolve": [{"id": "kgm", "name": "webihlaltakip.kgm.gov.tr", "compare_with": ["8.8.8.8"],
                        "mismatch_severity": CRITICAL}]}
    p = make(cfg, table, tmp_path=tmp_path)
    p.check_resolve()
    assert by_id(p.items)["ge.dns.kgm"]["severity"] == CRITICAL


def test_resolve_matching_public_dns_or_public_unavailable_is_ok(tmp_path):
    base = {"getent ahostsv4 webihlaltakip.kgm.gov.tr": (0, "95.0.225.139 STREAM webihlaltakip.kgm.gov.tr\n")}
    cfg = {"resolve": [{"id": "kgm", "name": "webihlaltakip.kgm.gov.tr", "compare_with": ["8.8.8.8"]}]}
    p = make(cfg, {**base, "@8.8.8.8": (0, "95.0.225.139\n")}, tmp_path=tmp_path)
    p.check_resolve()
    assert by_id(p.items)["ge.dns.kgm"]["severity"] == OK
    p = make(cfg, {**base, "@8.8.8.8": (9, ";; connection timed out")}, tmp_path=tmp_path)
    p.check_resolve()
    assert by_id(p.items)["ge.dns.kgm"]["severity"] == OK  # no public answer: nothing to compare with


def test_resolve_without_dig_warns_instead_of_silently_skipping(tmp_path):
    base = {"getent ahostsv4 webihlaltakip.kgm.gov.tr": (0, "95.0.225.139 STREAM webihlaltakip.kgm.gov.tr\n")}
    cfg = {"resolve": [{"id": "kgm", "name": "webihlaltakip.kgm.gov.tr", "compare_with": ["8.8.8.8", "9.9.9.9"]}]}
    p = make(cfg, {**base, "@8.8.8.8": (127, "FileNotFoundError"), "@9.9.9.9": (127, "FileNotFoundError")},
             tmp_path=tmp_path)
    p.check_resolve()
    item = by_id(p.items)["ge.dns.kgm"]
    assert item["severity"] == WARNING and "нет dig" in item["detail"] and "95.0.225.139" in item["detail"]
