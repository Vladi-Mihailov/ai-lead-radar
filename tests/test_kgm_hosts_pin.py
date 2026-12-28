"""deploy/ge-kgm-pin/kgm-hosts-pin.sh: the temporary /etc/hosts pin for KGM on
the Georgian relay host. The real script runs under bash; dig, getent, openssl,
systemctl, nsenter, setpriv, resolvectl and the service's Python are stubs, so
nothing here touches the network or the real /etc/hosts.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "ge-kgm-pin" / "kgm-hosts-pin.sh"
HOST = "webihlaltakip.kgm.gov.tr"
IP = "192.0.2.10"        # documentation addresses only
NEW_IP = "198.51.100.20"
ORIGINAL_HOSTS = "127.0.0.1 localhost\n127.0.1.1 relay-host\n\n::1 ip6-localhost\n"


def _find_bash() -> str | None:
    explicit = os.environ.get("KGM_PIN_TEST_BASH")
    if explicit:
        return explicit
    if sys.platform != "win32":
        return shutil.which("bash")
    # C:\Windows\System32\bash.exe is WSL, not a usable bash here: look for Git Bash.
    candidates = []
    git = shutil.which("git")
    if git:
        candidates.append(Path(git).resolve().parents[1] / "bin" / "bash.exe")
    for base in (os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            candidates += [Path(base) / "Git" / "bin" / "bash.exe", Path(base) / "Programs" / "Git" / "bin" / "bash.exe"]
    return next((str(c) for c in candidates if c.exists()), None)


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not available")


def _posix(path: Path) -> str:
    """A path bash understands, also under Git Bash on Windows (C:/x -> /c/x)."""
    text = path.resolve().as_posix()
    match = re.match(r"^([A-Za-z]):/(.*)$", text)
    return f"/{match.group(1).lower()}/{match.group(2)}" if match else text


STUBS = {
    "dig": r"""#!/usr/bin/env bash
server=""; name=""; type="A"; norec=0
for a in "$@"; do
  case "$a" in
    @*) server="${a#@}" ;;
    +norec) norec=1 ;;
    +*) ;;
    A|NS|AAAA|CNAME) type="$a" ;;
    *) name="$a" ;;
  esac
done
if [ "$type" = NS ]; then [ "$name" = kgm.gov.tr ] && printf '%s\n' $STUB_NS_NAMES; exit 0; fi
case " $STUB_NS_NAMES " in *" $name "*) echo "$STUB_NS_IP"; exit 0 ;; esac
if [ "$norec" = 1 ]; then for ip in ${STUB_AUTH_A-}; do echo "$ip"; done; exit 0; fi
key="STUB_A_${server//./_}"
for ip in ${!key-$STUB_DEFAULT_A}; do echo "$ip"; done
""",
    "getent": r"""#!/usr/bin/env bash
name="$2"
ip=$(awk -v n="$name" '/^[[:space:]]*#/ {next} {for (i = 2; i <= NF; i++) {if ($i ~ /^#/) break; if ($i == n) {print $1; exit}}}' "$KGM_PIN_HOSTS_FILE")
if [ -n "$ip" ]; then echo "$ip STREAM $name"; echo "$ip DGRAM"; exit 0; fi
if [ -n "${STUB_SYSTEM_A-}" ]; then echo "$STUB_SYSTEM_A STREAM $name"; exit 0; fi
exit 2
""",
    "openssl": r"""#!/usr/bin/env bash
if [ "$1" = s_client ]; then
  ip=""; for a in "$@"; do case "$a" in *:443) ip="${a%:443}" ;; esac; done
  echo "$ip" >>"$STUB_LOG_DIR/tls.log"
  if [ -n "${STUB_TLS_FAIL_IP-}" ] && [ "$ip" = "$STUB_TLS_FAIL_IP" ]; then echo "Verification error: hostname mismatch"; exit 1; fi
  echo "Protocol version: TLSv1.3"; echo "Verification: OK"; exit 0
fi
if [ "$1" = x509 ]; then cat >/dev/null; echo "subject=CN = *.kgm.gov.tr"; exit 0; fi
exit 1
""",
    "systemctl": r"""#!/usr/bin/env bash
if [ "$1" = is-active ]; then echo active; exit 0; fi
prop=""; prev=""
for a in "$@"; do [ "$prev" = -p ] && prop="$a"; prev="$a"; done
case "$prop" in
  MainPID) echo "${STUB_MAINPID-4242}" ;;
  User|Group) echo kgmrelay ;;
esac
""",
    "nsenter": r"""#!/usr/bin/env bash
while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done
shift
exec "$@"
""",
    "setpriv": r"""#!/usr/bin/env bash
