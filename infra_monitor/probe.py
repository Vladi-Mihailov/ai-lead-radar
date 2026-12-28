#!/usr/bin/env python3
"""Host-side probe: one self-contained file (stdlib only), run by sshd as a forced command.

    authorized_keys:  restrict,from="<monitor-ip>",command="/usr/bin/python3 -I /opt/infra-probe/probe.py" ssh-ed25519 ...

It reads /etc/infra-probe/probe.toml, checks systemd units, timers, containers, resources, WireGuard, data freshness
(SQLite / Postgres / journal), error rates, Telegram bots and the OpenAI model, and prints one JSON document.

Rules:
* secrets (bot tokens, API keys) are read locally and never printed — only statuses and counts leave the host;
* log lines are never printed (they may contain car plates): only counts and timestamps;
* SQLite is opened read-only *as the database owner* (runuser), so root never creates a root-owned -shm file;
* every invocation updates `stamp_file`, which the prod watchdog uses to notice that the monitor went silent.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timezone

PROBE_VERSION = 1
CONFIG = os.environ.get("INFRA_PROBE_CONFIG", "/etc/infra-probe/probe.toml")
OK, WARNING, CRITICAL = 0, 1, 2
_DUR = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")


# ----------------------------------------------------------------------------------------------- helpers
def parse_duration(text: str | int) -> int:
    """'15m' -> 900 seconds."""
    if isinstance(text, int):
        return text
    m = _DUR.match(str(text))
    if not m:
        raise ValueError(f"bad duration {text!r}")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def human_age(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days} {_plural(days, 'день', 'дня', 'дней')}" + (f" {hours} ч" if hours else "")
    if hours:
        return f"{hours} ч" + (f" {mins} мин" if mins else "")
    return f"{mins} {_plural(mins, 'минута', 'минуты', 'минут')}"


def run(cmd: list[str], timeout: float = 20.0, user: str | None = None) -> tuple[int, str]:
    if user:
        cmd = ["runuser", "-u", user, "--"] + cmd
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}"
    return p.returncode, p.stdout if p.returncode == 0 else (p.stderr or p.stdout)[-300:]


def parse_ts(value) -> float | None:
    """Epoch seconds from an epoch number, ISO string or SQLite 'YYYY-MM-DD HH:MM:SS' (naive = UTC)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def env_value(env_file: str, key: str) -> str | None:
    try:
        with open(env_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:]
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        return None
    return None


def scrub(text: str, *secrets: str | None) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


