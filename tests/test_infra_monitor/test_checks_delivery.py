"""External checks, SSH collection, Telegram outbox and the prod-side watchdog."""

from __future__ import annotations

import io
import json
import ssl
import urllib.error
from datetime import datetime, timedelta, timezone

from infra_monitor import watchdog
from infra_monitor.checks import net
from infra_monitor.collect import HostCfg, collect_host, ssh_command
from infra_monitor.model import Severity
from infra_monitor.notify import Outbox, Telegram, TelegramError, split
from infra_monitor.state import State

NOW = datetime(2026, 12, 27, 19, 30, tzinfo=timezone.utc)


# ------------------------------------------------------------------ TLS / domain
def test_tls_certificate_levels():
    def fetch_for(days):
        return lambda h, p, t: NOW + timedelta(days=days)

    assert net.tls_cert("tls.x", "x", now=NOW, fetch=fetch_for(60)).severity == Severity.OK
    r = net.tls_cert("tls.x", "x", now=NOW, fetch=fetch_for(15))
    assert r.severity == Severity.WARNING and r.summary == "истекает через 15 дней"
    assert net.tls_cert("tls.x", "x", now=NOW, fetch=fetch_for(3)).severity == Severity.CRITICAL
    r = net.tls_cert("tls.x", "x", now=NOW, fetch=fetch_for(-1))
    assert r.severity == Severity.CRITICAL and r.summary == "сертификат истёк"


def test_tls_invalid_certificate():
    def bad(h, p, t):
        raise ssl.SSLCertVerificationError("hostname mismatch")

    r = net.tls_cert("tls.x", "x", now=NOW, fetch=bad)
    assert r.severity == Severity.CRITICAL and r.summary == "сертификат недействителен"


def test_domain_expiry_and_unknown():
    r = net.domain_expiry("domain.x", "x.com", now=NOW, fetch=lambda d, t: NOW + timedelta(days=20))
    assert r.severity == Severity.WARNING
    r = net.domain_expiry("domain.x", "x.ru", now=NOW, fetch=lambda d, t: None)
    assert r.severity == Severity.WARNING and r.summary == "срок регистрации неизвестен"


def test_resolves_to_old_ip_is_warning():
    r = net.resolves_to("dns.osagogo24", "osagogo24.ru", "203.0.113.20", resolve=lambda n: ["198.51.100.30"])
    assert r.severity == Severity.WARNING and "не продлится" in r.detail
    assert net.resolves_to("d", "n", "1.2.3.4", resolve=lambda n: ["1.2.3.4"]).severity == Severity.OK


def test_tcp_down_and_up():
    def refuse(addr, timeout):
        raise ConnectionRefusedError("refused")

    class Sock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    assert net.tcp("server.ge", "h", 22, retries=0, connect=refuse).severity == Severity.CRITICAL
    assert net.tcp("server.ge", "h", 22, connect=lambda a, timeout: Sock()).severity == Severity.OK


def test_http_status_and_keyword():
    class Resp:
        status = 200

        def read(self, n):
            return b"<html>OSAGO</html>"

    assert net.http("h", "https://x", keyword="OSAGO", opener=lambda r, timeout: Resp()).severity == Severity.OK
    assert net.http("h", "https://x", keyword="nope", opener=lambda r, timeout: Resp()).severity == Severity.CRITICAL

    def err(r, timeout):
        raise urllib.error.HTTPError("https://x", 502, "Bad Gateway", {}, io.BytesIO(b""))

    r = net.http("h", "https://x", opener=err)
    assert r.severity == Severity.CRITICAL and r.summary == "HTTP 502"


# ------------------------------------------------------------------ SSH collection
HOST = HostCfg("ge", "REDNET Georgia", "203.0.113.10", ssh_key="/k", known_hosts="/kh")


def test_ssh_command_is_batch_and_pinned():
    cmd = ssh_command(HOST)
    assert "BatchMode=yes" in cmd and "StrictHostKeyChecking=yes" in cmd and cmd[-1] == "infraprobe@203.0.113.10"


def test_collect_host_ssh_failure_reports_probe_only():
    results, specs = collect_host(HOST, runner=lambda h: (255, "", "Connection timed out"))
    assert [r.check_id for r in results] == ["probe.ge"] and results[0].severity == Severity.CRITICAL
    assert specs == []


def test_collect_host_items_depend_on_probe():
    doc = {"host": "ge", "items": [{"id": "ge.unit.kgm-relay", "title": "KGM relay", "kind": "service",
                                    "group": "GE", "depends_on": [], "affects": ["TR: KGM"], "fail_threshold": None,
                                    "severity": 2, "summary": "остановлен", "detail": ""}]}
    results, specs = collect_host(HOST, runner=lambda h: (0, json.dumps(doc), ""))
    assert results[0].severity == Severity.OK
    assert results[1].check_id == "ge.unit.kgm-relay" and results[1].severity == Severity.CRITICAL
    assert specs[0].depends_on == ["probe.ge"] and specs[0].affects == ["TR: KGM"]


def test_collect_host_garbage_output():
    results, _ = collect_host(HOST, runner=lambda h: (0, "not json", ""))
    assert results[0].severity == Severity.CRITICAL and "некорректный" in results[0].summary


# ------------------------------------------------------------------ Telegram outbox
class FakeTg:
    def __init__(self, fail_times=0, permanent=False):
        self.fail_times, self.permanent, self.sent = fail_times, permanent, []

    def send(self, text):
        if self.fail_times:
            self.fail_times -= 1
            raise TelegramError("Network unreachable", permanent=self.permanent)
        self.sent.append(text)


