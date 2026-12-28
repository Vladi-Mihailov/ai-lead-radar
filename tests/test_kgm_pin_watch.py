"""deploy/ge-kgm-pin/kgm_pin_watch.py: decisions and notification rules (no network)."""
import importlib.util
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "deploy" / "ge-kgm-pin" / "kgm_pin_watch.py"
_spec = importlib.util.spec_from_file_location("kgm_pin_watch", _PATH)
w = importlib.util.module_from_spec(_spec)
sys.modules["kgm_pin_watch"] = w  # dataclasses look the module up while the class is built
_spec.loader.exec_module(w)

PIN = "192.0.2.10"
NEW = "198.51.100.20"


class _Out:
    def __init__(self, stdout):
        self.stdout = stdout


def test_dig_keeps_only_ipv4_lines_sorted():
    runner = lambda *a, **k: _Out("cname.example.\n198.51.100.20\n192.0.2.10\n192.0.2.10\n")  # noqa: E731
    assert w.dig("8.8.8.8", runner=runner) == (PIN, NEW)


def test_dig_failure_is_empty():
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("dig", 40)

    assert w.dig("8.8.8.8", runner=boom) == ()


@pytest.mark.parametrize(
    "answers, expected",
    [
        ([(PIN,), (PIN,), (PIN,), (PIN,)], PIN),
        ([(PIN,), (PIN,), (PIN,), ()], PIN),
        ([(PIN,), (PIN,), (), ()], None),  # only 2 of 4 agree
        ([(PIN, NEW), (PIN, NEW), (PIN, NEW), (PIN, NEW)], None),  # several A records: a human decides
        ([(), (), (), ()], None),
    ],
)
def test_consensus(answers, expected):
    assert w.consensus(answers) == expected


def test_decide_ok():
    assert w.decide(PIN, PIN, True, "ok", ())[0] == w.OK


def test_decide_relay_failure_is_critical_even_if_dns_agrees():
    status, message = w.decide(PIN, PIN, False, "KgmTransportError: timeout", ())
    assert status == w.CRITICAL and "relay" in message


def test_decide_stale_pin_is_reported_with_both_addresses():
    status, message = w.decide(PIN, NEW, True, "ok", ())
    assert status == w.WARNING and PIN in message and NEW in message
    assert "rollback" in message  # tells what to do by hand; nothing is changed automatically


def test_decide_no_agreed_address_is_a_warning():
    assert w.decide(PIN, None, True, "ok", ())[0] == w.WARNING


def test_decide_cloudflare_back_suggests_removing_the_pin():
    status, message = w.decide(PIN, PIN, True, "ok", (PIN,))
    assert status == w.WARNING and "rollback" in message


def test_should_notify_first_ok_run_is_silent():
    assert not w.should_notify(w.State(), w.OK, now=1000.0)


def test_should_notify_on_first_problem_and_on_change():
    assert w.should_notify(w.State(), w.WARNING, now=1000.0)
    assert w.should_notify(w.State(status=w.WARNING, last_notified_at=900.0), w.CRITICAL, now=1000.0)


def test_should_notify_recovery_once():
    assert w.should_notify(w.State(status=w.CRITICAL, last_notified_at=900.0), w.OK, now=1000.0)
    assert not w.should_notify(w.State(status=w.OK, last_notified_at=1000.0), w.OK, now=99999.0)


def test_should_notify_reminds_while_the_problem_lasts():
    state = w.State(status=w.CRITICAL, last_notified_at=0.0)
    assert not w.should_notify(state, w.CRITICAL, now=w.REMIND_SECONDS - 1)
    assert w.should_notify(state, w.CRITICAL, now=w.REMIND_SECONDS)


def test_state_roundtrip_and_broken_file(tmp_path):
    path = tmp_path / "state.json"
    w.save_state(path, w.State(status=w.WARNING, last_notified_at=12.5))
    assert w.load_state(path) == w.State(status=w.WARNING, last_notified_at=12.5)
    path.write_text("{not json", encoding="utf-8")
    assert w.load_state(path) == w.State()


def test_parse_chat_ids():
    assert w.parse_chat_ids(" 123, -100456;x, ") == [123, -100456]
    assert w.parse_chat_ids(None) == []


def test_format_message_marks_recovery():
    when = datetime(2026, 12, 28, 17, 30, tzinfo=timezone.utc)
    text = w.format_message(w.OK, "all good", when, previous=w.CRITICAL)
    assert text.startswith("🟢") and "восстановлено" in text and "28.12.2026 17:30 UTC" in text
    assert "восстановлено" not in w.format_message(w.OK, "all good", when, previous=None)
