"""Main loop: run due checks, feed the engine, deliver messages, answer admin commands, ping the dead-man switch."""

from __future__ import annotations

import logging
import time as _time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import commands, report
from .checks import net
from .collect import collect_host
from .config import CheckCfg, Config
from .engine import Engine
from .model import CheckSpec, Result, Severity
from .notify import Outbox, Telegram
from .state import State

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def run_check(c: CheckCfg, now: datetime) -> Result:
    p, cid = c.params, c.spec.id
    try:
        if c.type == "tcp":
            return net.tcp(cid, p["host"], int(p["port"]), retries=int(p.get("retries", 1)))
        if c.type == "internet":
            # the monitor's own connectivity: OK if any anchor answers
            for anchor in p.get("anchors", ["1.1.1.1:443", "8.8.8.8:443", "9.9.9.9:443"]):
                h, port = anchor.rsplit(":", 1)
                r = net.tcp(cid, h, int(port), timeout=5, retries=0)
                if r.severity == Severity.OK:
                    return r
            return Result(cid, Severity.CRITICAL, "у сервера мониторинга нет интернета")
        if c.type == "http":
            sev = Severity[p.get("severity", "CRITICAL")]
            return net.http(cid, p["url"], expect_status=tuple(p.get("expect_status", [200])),
                            keyword=p.get("keyword", ""), severity_on_fail=sev)
        if c.type == "tls":
            return net.tls_cert(cid, p["host"], int(p.get("port", 443)), now=now, address=p.get("address", ""),
                                warn_days=int(p.get("warn_days", 21)), crit_days=int(p.get("crit_days", 7)))
        if c.type == "domain":
            return net.domain_expiry(cid, p["domain"], now=now, warn_days=int(p.get("warn_days", 30)),
                                     crit_days=int(p.get("crit_days", 7)))
        if c.type == "resolves_to":
            return net.resolves_to(cid, p["name"], p["expected_ip"])
    except Exception as exc:  # noqa: BLE001 - a bug in one check must not stop the loop
        log.exception("check %s crashed", cid)
        return Result(cid, Severity.WARNING, "проверка упала", f"{type(exc).__name__}: {exc}"[:200])
    return Result(cid, Severity.WARNING, f"неизвестный тип проверки {c.type}")


class Monitor:
    def __init__(self, cfg: Config, *, clock: Callable[[], datetime] = utcnow,
                 check_runner: Callable[[CheckCfg, datetime], Result] = run_check,
                 host_collector=collect_host, telegram: Telegram | None = None):
        self.cfg = cfg
        self.clock = clock
        self.state = State(cfg.state_db)
        self.outbox = Outbox(self.state, clock)
        self.engine = Engine(specs=dict(cfg.specs), state=self.state, send=self.outbox, payments=cfg.payments,
                             daily_report_at=cfg.daily_report_at, report_builder=report.daily_report,
                             dynamic_defaults=lambda cid: CheckSpec(cid, cid))
        self.tg = telegram or (Telegram(cfg.telegram_token, cfg.admin_chat_id) if cfg.telegram_token else None)
        self._check_runner = check_runner
        self._collect = host_collector
        self._last_run: dict[str, datetime] = {}

    def _due(self, key: str, every: timedelta, now: datetime) -> bool:
        last = self._last_run.get(key)
        if last is None or now - last >= every - timedelta(seconds=5):
            self._last_run[key] = now
            return True
        return False

    def tick(self) -> list[str]:
        now = self.clock()
        due_checks = [c for c in self.cfg.checks if self._due(c.spec.id, c.every, now)]
        due_hosts = [h for h in self.cfg.hosts if self._due(f"host:{h.id}", self.cfg.host_every[h.id], now)]
        results: list[Result] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            check_futs = [pool.submit(self._check_runner, c, now) for c in due_checks]
            host_futs = [pool.submit(self._collect, h) for h in due_hosts]
            results += [f.result() for f in check_futs]
            for f in host_futs:
                host_results, specs = f.result()
                for s in specs:
                    self.engine.specs[s.id] = s
                results += host_results
        sent = self.engine.process(results, now)
        sent += self.engine.payments_tick(now)
        daily = self.engine.daily_report_tick(now)
        if daily:
            sent.append(daily)
        self.outbox.flush(self.tg, now)
        self._deadman(now)
        return sent

    def _deadman(self, now: datetime) -> None:
        if not self.cfg.deadman_url:
            return
        try:
            urllib.request.urlopen(self.cfg.deadman_url, timeout=10).close()  # noqa: S310 - configured URL
        except Exception as exc:  # noqa: BLE001
            log.warning("dead-man ping failed: %s", type(exc).__name__)

    def serve_forever(self) -> None:
        self.engine._emit(f"🟢 Мониторинг запущен. Проверок: {len(self.cfg.checks)}, серверов: {len(self.cfg.hosts)}.",
                          self.clock())
        while True:
            started = _time.monotonic()
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            # Between ticks: answer admin commands via long polling.
            while (left := self.cfg.tick.total_seconds() - (_time.monotonic() - started)) > 1:
                if self.tg is None:
                    _time.sleep(left)
                    break
                handled = commands.poll(self.engine, self.tg, self.cfg.admin_chat_id, self.clock(),
                                        timeout=int(min(25, left)))
                if handled > 0:
                    self.outbox.flush(self.tg, self.clock())
                elif handled < 0:
                    _time.sleep(min(10, max(0, left - 1)))  # Telegram unreachable: do not spin