def test_outbox_survives_telegram_outage_and_keeps_order(tmp_path):
    state = State(tmp_path / "s.db")
    now = [NOW]
    box = Outbox(state, lambda: now[0])
    box("first")
    box("second")
    tg = FakeTg(fail_times=1)
    assert box.flush(tg, now[0]) == (0, 1)
    assert box.flush(tg, now[0]) == (0, 0)  # backoff: not due yet
    now[0] += timedelta(minutes=2)
    assert box.flush(tg, now[0]) == (2, 0)
    assert tg.sent == ["first", "second"]
    assert state.pending_outbox() == 0


def test_outbox_drops_permanent_errors(tmp_path):
    state = State(tmp_path / "s.db")
    box = Outbox(state, lambda: NOW)
    box("x")
    box.flush(FakeTg(fail_times=1, permanent=True), NOW)
    assert state.pending_outbox() == 0


def test_long_messages_are_split():
    text = "\n".join(f"строка {i} " + "x" * 80 for i in range(200))
    parts = split(text)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)
    assert "\n".join(parts) == text


def test_telegram_errors_never_contain_token():
    token = "999:TOPSECRET"

    def boom(req, timeout):
        raise OSError(f"cannot reach {req.full_url}")

    tg = Telegram(token, "1", opener=boom)
    try:
        tg.send("x")
    except TelegramError as exc:
        assert token not in str(exc)
    else:
        raise AssertionError("expected TelegramError")


# ------------------------------------------------------------------ watchdog
def test_watchdog_alert_repeat_and_recovery():
    t = NOW.timestamp()
    msg, st = watchdog.decide(t, t - 60, {}, 900, "DE prod")
    assert msg is None and st == {}
    msg, st = watchdog.decide(t, t - 1200, {}, 900, "DE prod")
    assert msg.startswith("🔴 КРИТИЧЕСКАЯ ОШИБКА") and "не опрашивает DE prod" in msg
    msg2, st2 = watchdog.decide(t + 3600, t - 1200, st, 900, "DE prod")
    assert msg2 is None  # no spam: repeat only after 6 h
    msg3, st3 = watchdog.decide(t + 6 * 3600 + 1, t - 1200, st2, 900, "DE prod")
    assert "НЕ УСТРАНЕНО" in msg3
    msg4, st4 = watchdog.decide(t + 7 * 3600, t + 7 * 3600 - 30, st3, 900, "DE prod")
    assert msg4.startswith("🟢 ВОССТАНОВЛЕНО") and st4 == {}


def test_watchdog_never_called():
    msg, _ = watchdog.decide(NOW.timestamp(), None, {}, 900, "DE prod")
    assert msg and "ни разу" in msg


def test_watchdog_tells_monitor_server_down_from_service_stopped():
    t = NOW.timestamp()
    down, _ = watchdog.decide(t, t - 1200, {}, 900, "DE prod", peer_ok=False, peer="203.0.113.7:22")
    assert "203.0.113.7:22) НЕ отвечает по сети" in down and "оплата" in down
    up, _ = watchdog.decide(t, t - 1200, {}, 900, "DE prod", peer_ok=True, peer="203.0.113.7:22")
    assert "отвечает по сети: остановлена служба infra-monitor" in up
    plain, _ = watchdog.decide(t, t - 1200, {}, 900, "DE prod")
    assert "по сети" not in plain


def test_watchdog_peer_reachable_uses_tcp_connect():
    class Conn:
        def close(self):
            pass

    seen = []

    def ok(addr, timeout):
        seen.append(addr)
        return Conn()

    def refused(addr, timeout):
        raise OSError(113, "No route to host")

    assert watchdog.peer_reachable("203.0.113.7:22", connector=ok) is True and seen == [("203.0.113.7", 22)]
    assert watchdog.peer_reachable("203.0.113.7:22", connector=refused) is False
    assert watchdog.peer_reachable("[2001:db8::7]:22", connector=ok) is True and seen[-1] == ("2001:db8::7", 22)
    for bad in ("garbage", "203.0.113.7", "203.0.113.7:", "203.0.113.7:ssh", "203.0.113.7:70000",
                "2001:db8::7:22", ":22"):
        assert watchdog.peer_reachable(bad, connector=ok) is None, bad  # unknown, not "down"
    assert len(seen) == 2  # malformed values never reach connect()


def test_watchdog_malformed_peer_is_reported_as_misconfigured_not_down():
    t = NOW.timestamp()
    msg, _ = watchdog.decide(t, t - 1200, {}, 900, "DE prod", peer_ok=None, peer="tr-vps")
    assert "INFRA_WATCHDOG_PEER «tr-vps» задан неверно" in msg
    assert "НЕ отвечает по сети" not in msg and "оплата" not in msg


def test_watchdog_reports_peer_change_inside_repeat_window():
    t = NOW.timestamp()
    first, st = watchdog.decide(t, t - 1200, {}, 900, "DE prod", peer_ok=True, peer="203.0.113.7:22")
    assert "остановлена служба" in first and st["peer_ok"] is True
    same, st_same = watchdog.decide(t + 600, t - 1200, st, 900, "DE prod", peer_ok=True, peer="203.0.113.7:22")
    assert same is None and st_same == st
    changed, st2 = watchdog.decide(t + 1200, t - 1200, st, 900, "DE prod", peer_ok=False, peer="203.0.113.7:22")
    assert changed and "НЕ УСТРАНЕНО" in changed and "НЕ отвечает по сети" in changed
    assert st2["peer_ok"] is False and st2["since"] == st["since"]
    quiet, _ = watchdog.decide(t + 1800, t - 1200, st2, 900, "DE prod", peer_ok=False, peer="203.0.113.7:22")
    assert quiet is None
