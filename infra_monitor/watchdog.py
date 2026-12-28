#!/usr/bin/env python3
"""Watchdog for the monitor itself, run on a monitored host by a systemd timer (every 5 minutes).

The probe writes `stamp_file` on every call from the monitor. If the stamp gets older than `max_silence`, the monitor
host is down (or cut off), and this script alerts the admin directly through the Telegram Bot API. Stdlib only,
single file; state is kept in a small JSON file so the alert is sent once, repeated every 6 h, and followed by a
recovery message.

    INFRA_WATCHDOG_TOKEN / INFRA_WATCHDOG_CHAT come from /etc/infra-probe/watchdog.env (root:root 0600).
    INFRA_WATCHDOG_PEER=<monitor-ip>:22 (optional): a TCP connect to the monitor host tells "the monitor server is
    down" (power, network, suspended for non-payment) apart from "the server is up but the monitor service stopped".
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TBILISI = timezone(timedelta(hours=4))
REPEAT_EVERY = 6 * 3600


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts, TBILISI).strftime("%d.%m.%Y %H:%M") + " Тбилиси"


def _age(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 120:
        return f"{m} мин"
    h = m // 60
    return f"{h} ч" if h < 48 else f"{h // 24} дн {h % 24} ч"


def parse_peer(peer: str) -> tuple[str, int] | None:
    """"host:port" or "[v6]:port" -> (host, port); anything else -> None."""
    host, sep, port = peer.strip().rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or ":" in host and not peer.strip().startswith("["):
        return None
    return host, int(port)


def peer_reachable(peer: str, timeout: float = 8.0, connector=socket.create_connection) -> bool | None:
    """True/False = TCP connect result; None = the value is malformed, so the state is unknown.
    Never raises: the watchdog must still send its alert."""
    target = parse_peer(peer)
    if target is None:
        return None
    try:
        connector(target, timeout=timeout).close()
    except (OSError, ValueError):
        return False
    return True


def _peer_line(peer_ok: bool | None, peer: str) -> str:
    if peer_ok is None:
        if peer:
            return f"Адрес сервера мониторинга INFRA_WATCHDOG_PEER «{peer}» задан неверно: сеть не проверялась.\n"
        return ""
    if peer_ok:
        return (f"Сервер мониторинга ({peer}) отвечает по сети: остановлена служба infra-monitor "
                "или у неё нет доступа к этому серверу.\n")
    return (f"Сервер мониторинга ({peer}) НЕ отвечает по сети: выключен, приостановлен (оплата?) "
            "или недоступна сеть.\n")


def decide(now: float, stamp: float | None, state: dict, max_silence: int, host: str,
           peer_ok: bool | None = None, peer: str = "") -> tuple[str | None, dict]:
    """Pure decision: (message or None, new state). peer_ok — result of the TCP check of the monitor host
    (None = not configured)."""
    silent = stamp is None or now - stamp > max_silence
    if silent:
        peer_changed = (peer_ok is not None and state.get("peer_ok") is not None
                        and peer_ok != state.get("peer_ok"))
        if state.get("alerted_at") and now - state["alerted_at"] < REPEAT_EVERY and not peer_changed:
            return None, state
        last = _fmt(stamp) if stamp else "ни разу"
        repeat = " — НЕ УСТРАНЕНО" if state.get("alerted_at") else ""
        msg = (f"🔴 КРИТИЧЕСКАЯ ОШИБКА{repeat}\n\nМониторинг: сервер мониторинга не опрашивает {host}\n"
               f"Статус: нет опросов {_age(now - stamp) if stamp else ''}\n"
               f"Последний опрос: {last}\n{_peer_line(peer_ok, peer)}"
               f"\nПока это не исправлено, о сбоях серверов и ботов никто не сообщит.\n"
               f"(сообщение от сторожа на {host})")
        new_state = {"alerted_at": now, "since": state.get("since", stamp)}
        if peer_ok is not None:
            new_state["peer_ok"] = peer_ok
        return msg, new_state
    if state.get("alerted_at"):
        since = state.get("since")
        dur = f"\nДлительность: {_age(now - since)}" if since else ""
        return (f"🟢 ВОССТАНОВЛЕНО\n\nМониторинг снова опрашивает {host}.{dur}\n"
                f"Последний опрос: {_fmt(stamp)}"), {}
    return None, state


def send(token: str, chat: str, text: str) -> None:
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).close()  # noqa: S310


def main() -> int:
    stamp_file = os.environ.get("INFRA_WATCHDOG_STAMP", "/var/lib/infra-probe/last_call")
    state_file = os.environ.get("INFRA_WATCHDOG_STATE", "/var/lib/infra-probe/watchdog.json")
    max_silence = int(os.environ.get("INFRA_WATCHDOG_MAX_SILENCE", "900"))
    host = os.environ.get("INFRA_WATCHDOG_HOST", os.uname().nodename)
    token, chat = os.environ.get("INFRA_WATCHDOG_TOKEN"), os.environ.get("INFRA_WATCHDOG_CHAT")
    if not token or not chat:
        print("watchdog: INFRA_WATCHDOG_TOKEN/CHAT not set", file=sys.stderr)
        return 2
    try:
        with open(stamp_file, encoding="ascii") as fh:
            stamp = float(fh.read().strip())
    except (OSError, ValueError):
        stamp = None
    try:
        with open(state_file, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    peer = os.environ.get("INFRA_WATCHDOG_PEER", "").strip()
    now = time.time()
    silent = stamp is None or now - stamp > max_silence
    peer_ok = peer_reachable(peer) if (peer and silent) else None
    msg, new_state = decide(now, stamp, state, max_silence, host, peer_ok=peer_ok, peer=peer)
    if msg:
        try:
            send(token, chat, msg)
        except Exception as exc:  # noqa: BLE001 - keep the old state so the next run retries
            print(f"watchdog: telegram failed: {type(exc).__name__}", file=sys.stderr)
            return 1
    if new_state != state:
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(new_state, fh)
        os.replace(tmp, state_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
