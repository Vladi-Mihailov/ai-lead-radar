"""Pull probe results over SSH and turn them into Results + dynamic CheckSpecs."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from .model import CheckSpec, Result, Severity


@dataclass
class HostCfg:
    id: str            # "de", "ge"
    title: str         # "DE prod (Hetzner)"
    address: str       # the host's public IP (from monitor.toml)
    ssh_user: str = "infraprobe"
    ssh_port: int = 22
    ssh_key: str = ""
    known_hosts: str = ""
    timeout: int = 60


def ssh_command(h: HostCfg) -> list[str]:
    cmd = ["ssh", "-p", str(h.ssh_port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=yes"]
    if h.ssh_key:
        cmd += ["-i", h.ssh_key, "-o", "IdentitiesOnly=yes"]
    if h.known_hosts:
        cmd += ["-o", f"UserKnownHostsFile={h.known_hosts}"]
    return cmd + [f"{h.ssh_user}@{h.address}"]  # the forced command on the host decides what runs


def run_ssh(h: HostCfg) -> tuple[int, str, str]:
    try:
        p = subprocess.run(ssh_command(h), capture_output=True, text=True, timeout=h.timeout, encoding="utf-8")
    except subprocess.TimeoutExpired:
        return 124, "", f"таймаут {h.timeout} с"
    except OSError as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"
    return p.returncode, p.stdout, p.stderr


def collect_host(h: HostCfg, runner: Callable[[HostCfg], tuple[int, str, str]] = run_ssh
                 ) -> tuple[list[Result], list[CheckSpec]]:
    """Returns the probe check `probe.<host>` plus one Result per probe item (only if the probe answered)."""
    probe_id = f"probe.{h.id}"
    rc, out, err = runner(h)
    if rc != 0:
        reason = "SSH: таймаут" if rc == 124 else f"SSH код {rc}"
        return [Result(probe_id, Severity.CRITICAL, "зонд не отвечает", f"{reason}: {err.strip()[-200:]}")], []
    try:
        doc = json.loads(out)
        items = doc["items"]
    except (ValueError, KeyError, TypeError) as exc:
        return [Result(probe_id, Severity.CRITICAL, "зонд вернул некорректный ответ", f"{type(exc).__name__}")], []
    results = [Result(probe_id, Severity.OK, f"ответил, {len(items)} проверок")]
    specs: list[CheckSpec] = []
    for it in items:
        deps = list(it.get("depends_on") or [])
        if probe_id not in deps:
            deps.insert(0, probe_id)
        spec = CheckSpec(id=it["id"], title=it.get("title", it["id"]), kind=it.get("kind", "service"),
                         group=it.get("group", h.title), depends_on=deps, affects=list(it.get("affects") or []))
        if it.get("fail_threshold"):
            spec.fail_threshold = int(it["fail_threshold"])
        specs.append(spec)
        results.append(Result(it["id"], Severity(int(it["severity"])), it.get("summary", ""), it.get("detail", "")))
    return results, specs
