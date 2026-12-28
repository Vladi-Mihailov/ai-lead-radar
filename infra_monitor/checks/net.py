"""Checks run from the monitor host itself: TCP, HTTP, TLS certificate expiry, domain expiry (RDAP).

Every check returns a `Result`; network access goes through small injectable callables so tests never touch the
network.
"""

from __future__ import annotations

import json
import socket
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone

from ..model import Result, Severity
from ..texts import days_word, tbilisi

USER_AGENT = "infra-monitor/1.0"


def tcp(check_id: str, host: str, port: int, timeout: float = 8.0, retries: int = 1,
        connect: Callable[..., socket.socket] = socket.create_connection) -> Result:
    last = ""
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        try:
            with connect((host, port), timeout=timeout):
                ms = int((time.monotonic() - t0) * 1000)
                return Result(check_id, Severity.OK, f"доступен ({ms} мс)")
        except OSError as exc:
            last = f"{type(exc).__name__}: {exc}"[:200]
        if attempt < retries:
            time.sleep(2)
    return Result(check_id, Severity.CRITICAL, "недоступен", f"TCP {host}:{port} — {last}")


def http(check_id: str, url: str, *, expect_status: tuple[int, ...] = (200,), keyword: str = "",
         timeout: float = 15.0, method: str = "GET", severity_on_fail: Severity = Severity.CRITICAL,
         opener: Callable[..., object] = urllib.request.urlopen) -> Result:
    req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    t0 = time.monotonic()
    try:
        try:
            resp = opener(req, timeout=timeout)
            status, body = resp.status, resp.read(200_000)
        except urllib.error.HTTPError as exc:
            status, body = exc.code, b""
    except Exception as exc:  # noqa: BLE001 - every transport error means "unreachable"
        return Result(check_id, severity_on_fail, "недоступен", f"{type(exc).__name__}: {exc}"[:200])
    ms = int((time.monotonic() - t0) * 1000)
    if status not in expect_status:
        return Result(check_id, severity_on_fail, f"HTTP {status}", f"ожидалось {expect_status}, {url}")
    if keyword and keyword.encode() not in body:
        return Result(check_id, severity_on_fail, "неожиданный ответ", f"нет «{keyword}» в ответе {url}")
    return Result(check_id, Severity.OK, f"HTTP {status} ({ms} мс)")


def _fetch_cert_expiry(host: str, port: int, timeout: float, address: str = "") -> datetime:
    """`address` connects to a given IP with SNI `host` (the certificate on *our* server, whatever DNS says)."""
    ctx = ssl.create_default_context()
    with socket.create_connection((address or host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            cert = tls.getpeercert()
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)


def tls_cert(check_id: str, host: str, port: int = 443, *, now: datetime, warn_days: int = 21,
             crit_days: int = 7, timeout: float = 10.0, address: str = "",
             fetch: Callable[..., datetime] = _fetch_cert_expiry) -> Result:
    try:
        not_after = fetch(host, port, timeout, address) if address else fetch(host, port, timeout)
    except ssl.SSLCertVerificationError as exc:
        return Result(check_id, Severity.CRITICAL, "сертификат недействителен", str(exc)[:200])
    except Exception as exc:  # noqa: BLE001
        return Result(check_id, Severity.CRITICAL, "не удалось проверить сертификат",
                      f"{type(exc).__name__}: {exc}"[:200])
    left = (not_after - now).days
    until = f"действует до {tbilisi(not_after)}"
    if not_after <= now:
        return Result(check_id, Severity.CRITICAL, "сертификат истёк", until)
    if left < crit_days:
        return Result(check_id, Severity.CRITICAL, f"истекает через {days_word(left)}", until)
    if left < warn_days:
        return Result(check_id, Severity.WARNING, f"истекает через {days_word(left)}",
                      until + " — автопродление не сработало?")
    return Result(check_id, Severity.OK, f"ещё {days_word(left)}", until)


def _rdap_expiry(domain: str, timeout: float) -> datetime | None:
    req = urllib.request.Request(f"https://rdap.org/domain/{domain}",
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/rdap+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URL
        data = json.loads(resp.read(500_000))
    for ev in data.get("events", []):
        if ev.get("eventAction") == "expiration":
            return datetime.fromisoformat(ev["eventDate"].replace("Z", "+00:00"))
    return None


def domain_expiry(check_id: str, domain: str, *, now: datetime, warn_days: int = 30, crit_days: int = 7,
                  timeout: float = 15.0, fetch: Callable[[str, float], datetime | None] = _rdap_expiry) -> Result:
    """Automatic expiry date where the registry publishes RDAP. .ru/.рф do not: those stay manual payments."""
    try:
        exp = fetch(domain, timeout)
    except Exception as exc:  # noqa: BLE001
        return Result(check_id, Severity.WARNING, "срок регистрации неизвестен", f"RDAP: {type(exc).__name__}")
    if exp is None:
        return Result(check_id, Severity.WARNING, "срок регистрации неизвестен", "в RDAP нет даты окончания")
    left = (exp - now).days
    text = f"оплачен до {tbilisi(exp)}"
    if exp <= now:
        return Result(check_id, Severity.CRITICAL, "регистрация истекла", text)
    if left < crit_days:
        return Result(check_id, Severity.CRITICAL, f"истекает через {days_word(left)}", text)
    if left < warn_days:
        return Result(check_id, Severity.WARNING, f"истекает через {days_word(left)}", text)
    return Result(check_id, Severity.OK, f"ещё {days_word(left)}", text)


def resolves_to(check_id: str, name: str, expected_ip: str,
                resolve: Callable[[str], list[str]] | None = None) -> Result:
    """A domain must point at our server (osagogo24.ru still pointed at the old IP in 12.2026)."""
    resolve = resolve or (lambda n: sorted({ai[4][0] for ai in socket.getaddrinfo(n, None, socket.AF_INET)}))
    try:
        ips = resolve(name)
    except OSError as exc:
        return Result(check_id, Severity.CRITICAL, "домен не резолвится", f"{name}: {exc}"[:200])
    if expected_ip in ips:
        return Result(check_id, Severity.OK, f"→ {expected_ip}")
    return Result(check_id, Severity.WARNING, "домен указывает не на наш сервер",
                  f"{name} → {', '.join(ips)}, ожидается {expected_ip}; HTTPS-сертификат не продлится")
