"""Monitor configuration (TOML). See deploy/infra-monitor/monitor.example.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from pathlib import Path

from .collect import HostCfg
from .model import CheckSpec, PaymentItem


def duration(value: str | int) -> timedelta:
    if isinstance(value, int):
        return timedelta(seconds=value)
    v = value.strip()
    n, unit = int(v[:-1]), v[-1]
    return timedelta(seconds=n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


@dataclass
class CheckCfg:
    spec: CheckSpec
    type: str               # tcp | http | tls | domain | resolves_to | internet
    every: timedelta
    params: dict


@dataclass
class Config:
    state_db: Path
    tick: timedelta
    daily_report_at: time
    telegram_token: str | None
    admin_chat_id: str
    deadman_url: str
    hosts: list[HostCfg]
    host_every: dict[str, timedelta]
    checks: list[CheckCfg]
    specs: dict[str, CheckSpec]
    payments: list[PaymentItem] = field(default_factory=list)


_SPEC_KEYS = ("title", "kind", "group", "depends_on", "affects", "fail_threshold", "recover_threshold")


def _spec(d: dict, **defaults) -> CheckSpec:
    kw = {**defaults, **{k: d[k] for k in _SPEC_KEYS if k in d}}
    if "renotify" in d:
        kw["renotify"] = [duration(x) for x in d["renotify"]]
    return CheckSpec(id=d["id"], **kw)


def _stages(value, item_id: str) -> tuple[int, ...]:
    if not isinstance(value, list) or not value or not all(type(x) is int and 0 <= x <= 90 for x in value):
        raise ValueError(f"payment {item_id}: stages must be a non-empty list of days 0..90, e.g. [7, 3, 1]")
    return tuple(sorted(set(value), reverse=True))


def _chat_id(value) -> str:
    """Telegram chat id from TOML; 0 / "" (the example placeholders) mean "not set"."""
    text = str(value).strip()
    return "" if text in ("", "0") else text


def load(path: str | Path, env: dict | None = None) -> Config:
    env = os.environ if env is None else env
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    mon, tg = raw.get("monitor", {}), raw.get("telegram", {})
    specs: dict[str, CheckSpec] = {}
    checks: list[CheckCfg] = []
    for c in raw.get("check", []):
        spec = _spec(c, title=c["id"], kind=c.get("kind", "service"))
        spec.params["stale_after"] = max(timedelta(minutes=20), 3 * duration(c.get("every", "1m")))
        specs[spec.id] = spec
        params = {k: v for k, v in c.items() if k not in _SPEC_KEYS + ("id", "type", "every", "renotify")}
        checks.append(CheckCfg(spec, c["type"], duration(c.get("every", "1m")), params))
    hosts, host_every = [], {}
    for h in raw.get("host", []):
        hosts.append(HostCfg(id=h["id"], title=h["title"], address=h["address"],
                             ssh_user=h.get("ssh_user", "infraprobe"), ssh_port=h.get("ssh_port", 22),
                             ssh_key=h.get("ssh_key", ""), known_hosts=h.get("known_hosts", ""),
                             timeout=h.get("timeout", 60)))
        host_every[h["id"]] = duration(h.get("every", "2m"))
        deps = [f"server.{h['id']}"] if f"server.{h['id']}" in specs else []
        specs[f"probe.{h['id']}"] = CheckSpec(f"probe.{h['id']}", f"Зонд на сервере {h['title']}", kind="monitor",
                                              group="Мониторинг", depends_on=deps)
    payments = [PaymentItem(id=p["id"], title=p["title"], due=p["due"] if isinstance(p["due"], date)
                            else date.fromisoformat(p["due"]), kind=p.get("kind", "server"),
                            period_months=p.get("period_months", 1), amount=p.get("amount", ""),
                            where=p.get("where", ""), auto_source=p.get("auto_source", ""),
                            stages=_stages(p.get("stages", [7, 3, 1]), p["id"]))
                for p in raw.get("payment", [])]
    hh, mm = (int(x) for x in mon.get("daily_report", "09:00").split(":"))
    token_env = tg.get("token_env", "INFRA_MONITOR_BOT_TOKEN")
    return Config(state_db=Path(mon.get("state_db", "/var/lib/infra-monitor/state.db")),
                  tick=duration(mon.get("tick", "1m")), daily_report_at=time(hh, mm),
                  telegram_token=env.get(token_env) or None, admin_chat_id=_chat_id(tg.get("chat_id", "")),
                  deadman_url=mon.get("deadman_url", ""), hosts=hosts, host_every=host_every,
                  checks=checks, specs=specs, payments=payments)
