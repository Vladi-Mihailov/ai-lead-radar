"""Telegram delivery through a persistent outbox: a message survives a Telegram outage or a monitor restart."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta

from .state import State

log = logging.getLogger(__name__)
TG_LIMIT = 4000
BACKOFF = [timedelta(minutes=m) for m in (1, 2, 5, 10, 30, 60)]
GIVE_UP_AFTER = timedelta(hours=48)


class TelegramError(Exception):
    def __init__(self, message: str, *, permanent: bool = False, retry_after: int | None = None):
        super().__init__(message)
        self.permanent = permanent
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str, chat_id: str | int, timeout: float = 20.0,
                 opener: Callable[..., object] = urllib.request.urlopen):
        self._base = f"https://api.telegram.org/bot{token}"
        self._token = token
        self.chat_id = str(chat_id)
        self._timeout = timeout
        self._open = opener

    def call(self, method: str, params: dict) -> dict:
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(f"{self._base}/{method}", data=data)
        timeout = max(self._timeout, int(params.get("timeout", 0)) + 10)  # long polling outlives the default
        try:
            with self._open(req, timeout=timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read())
            except Exception:  # noqa: BLE001
                body = {"description": f"HTTP {exc.code}"}
            retry = (body.get("parameters") or {}).get("retry_after")
            raise TelegramError(str(body.get("description", exc.code)), permanent=exc.code in (400, 401, 403, 404),
                                retry_after=retry) from None
        except Exception as exc:  # noqa: BLE001 - transport problem, retry later
            raise TelegramError(f"{type(exc).__name__}: {exc}".replace(self._token, "***")) from None
        if not body.get("ok"):
            raise TelegramError(str(body.get("description")))
        return body["result"]

    def send(self, text: str, chat_id: str | None = None) -> None:
        self.call("sendMessage", {"chat_id": chat_id or self.chat_id, "text": text,
                                  "disable_web_page_preview": "true"})


def split(text: str, limit: int = TG_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


class Outbox:
    def __init__(self, state: State, now: Callable[[], datetime]):
        self.state = state
        self._now = now

    def __call__(self, text: str) -> None:  # engine.send
        for part in split(text):
            self.state.enqueue(part, self._now())

    def flush(self, tg: Telegram | None, now: datetime) -> tuple[int, int]:
        """Returns (sent, failed). Stops at the first transport failure to keep the order of messages."""
        sent = failed = 0
        for msg_id, text, attempts, created in self.state.due_outbox(now):
            if tg is None:
                break
            try:
                tg.send(text)
            except TelegramError as exc:
                failed += 1
                if exc.permanent or now - created > GIVE_UP_AFTER:
                    log.error("telegram: dropping message %s: %s", msg_id, exc)
                    self.state.outbox_drop(msg_id, str(exc))
                    continue
                delay = timedelta(seconds=exc.retry_after) if exc.retry_after else BACKOFF[min(attempts, len(BACKOFF) - 1)]
                self.state.outbox_failed(msg_id, now + delay, str(exc))
                log.warning("telegram: send failed (%s), retry in %s", exc, delay)
                break
            self.state.outbox_sent(msg_id, now)
            sent += 1
        return sent, failed
