"""kgm-pin-watch: end-to-end watch of the temporary KGM pin on the GE relay, run on DE.

The relay host (GE) reaches webihlaltakip.kgm.gov.tr through a line in its
/etc/hosts (kgm-hosts-pin, see README.md), because its only resolver,
Cloudflare, answers SERVFAIL for kgm.gov.tr. This watcher runs next to the
Turkish bot, with the bot's own relay settings, and checks what matters for
the bot:

1. Is the pinned address still the one public DNS gives? Four public
   resolvers of different operators; at least three must agree on one address.
2. Does KGM answer through the relay? One relay session start, exactly as the
   bot opens it: the KGM page and its CAPTCHA image are loaded, the session is
   closed. No plate is sent and no CAPTCHA is solved.
3. Does Cloudflare answer again? Then the pin can be removed.

On a problem it writes to the administrator through the Turkish bot's own token
(it never leaves DE). It repeats a reminder every 20 hours while the problem
lasts and reports the recovery once. It never changes anything: updating or
removing the pin stays a manual step on GE after `kgm-hosts-pin precheck`.

Exit codes: 0 OK, 1 WARNING, 2 CRITICAL. Options: --dry-run (print, send
nothing, keep the state), --test-message (also send one test message).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

HOST = "webihlaltakip.kgm.gov.tr"
PUBLIC_RESOLVERS = ("8.8.8.8", "9.9.9.9", "208.67.222.222", "94.140.14.14")
UPSTREAM_RESOLVER = "1.1.1.1"  # the resolver the GE relay host really uses
MIN_AGREE = 3
REMIND_SECONDS = 20 * 3600
OK, WARNING, CRITICAL = "OK", "WARNING", "CRITICAL"
_EXIT = {OK: 0, WARNING: 1, CRITICAL: 2}
_ICON = {OK: "🟢", WARNING: "🟠", CRITICAL: "🔴"}
_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")


def dig(resolver: str, host: str = HOST, runner: Callable = subprocess.run) -> tuple[str, ...]:
    """Sorted A records of host from one resolver; () on any failure."""
    try:
        out = runner(
            ["dig", "+short", "+time=5", "+tries=2", f"@{resolver}", host, "A"],
            capture_output=True, text=True, timeout=40,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ()
    return tuple(sorted({line.strip() for line in out.splitlines() if _IPV4.fullmatch(line.strip())}))


def consensus(answers: Sequence[tuple[str, ...]], min_agree: int = MIN_AGREE) -> str | None:
    """The single address at least min_agree resolvers gave, else None (several A records: None)."""
    counts = Counter(answer for answer in answers if len(answer) == 1)
    if not counts:
        return None
    answer, agree = counts.most_common(1)[0]
    return answer[0] if agree >= min_agree else None


def decide(
    expected: str, agreed: str | None, relay_ok: bool, relay_detail: str, upstream: tuple[str, ...],
) -> tuple[str, str]:
    if not relay_ok:
        return CRITICAL, (
            f"KGM не отвечает через relay на GE ({relay_detail}). Проверки KGM и Otoyol у бота будут "
            "завершаться ошибкой. На GE: kgm-hosts-pin verify."
        )
    if agreed is None:
        return WARNING, (
            f"публичные DNS не дают согласованного адреса {HOST}: актуальность записи {expected} на GE "
            "подтвердить нельзя. KGM через relay пока отвечает."
        )
    if agreed != expected:
        return WARNING, (
            f"адрес KGM сменился: публичные DNS дают {agreed}, на GE закреплён {expected}. KGM через relay "
            "пока отвечает, но запись устарела. Обновить вручную после проверки: на GE kgm-hosts-pin "
            "rollback, затем kgm-hosts-pin precheck и apply."
        )
    if upstream == (agreed,):
        return WARNING, (
            "Cloudflare снова отвечает по kgm.gov.tr: закреплённую запись на GE можно убрать "
            "(на GE: kgm-hosts-pin rollback)."
        )
    return OK, f"адрес {expected} совпадает с публичными DNS, KGM отвечает через relay на GE."


@dataclass
class State:
    status: str | None = None
    last_notified_at: float | None = None


def load_state(path: Path) -> State:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return State(status=data.get("status"), last_notified_at=data.get("last_notified_at"))
    except (OSError, ValueError):
        return State()


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"status": state.status, "last_notified_at": state.last_notified_at}), encoding="utf-8")
    tmp.replace(path)


def should_notify(state: State, status: str, now: float, remind_seconds: int = REMIND_SECONDS) -> bool:
    """On every change (a recovery to OK included, the first OK run excluded) and,
    while a problem lasts, again after remind_seconds."""
    if status != (state.status or OK):
        return True
    if status != OK:
        return state.last_notified_at is None or now - state.last_notified_at >= remind_seconds
    return False


def format_message(status: str, message: str, when: datetime, *, previous: str | None) -> str:
    head = f"{_ICON[status]} ProtocolTRbot: KGM через GE"
    if status == OK and previous and previous != OK:
        head += " — восстановлено"
    return f"{head}\n{message}\n{when:%d.%m.%Y %H:%M} UTC · kgm-pin-watch на DE, ничего автоматически не меняется."


def parse_chat_ids(raw: str | None) -> list[int]:
    ids = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.append(int(part))
    return ids


def send_telegram(token: str, chat_ids: Sequence[int], text: str) -> int:
    """Bot API sendMessage; returns how many recipients accepted it. The token is
    only in the request path inside this process: httpx request logging stays off."""
    import httpx

    logging.getLogger("httpx").setLevel(logging.WARNING)
    delivered = 0
    with httpx.Client(timeout=20, trust_env=False) as client:
        for chat_id in chat_ids:
            try:
                response = client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data={"chat_id": str(chat_id), "text": text, "disable_web_page_preview": "true"},
                )
                if response.status_code == 200 and response.json().get("ok") is True:
                    delivered += 1
                else:
                    print(f"telegram: recipient …{str(chat_id)[-3:]} refused (HTTP {response.status_code})")
            except httpx.HTTPError as exc:
                print(f"telegram: recipient …{str(chat_id)[-3:]} failed ({type(exc).__name__})")
    return delivered


async def relay_probe(repo: str) -> tuple[bool, str]:
    """One relay session start with the bot's own route settings, then close."""
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from reader.turkey_bot.kgm.relay_client import RelayKgmSession
    from reader.turkey_bot.kgm.route import resolve_kgm_route
    from reader.turkey_bot.kgm.session import KgmTransportError

    route = resolve_kgm_route(dict(os.environ))
    if route.name != "relay":
        return False, f"маршрут KGM у бота: {route.name}"
    session = RelayKgmSession(route.relay_url, route.relay_secret)
    try:
        challenge = await session.start()
    except KgmTransportError as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        await session.aclose()
    if not challenge.image_png:
        return False, "relay вернул пустую CAPTCHA"
    return True, "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kgm-pin-watch", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="print only, send nothing, keep the state")
    parser.add_argument("--test-message", action="store_true", help="also send one test message")
    args = parser.parse_args(argv)
    logging.disable(logging.INFO)

    repo = os.environ.get("KGM_PIN_WATCH_REPO", "/home/leadradar/ai-lead-radar")
    from dotenv import load_dotenv

    load_dotenv(os.path.join(repo, ".env"))  # the bot's token; systemd values win, as for the bot
    expected = os.environ.get("KGM_PIN_EXPECTED_IP", "").strip()
    if not _IPV4.fullmatch(expected):
        print("kgm-pin-watch: KGM_PIN_EXPECTED_IP is not set to the address pinned on GE")
        return 2
    chat_ids = parse_chat_ids(os.environ.get("KGM_PIN_NOTIFY_CHAT_IDS"))
    token = os.environ.get("TURKEYBOT_TOKEN", "")
    state_path = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/kgm-pin-watch").split(":")[0]) / "state.json"

    answers = [dig(resolver) for resolver in PUBLIC_RESOLVERS]
    agreed = consensus(answers)
    upstream = dig(UPSTREAM_RESOLVER)
    relay_ok, relay_detail = asyncio.run(relay_probe(repo))
    status, message = decide(expected, agreed, relay_ok, relay_detail, upstream)

    now = datetime.now(timezone.utc)
    agree_n = sum(1 for a in answers if agreed is not None and a == (agreed,))
    print(
        f"{now:%F %T} UTC kgm-pin-watch status={status}: public={agreed or 'none'} ({agree_n}/{len(answers)}) "
        f"pinned={expected} relay={'ok' if relay_ok else 'FAIL'} cloudflare={','.join(upstream) or 'fail'} | {message}"
    )

    state = load_state(state_path)
    previous = state.status
    notify = should_notify(state, status, now.timestamp())
    texts = []
    if notify:
        texts.append(format_message(status, message, now, previous=previous))
    if args.test_message:
        texts.append(
            f"🧪 ProtocolTRbot: проверка канала уведомлений kgm-pin-watch (таймер установлен). "
            f"Сейчас: {_ICON[status]} {message}"
        )
    if args.dry_run:
        if texts:
            print("dry run, would send:\n" + "\n---\n".join(texts))
        return _EXIT[status]

    notified = not notify  # nothing due counts as done
    if texts:
        if not token or not chat_ids:
            print("kgm-pin-watch: TURKEYBOT_TOKEN or KGM_PIN_NOTIFY_CHAT_IDS missing, nothing sent")
        else:
            for index, text in enumerate(texts):
                delivered = send_telegram(token, chat_ids, text)
                print(f"telegram: delivered to {delivered}/{len(chat_ids)}")
                if notify and index == 0 and delivered:
                    notified = True
    if notify and notified:
        state.last_notified_at = now.timestamp()
    if notified:
        # An undelivered notification keeps the previous status, so the next run tries again.
        state.status = status
    save_state(state_path, state)
    return _EXIT[status]


if __name__ == "__main__":
    sys.exit(main())