class Probe:
    def __init__(self, cfg: dict, now: float | None = None, runner=run, http=None, connector=None):
        self.cfg = cfg
        self.host = cfg["host"]
        self.now = now if now is not None else time.time()
        self.run = runner
        self.http = http or self._http
        self.connect = connector or socket.create_connection
        self.items: list[dict] = []
        self.cache_path = cfg.get("cache_file", "/var/lib/infra-probe/cache.json")
        self.cache = self._load_cache()

    # ---------------------------------------------------------------- output
    def add(self, section: str, item: dict, severity: int, summary: str, detail: str = "") -> None:
        self.items.append({
            "id": f"{self.host}.{section}.{item['id']}",
            "title": item.get("title", item["id"]),
            "kind": item.get("kind", {"unit": "service", "timer": "job", "container": "service",
                                      "fresh": "source", "metric": "job", "errors": "service",
                                      "bot": "bot", "api": "api", "res": "resources", "net": "network",
                                      "dns": "network", "tcp": "network"}.get(section, "service")),
            "group": item.get("group", self.cfg.get("title", self.host)),
            "depends_on": item.get("depends_on", []),
            "affects": item.get("affects", []),
            "fail_threshold": item.get("fail_threshold"),
            "severity": severity, "summary": summary, "detail": detail,
        })

    def _load_cache(self) -> dict:
        try:
            with open(self.cache_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _cached(self, key: str, every: int, fn) -> tuple[int, str, str]:
        hit = self.cache.get(key)
        if hit and self.now - hit["at"] < every:
            return hit["severity"], hit["summary"], hit["detail"]
        sev, summary, detail = fn()
        self.cache[key] = {"at": self.now, "severity": sev, "summary": summary, "detail": detail}
        return sev, summary, detail

    def _http(self, url: str, headers: dict | None = None, timeout: float = 15.0) -> tuple[int, bytes]:
        req = urllib.request.Request(url, headers={"User-Agent": "infra-probe/1", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured https URLs
                return resp.status, resp.read(200_000)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(20_000) if exc.fp else b""

    # ----------------------------------------------------------------- units
    def systemd_show(self, unit: str, props: list[str]) -> dict[str, str]:
        rc, out = self.run(["systemctl", "show", unit, "--no-pager", "-p", ",".join(props)])
        if rc != 0:
            return {}
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def check_units(self) -> None:
        for u in self.cfg.get("unit", []):
            p = self.systemd_show(u["unit"], ["ActiveState", "SubState", "NRestarts", "Result",
                                              "ActiveEnterTimestamp", "LoadState"])
            if not p or p.get("LoadState") == "not-found":
                self.add("unit", u, CRITICAL, "сервис не найден", u["unit"])
                continue
            state, sub = p.get("ActiveState", "?"), p.get("SubState", "?")
            restarts = int(p.get("NRestarts", "0") or 0)
            if state == "active" and sub in u.get("ok_substates", ["running"]):  # oneshot units: ["exited"]
                prev = self.cache.get(f"restarts:{u['id']}")
                self.cache[f"restarts:{u['id']}"] = restarts
                if prev is not None and restarts > prev:
                    self.add("unit", u, WARNING, f"перезапускался ({restarts - prev} раз с прошлой проверки)",
                             f"всего перезапусков: {restarts}")
                else:
                    self.add("unit", u, OK, "работает")
            elif state in ("activating", "reloading"):
                self.add("unit", u, WARNING, f"запускается ({sub})", f"перезапусков: {restarts}")
            else:
                self.add("unit", u, CRITICAL, "остановлен" if state == "inactive" else f"{state}/{sub}",
                         f"Result={p.get('Result', '?')}, перезапусков: {restarts}")

    def check_timers(self) -> None:
        for t in self.cfg.get("timer", []):
            timer = t.get("timer", t["service"].replace(".service", ".timer"))
            tp = self.systemd_show(timer, ["ActiveState", "NextElapseUSecRealtime"])
            sp = self.systemd_show(t["service"], ["Result", "ExecMainExitTimestamp", "ExecMainStatus",
                                                  "ActiveState"])
            if tp.get("ActiveState") != "active":
                self.add("timer", t, CRITICAL, "таймер не активен", f"{timer}: {tp.get('ActiveState', 'нет')}")
                continue
            exit_ts = self._systemd_ts(sp.get("ExecMainExitTimestamp", ""))
            max_age = parse_duration(t.get("max_age", "25h"))
            if sp.get("ActiveState") == "activating":
                self.add("timer", t, OK, "выполняется сейчас")
            elif sp.get("Result") not in ("success", None, ""):
                when = self._fmt_local(exit_ts) if exit_ts else "?"
                self.add("timer", t, t.get("fail_severity", CRITICAL),
                         "последний запуск завершился ошибкой",
                         f"{when}, Result={sp.get('Result')}, код {sp.get('ExecMainStatus', '?')}")
            elif exit_ts is None:
                if self.uptime() < max_age:
                    self.add("timer", t, OK, "ждёт первого запуска после загрузки")
                else:
                    self.add("timer", t, CRITICAL, "ни разу не выполнялся с загрузки",
                             f"сервер работает {human_age(self.uptime())}")
            elif self.now - exit_ts > max_age:
                self.add("timer", t, CRITICAL, f"не выполнялся {human_age(self.now - exit_ts)}",
                         f"норма — не реже раза в {human_age(max_age)}")
            else:
                self.add("timer", t, OK, f"успешно {human_age(self.now - exit_ts)} назад")

    def check_containers(self) -> None:
        for c in self.cfg.get("container", []):
            rc, out = self.run(["docker", "inspect", c["name"]])
            if rc != 0:
                self.add("container", c, CRITICAL, "контейнер не найден", c["name"])
                continue
            info = json.loads(out)[0]
            st = info.get("State", {})
            health = (st.get("Health") or {}).get("Status")
            restarts = int(info.get("RestartCount", 0))
            prev = self.cache.get(f"crestarts:{c['id']}")
            self.cache[f"crestarts:{c['id']}"] = restarts
            if st.get("Restarting"):
                self.add("container", c, CRITICAL, "перезапускается по кругу", f"перезапусков: {restarts}")
            elif not st.get("Running"):
                self.add("container", c, CRITICAL, "остановлен", f"статус {st.get('Status')}, код {st.get('ExitCode')}")
            elif health == "unhealthy":
                self.add("container", c, CRITICAL, "unhealthy", "healthcheck контейнера не проходит")
            elif prev is not None and restarts > prev:
                self.add("container", c, WARNING, f"перезапускался ({restarts - prev} раз с прошлой проверки)")
            else:
                self.add("container", c, OK, "работает" + (f" ({health})" if health else ""))

    @staticmethod
    def _systemd_ts(text: str) -> float | None:
        # "Sun 2026-12-27 14:22:05 UTC" (systemd prints the host's zone; our hosts are UTC)
        text = text.strip()
        if not text or text == "n/a":
            return None
        parts = text.split()
        try:
            dt = datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S")
        except (IndexError, ValueError):
            return None
        if len(parts) > 3 and parts[3] not in ("UTC", "GMT"):
            return dt.astimezone().timestamp()  # host-local zone
        return dt.replace(tzinfo=timezone.utc).timestamp()

    def uptime(self) -> float:
        try:
            with open("/proc/uptime", encoding="ascii") as fh:
                return float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            return float("inf")

    @staticmethod
    def _fmt_local(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M UTC")

    # ------------------------------------------------------------- resources
    def check_resources(self) -> None:
        r = self.cfg.get("resources", {})
        for d in r.get("disk", [{"path": "/"}]):
            item = {"id": f"disk{d['path'].replace('/', '_') or '_'}", "title": f"Диск {d['path']}"}
            try:
                du = shutil.disk_usage(d["path"])
            except OSError as exc:
                self.add("res", item, CRITICAL, "не удалось проверить диск", str(exc)[:120])
                continue
            pct = du.used * 100 / du.total
            free = f"свободно {du.free / 2**30:.1f} ГБ из {du.total / 2**30:.0f}"
            sev = CRITICAL if pct >= d.get("crit_pct", 92) else WARNING if pct >= d.get("warn_pct", 85) else OK
            self.add("res", item, sev, f"занято {pct:.0f}%", free)
        mem = self._meminfo()
        if mem:
            used = 100 - mem["MemAvailable"] * 100 / mem["MemTotal"]
            sev = CRITICAL if used >= r.get("mem_crit_pct", 95) else WARNING if used >= r.get("mem_warn_pct", 88) else OK
            self.add("res", {"id": "memory", "title": "Память"}, sev, f"занято {used:.0f}%",
                     f"доступно {mem['MemAvailable'] / 1024:.0f} МиБ из {mem['MemTotal'] / 1024:.0f}")
        try:
            load15 = os.getloadavg()[2]
            cpus = os.cpu_count() or 1
            per = load15 / cpus
            sev = CRITICAL if per >= r.get("load_crit_per_cpu", 4.0) else WARNING if per >= r.get("load_warn_per_cpu", 2.0) else OK
            self.add("res", {"id": "cpu", "title": "Нагрузка CPU"}, sev, f"load15 {load15:.2f} на {cpus} vCPU")
        except (OSError, AttributeError):  # no getloadavg on Windows (tests)
            pass
        ignore = set(r.get("failed_units_ignore", []))
        rc, out = self.run(["systemctl", "list-units", "--state=failed", "--no-legend", "--plain", "--no-pager"])
        if rc == 0:
            failed = [ln.split()[0] for ln in out.splitlines() if ln.strip() and ln.split()[0] not in ignore]
            self.add("res", {"id": "failed_units", "title": "Упавшие systemd-юниты"},
                     WARNING if failed else OK, f"{len(failed)} упавших" if failed else "нет",
                     ", ".join(failed[:8]))
        if r.get("reboot_required", True):
            need = os.path.exists("/var/run/reboot-required")
            pkgs = ""
            if need:
                try:
                    with open("/var/run/reboot-required.pkgs", encoding="utf-8") as fh:
                        pkgs = ", ".join(sorted({ln.strip() for ln in fh if ln.strip()})[:6])
                except OSError:
                    pass
            self.add("res", {"id": "reboot", "title": "Перезагрузка после обновлений", "fail_threshold": 1},
                     WARNING if need else OK, "требуется перезагрузка" if need else "не требуется", pkgs)

    @staticmethod
    def _meminfo() -> dict[str, int]:
        try:
            with open("/proc/meminfo", encoding="ascii") as fh:
                return {k: int(v.split()[0]) for k, v in (ln.split(":", 1) for ln in fh)}
        except (OSError, ValueError):
            return {}

    def check_wireguard(self) -> None:
        for w in self.cfg.get("wireguard", []):
            rc, out = self.run(["wg", "show", w.get("interface", "wg0"), "latest-handshakes"])
            if rc != 0:
                self.add("net", w, CRITICAL, "интерфейс WireGuard не поднят", out.strip()[:120])
                continue
            stamps = [int(ln.split()[1]) for ln in out.splitlines() if len(ln.split()) == 2]
            if not stamps or max(stamps) == 0:
                self.add("net", w, CRITICAL, "нет рукопожатия с пиром")
                continue
            age = self.now - max(stamps)
            limit = parse_duration(w.get("max_handshake_age", "5m"))
            if age > limit:
                self.add("net", w, CRITICAL, f"нет связи с пиром {human_age(age)}")
            else:
                self.add("net", w, OK, f"рукопожатие {int(age)} с назад")

    def check_resolve(self) -> None:
        for r in self.cfg.get("resolve", []):
            rc, out = self.run(["getent", "ahostsv4", r["name"]], timeout=15)
            if rc != 0 or not out.strip():
                self.add("dns", r, r.get("severity", CRITICAL), "имя не резолвится на сервере",
                         f"{r['name']} (резолвер сервера)")
            else:
                ips = sorted({ln.split()[0] for ln in out.splitlines() if ln.strip()})
                public, no_dig = self._public_ips(r)
                if no_dig:
                    self.add("dns", r, WARNING, "резолвится, но сравнение с публичным DNS не работает",
                             f"{', '.join(ips[:3])}; на сервере нет dig (apt install bind9-dnsutils)")
                elif public and not set(ips) & public:
                    self.add("dns", r, r.get("mismatch_severity", WARNING), "адрес расходится с публичным DNS",
                             f"сервер: {', '.join(ips[:3])}; публичный DNS: {', '.join(sorted(public)[:3])} "
                             "(устаревшая запись в /etc/hosts?)")
                else:
                    self.add("dns", r, OK, "резолвится", ", ".join(ips[:3]))

    def _public_ips(self, r: dict) -> tuple[set[str], bool]:
        """A of the name from public resolvers (`compare_with`), to catch a stale /etc/hosts pin.
        A resolver that does not answer is skipped; no answer at all -> no comparison (empty set).
        The flag is True when `dig` itself is missing (rc 127): the comparison is then reported, not dropped."""
        found: set[str] = set()
        for server in r.get("compare_with", []):
            rc, out = self.run(["dig", "+short", "+time=5", "+tries=1", f"@{server}", r["name"], "A"], timeout=15)
            if rc == 127:
                return set(), True
            if rc == 0:
                found |= {ln.strip() for ln in out.splitlines() if re.fullmatch(r"\d+(\.\d+){3}", ln.strip())}
        return found, False

    def check_tcp(self) -> None:
        """TCP connect FROM this host (e.g. DE -> the TR egress proxy over WireGuard). Connect only, no data."""
        for t in self.cfg.get("tcp", []):
            every = parse_duration(t.get("every", "0s"))
            fn = lambda t=t: self._tcp(t)  # noqa: E731
            self.add("tcp", t, *(self._cached(f"tcp:{t['id']}", every, fn) if every else fn()))

    def _tcp(self, t: dict) -> tuple[int, str, str]:
        where = f"{t['host']}:{t['port']}"
        started = time.monotonic()
        try:
            self.connect((t["host"], int(t["port"])), timeout=float(t.get("timeout", 5))).close()
        except OSError as exc:
            return int(t.get("severity", CRITICAL)), "нет TCP-соединения", f"{where} — {type(exc).__name__}"
        return OK, f"соединение за {int((time.monotonic() - started) * 1000)} мс", where

    # ------------------------------------------------------------- freshness
    def query_value(self, q: dict):
        engine = q["engine"]
        if engine == "sqlite":
            code = ("import json,sqlite3,sys;c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True,timeout=10);"
                    "r=c.execute(sys.argv[2]).fetchone();print(json.dumps(r[0] if r else None,default=str))")
            rc, out = self.run(["python3", "-I", "-c", code, q["db"], q["query"]], user=q.get("run_as"))
        elif engine == "postgres":
            rc, out = self.run(["docker", "exec", q["container"], "psql", "-U", q.get("db_user", "postgres"),
                                "-d", q["db"], "-tAqc", q["query"]])
            out = json.dumps(out.strip() or None) if rc == 0 else out
        elif engine == "journal":
            window = parse_duration(q.get("window", q.get("crit_after", "2d")))
            cmd = ["journalctl", "--no-pager", "-o", "json", "-r", "-n", "1", f"--since=-{window}s",
                   "-g", q["pattern"]]
            for unit in ([q["unit"]] if isinstance(q.get("unit"), str) else q.get("unit", [])):
                cmd += ["-u", unit]
            rc, out = self.run(cmd, timeout=30)
            if rc == 1 and not out.strip():  # journalctl -g: no match
                return None
            if rc == 0:
                line = out.strip().splitlines()[0] if out.strip() else ""
                out = json.dumps(int(json.loads(line)["__REALTIME_TIMESTAMP"]) / 1e6 if line else None)
        elif engine == "mtime":
            # newest file matching a glob; a directory's own mtime is NOT a signal (heartbeat files touch it)
            stamps = []
            for path in glob.glob(q["path"]):
                try:
                    stamps.append(os.path.getmtime(path))
                except OSError:
                    continue
            return max(stamps) if stamps else None
        else:
            raise ValueError(f"unknown engine {engine}")
        if rc != 0:
            raise RuntimeError(out.strip()[:200] or f"rc={rc}")
        return json.loads(out)

    def check_freshness(self) -> None:
        for f in self.cfg.get("freshness", []):
            label = f.get("label", "свежие данные")
            try:
                ts = parse_ts(self.query_value(f))
            except Exception as exc:  # noqa: BLE001
                self.add("fresh", f, WARNING, "не удалось проверить свежесть", f"{type(exc).__name__}: {exc}"[:200])
                continue
            warn, crit = parse_duration(f.get("warn_after", "26h")), parse_duration(f.get("crit_after", "50h"))
            if ts is None:
                self.add("fresh", f, f.get("none_severity", CRITICAL), f"{label}: нет данных",
                         "за окно проверки не найдено ни одной записи")
                continue
            age = self.now - ts
            when = datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M UTC")
            if age > crit:
                self.add("fresh", f, CRITICAL, f"нет свежих данных {human_age(age)}", f"{label}: {when}")
            elif age > warn:
                self.add("fresh", f, WARNING, f"данные устарели: {human_age(age)}", f"{label}: {when}")
            else:
                self.add("fresh", f, OK, f"{label} {human_age(age)} назад", when)

    def check_metrics(self) -> None:
        for m in self.cfg.get("metric", []):
            try:
                v = self.query_value(m)
                v = float(v) if v is not None else 0.0
            except Exception as exc:  # noqa: BLE001
                self.add("metric", m, WARNING, "не удалось получить значение", f"{type(exc).__name__}: {exc}"[:200])
                continue
            label = m.get("label", "значение")
            text = f"{label}: {v:g}"
            if "crit_above" in m and v > m["crit_above"]:
                self.add("metric", m, CRITICAL, text, m.get("hint", ""))
            elif "warn_above" in m and v > m["warn_above"]:
                self.add("metric", m, WARNING, text, m.get("hint", ""))
            elif "crit_below" in m and v < m["crit_below"]:
                self.add("metric", m, CRITICAL, text, m.get("hint", ""))
            elif "warn_below" in m and v < m["warn_below"]:
                self.add("metric", m, WARNING, text, m.get("hint", ""))
            else:
                self.add("metric", m, OK, text)

    def check_journal_errors(self) -> None:
        """Counts matches only; never returns the lines (they may contain plates)."""
        for e in self.cfg.get("journal_errors", []):
            window = parse_duration(e.get("window", "1h"))
            cmd = ["journalctl", "--no-pager", "-o", "cat", f"--since=-{window}s", "-g", e["pattern"]]
            for unit in ([e["unit"]] if isinstance(e["unit"], str) else e["unit"]):
                cmd += ["-u", unit]
            rc, out = self.run(cmd, timeout=30)
            if rc not in (0, 1):
                self.add("errors", e, WARNING, "не удалось прочитать журнал", out.strip()[:120])
                continue
            n = len([ln for ln in out.splitlines() if ln.strip()]) if rc == 0 else 0
            label = e.get("label", "ошибок")
            text = f"{label}: {n} за {human_age(window)}"
            sev = CRITICAL if n >= e.get("crit_at", 10**9) else WARNING if n >= e.get("warn_at", 1) else OK
            self.add("errors", e, sev, text, e.get("hint", "") if sev else "")

    # ------------------------------------------------------------ bots & api
    def check_bots(self) -> None:
        for b in self.cfg.get("telegram_bot", []):
            every = parse_duration(b.get("every", "5m"))
            self.add("bot", b, *self._cached(f"bot:{b['id']}", every, lambda b=b: self._bot(b)))

    def _bot(self, b: dict) -> tuple[int, str, str]:
        token = env_value(b["env_file"], b["env_key"])
        if not token:
            return CRITICAL, "токен не найден в конфигурации", f"{b['env_file']}: {b['env_key']}"
        try:
            code, body = self.http(f"https://api.telegram.org/bot{token}/getMe")
            if code == 401:
                return CRITICAL, "Telegram отклонил токен (401)", "бот удалён или токен отозван"
            if code != 200:
                return WARNING, f"Telegram API HTTP {code}", ""
            me = json.loads(body).get("result", {})
            code, body = self.http(f"https://api.telegram.org/bot{token}/getWebhookInfo")
            info = json.loads(body).get("result", {}) if code == 200 else {}
        except Exception as exc:  # noqa: BLE001
            return WARNING, "Telegram API недоступен", scrub(f"{type(exc).__name__}: {exc}", token)[:150]
        pending = int(info.get("pending_update_count", 0))
        name = f"@{me.get('username', '?')}"
        if pending >= b.get("pending_crit", 200):
            return CRITICAL, f"не забирает обновления ({pending} в очереди)", f"{name}: процесс бота завис или упал"
        if pending >= b.get("pending_warn", 30):
            return WARNING, f"копятся обновления ({pending} в очереди)", name
        if info.get("url") and info.get("last_error_date") and self.now - info["last_error_date"] < 3600:
            return WARNING, "ошибка вебхука", scrub(str(info.get("last_error_message", ""))[:150], token)
        return OK, f"отвечает, очередь {pending}", name

    def check_openai(self) -> None:
        for o in self.cfg.get("openai_model", []):
            every = parse_duration(o.get("every", "30m"))
            for model in o["models"]:
                item = {**o, "id": f"{o['id']}.{model}", "title": f"{o.get('title', 'OpenAI')}: {model}"}
                self.add("api", item, *self._cached(f"openai:{model}", every, lambda m=model, o=o: self._openai(o, m)))

    def _openai(self, o: dict, model: str) -> tuple[int, str, str]:
        key = env_value(o["env_file"], o["env_key"])
        if not key:
            return CRITICAL, "ключ API не найден", f"{o['env_file']}: {o['env_key']}"
        try:
            code, body = self.http(f"https://api.openai.com/v1/models/{model}",
                                   headers={"Authorization": f"Bearer {key}"})
        except Exception as exc:  # noqa: BLE001
            return WARNING, "OpenAI API недоступен", scrub(f"{type(exc).__name__}: {exc}", key)[:150]
        if code == 404:
            return CRITICAL, "модель недоступна (404)", "модель выведена из эксплуатации — перевод и ИИ не работают"
        if code == 401:
            return CRITICAL, "ключ отклонён (401)", ""
        if code == 429:
            return CRITICAL, "лимит/оплата (429)", "проверьте баланс и лимиты аккаунта OpenAI"
        if code != 200:
            return WARNING, f"OpenAI HTTP {code}", ""
        data = json.loads(body)
        shutdown = data.get("shutdown_date")
        if shutdown:
            ts = parse_ts(shutdown if not isinstance(shutdown, str) or "-" in shutdown else int(shutdown))
            left = (ts - self.now) / 86400
            when = datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y")
            if left < o.get("crit_days", 7):
                return CRITICAL, f"модель отключат {when}", "переключите модель в config.yaml"
            if left < o.get("warn_days", 30):
                return WARNING, f"модель отключат {when}", "запланируйте переход на новую модель"
        return OK, "доступна", ""

    # ------------------------------------------------------------------ main
    def collect(self) -> dict:
        for fn in (self.check_resources, self.check_units, self.check_timers, self.check_containers,
                   self.check_wireguard, self.check_resolve, self.check_tcp, self.check_freshness,
                   self.check_metrics,
                   self.check_journal_errors, self.check_bots, self.check_openai):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - one broken section must not hide the others
                self.items.append({"id": f"{self.host}.probe.{fn.__name__}", "title": f"Зонд: {fn.__name__}",
                                   "kind": "monitor", "group": "Мониторинг", "depends_on": [], "affects": [],
                                   "fail_threshold": None, "severity": WARNING,
                                   "summary": "ошибка зонда", "detail": f"{type(exc).__name__}: {exc}"[:200]})
        return {"host": self.host, "probe_version": PROBE_VERSION, "generated_at": self.now, "items": self.items}

    def save(self) -> None:
        for path, data in ((self.cache_path, json.dumps(self.cache)), (self.cfg.get("stamp_file"), str(self.now))):
            if not path:
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, path)


def main() -> int:
    with open(CONFIG, "rb") as fh:
        cfg = tomllib.load(fh)
    probe = Probe(cfg)
    out = probe.collect()
    try:
        probe.save()
    except OSError as exc:
        out["items"].append({"id": f"{probe.host}.probe.save", "title": "Зонд: состояние", "kind": "monitor",
                             "group": "Мониторинг", "depends_on": [], "affects": [], "fail_threshold": None,
                             "severity": WARNING, "summary": "не удалось сохранить состояние зонда",
                             "detail": str(exc)[:120]})
    json.dump(out, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