while [ $# -gt 0 ]; do case "$1" in --*) shift ;; *) break ;; esac; done
exec "$@"
""",
    "resolvectl": r"""#!/usr/bin/env bash
[ "$1" = dns ] && printf 'Global:\nLink 2 (ens33): 1.1.1.1\nLink 3 (wg0):\n'
""",
    "fakepy": r"""#!/usr/bin/env bash
# The service's Python: getaddrinfo through the hosts file, optional TLS.
while [ $# -gt 0 ]; do case "$1" in -I) shift ;; -c) shift 2 ;; *) break ;; esac; done
name="$1"; mode="${2-}"
if [ -n "${STUB_SERVICE_BLIND-}" ]; then echo "socket.gaierror: [Errno -3] Temporary failure in name resolution"; exit 1; fi
ip=$(getent ahostsv4 "$name" | awk '{print $1}' | sort -u | tr '\n' ',' | sed 's/,$//')
[ -n "$ip" ] || { echo "socket.gaierror: [Errno -3] Temporary failure in name resolution"; exit 1; }
echo "getaddrinfo=$ip"
if [ "$mode" = tls ]; then
  if [ -n "${STUB_TLS_FAIL_IP-}" ] && [ "$ip" = "$STUB_TLS_FAIL_IP" ]; then echo "ssl.SSLCertVerificationError"; exit 1; fi
  echo "tls=TLSv1.3 peer=$ip"
fi
""",
}


class Box:
    """A fake relay host: a hosts file, backup/state dirs and stubbed tools."""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path
        self.hosts = tmp_path / "hosts"
        self.hosts.write_text(ORIGINAL_HOSTS, encoding="utf-8", newline="\n")
        self.backups = tmp_path / "backups"
        self.state = tmp_path / "state"
        self.logs = tmp_path / "logs"
        self.logs.mkdir()
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        for name, body in STUBS.items():
            path = stubs / name
            path.write_text(body, encoding="utf-8", newline="\n")
            path.chmod(0o755)
        self.env = {
            "KGM_STUBS": _posix(stubs),
            "KGM_SCRIPT": _posix(SCRIPT),
            "KGM_PIN_HOSTS_FILE": _posix(self.hosts),
            "KGM_PIN_BACKUP_DIR": _posix(self.backups),
            "KGM_PIN_STATE_DIR": _posix(self.state),
            "KGM_PIN_SERVICE_PYTHON": _posix(stubs / "fakepy"),
            "KGM_PIN_SKIP_ROOT_CHECK": "1",
            "KGM_PIN_TLS_TIMEOUT": "10",
            "STUB_LOG_DIR": _posix(self.logs),
            "STUB_DEFAULT_A": IP,
            "STUB_A_1_1_1_1": "",          # Cloudflare: SERVFAIL
            "STUB_NS_NAMES": "publicdns1.kgm.gov.tr. publicdns2.kgm.gov.tr.",
            "STUB_NS_IP": "203.0.113.53",
            "STUB_AUTH_A": IP,
        }

    def run(self, mode: str, **overrides: str) -> subprocess.CompletedProcess:
        env = {**os.environ, **self.env, **overrides}
        return subprocess.run(
            [BASH, "-c", 'export PATH="$KGM_STUBS:$PATH"; exec bash "$KGM_SCRIPT" "$@"', "kgm-hosts-pin", mode],
            # Generous: under Git Bash every pipeline stage is a slow process spawn.
            env=env, capture_output=True, text=True, encoding="utf-8",
            timeout=int(os.environ.get("KGM_PIN_TEST_TIMEOUT", "900")),
        )

    def text(self) -> str:
        return self.hosts.read_text(encoding="utf-8")

    def pin_lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if "# kgm-hosts-pin" in line]

    def backup_files(self) -> list[Path]:
        return sorted(self.backups.glob("hosts.*")) if self.backups.exists() else []


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_precheck_reports_and_changes_nothing(box: Box):
    result = box.run("precheck")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PRECHECK OK: apply would pin {HOST} -> {IP}" in result.stdout
    assert "consensus: 192.0.2.10 (4/4 agree)" in result.stdout
    assert "Verification: OK" in result.stdout
    assert box.text() == ORIGINAL_HOSTS
    assert box.backup_files() == []


def test_apply_backs_up_pins_and_verifies_from_the_service(box: Box):
    result = box.run("apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PINNED: {HOST} -> {IP}" in result.stdout
    assert box.text().startswith(ORIGINAL_HOSTS), "existing lines must stay untouched"
    [line] = box.pin_lines()
    assert line.split()[:2] == [IP, HOST]
    assert "remove: kgm-hosts-pin rollback" in line
    [backup] = box.backup_files()
    assert backup.name.startswith("hosts.pre-pin.")
    assert backup.read_text(encoding="utf-8") == ORIGINAL_HOSTS
    assert "getaddrinfo=192.0.2.10" in result.stdout and "tls=TLSv1.3 peer=192.0.2.10" in result.stdout


def test_apply_twice_keeps_one_pin(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("apply")
    assert result.returncode == 0
    assert "already pinned" in result.stdout
    assert len(box.pin_lines()) == 1
    assert len(box.backup_files()) == 1


def test_apply_aborts_when_public_resolvers_disagree(box: Box):
    result = box.run("apply", STUB_A_9_9_9_9=NEW_IP, STUB_A_208_67_222_222=NEW_IP)
    assert result.returncode == 3, result.stdout
    assert "fewer than 3 public resolvers agree" in result.stdout
    assert box.text() == ORIGINAL_HOSTS and box.backup_files() == []


def test_apply_aborts_on_several_a_records(box: Box):
    result = box.run("apply", STUB_DEFAULT_A=f"{IP} {NEW_IP}")
    assert result.returncode == 3
    assert box.text() == ORIGINAL_HOSTS


def test_apply_aborts_when_too_few_resolvers_answer(box: Box):
    result = box.run("apply", STUB_A_8_8_8_8="", STUB_A_9_9_9_9="")
    assert result.returncode == 3
    assert box.text() == ORIGINAL_HOSTS


def test_apply_aborts_when_an_authoritative_server_disagrees(box: Box):
    result = box.run("apply", STUB_AUTH_A=NEW_IP)
    assert result.returncode == 4, result.stdout
    assert "an authoritative server answers something else" in result.stdout
    assert box.text() == ORIGINAL_HOSTS and box.backup_files() == []


def test_unreachable_authoritative_servers_do_not_block(box: Box):
    result = box.run("precheck", STUB_AUTH_A="")
    assert result.returncode == 0
    assert "no-answer" in result.stdout


def test_apply_aborts_when_tls_does_not_verify(box: Box):
    result = box.run("apply", STUB_TLS_FAIL_IP=IP)
    assert result.returncode == 5, result.stdout
    assert f"TLS to {IP} does not verify for {HOST}" in result.stdout
    assert box.text() == ORIGINAL_HOSTS and box.backup_files() == []


def test_apply_rolls_back_when_the_service_does_not_see_the_pin(box: Box):
    result = box.run("apply", STUB_SERVICE_BLIND="1")
    assert result.returncode == 6, result.stdout
    assert "rolling back" in result.stdout
    assert "equals the backup again" in result.stdout
    assert box.text() == ORIGINAL_HOSTS
    assert len(box.backup_files()) == 1


def test_apply_rolls_back_when_the_service_is_not_running(box: Box):
    result = box.run("apply", STUB_MAINPID="0")
    assert result.returncode == 6
    assert box.text() == ORIGINAL_HOSTS


def test_apply_is_not_needed_when_the_resolver_works(box: Box):
    result = box.run("apply", STUB_SYSTEM_A=IP)
    assert result.returncode == 0
    assert "NOT NEEDED" in result.stdout
    assert box.text() == ORIGINAL_HOSTS and box.backup_files() == []


def test_apply_does_not_glue_the_pin_to_a_last_line_without_newline(box: Box):
    box.hosts.write_text("127.0.0.1 localhost", encoding="utf-8", newline="\n")
    assert box.run("apply").returncode == 0
    assert box.text().splitlines()[0] == "127.0.0.1 localhost"
    assert box.pin_lines()[0].startswith(f"{IP} {HOST}")


def test_check_ok_while_the_upstream_still_fails(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check")
    assert result.returncode == 0, result.stdout
    assert "status=OK" in result.stdout and "upstream failing(1.1.1.1)" in result.stdout
    assert "status=OK" in (box.state / "last-check").read_text(encoding="utf-8")


def test_check_flags_a_stale_pin(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check", STUB_DEFAULT_A=NEW_IP)
    assert result.returncode == 2
    assert f"STALE pin: pinned {IP}, public DNS {NEW_IP}" in result.stdout


def test_check_flags_tls_failure_at_the_pinned_address(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check", STUB_TLS_FAIL_IP=IP)
    assert result.returncode == 2
    assert "does not verify" in result.stdout


def test_check_flags_a_service_that_does_not_see_the_pin(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check", STUB_SERVICE_BLIND="1")
    assert result.returncode == 2
    assert "does not see the pin" in result.stdout


def test_check_says_when_the_pin_can_be_removed(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check", STUB_A_1_1_1_1=IP)
    assert result.returncode == 1
    assert "the pin can be removed" in result.stdout


def test_check_without_pin(box: Box):
    broken = box.run("check")
    assert broken.returncode == 2 and "no pin and" in broken.stdout
    fine = box.run("check", STUB_SYSTEM_A=IP)
    assert fine.returncode == 0 and "no pin; the system resolver works" in fine.stdout


def test_check_warns_when_public_dns_cannot_confirm(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("check", STUB_DEFAULT_A="")
    assert result.returncode == 1
    assert "cannot confirm the pin" in result.stdout


def test_rollback_removes_only_the_pin(box: Box):
    assert box.run("apply").returncode == 0
    result = box.run("rollback")
    assert result.returncode == 0, result.stdout
    assert box.text() == ORIGINAL_HOSTS
    names = [p.name for p in box.backup_files()]
    assert any(n.startswith("hosts.pre-rollback.") for n in names)
    again = box.run("rollback")
    assert again.returncode == 0 and "no pin present" in again.stdout


def test_verify_is_read_only(box: Box):
    assert box.run("apply").returncode == 0
    before = box.text()
    result = box.run("verify")
    assert result.returncode == 0
    assert f"TLS to pinned {IP}: Verification OK" in result.stdout
    assert box.text() == before


def test_unknown_mode_prints_usage(box: Box):
    result = box.run("pin-everything")
    assert result.returncode == 1 and "usage:" in result.stdout
