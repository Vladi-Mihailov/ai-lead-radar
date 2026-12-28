"""Уведомления администратору: ежедневный отчёт и остановки сбора.

- LogNotifier — только в лог (локальная разработка, transport: log);
- BotApiNotifier — Telegram Bot API sendMessage (transport: bot_api), токен
  бота из окружения (notifications.bot_token_env_var — существующий админ-бот,
  INVITER_ADMIN_BOT_TOKEN). Получатель должен заранее
  открыть диалог с этим ботом (/start), иначе Telegram вернёт 403.

Отправляются только агрегаты и служебные статусы — никаких текстов
публикаций. Получатели проверяются по белому списку
notifications.allowed_recipient_ids. Токен бота в лог не попадает (URL
запроса не логируется, httpx заглушен в api_client).
"""

import logging
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class Notifier(Protocol):
    async def send(self, recipient_id: int, text: str) -> bool: ...


class LogNotifier:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send(self, recipient_id: int, text: str) -> bool:
        self.sent.append((recipient_id, text))
        logger.info("threads notify → %s:\n%s", recipient_id, text)
        return True


class BotApiNotifier:
    def __init__(self, http: httpx.AsyncClient, token: str, allowed: tuple[int, ...]):
        if not token:
            raise ValueError("пустой токен бота уведомлений")
        self._http = http
        self._token = token
        self._allowed = frozenset(allowed)

    async def send(self, recipient_id: int, text: str) -> bool:
        if recipient_id not in self._allowed:
            logger.warning("threads notify: получатель %s не в белом списке — пропуск", recipient_id)
            return False
        try:
            response = await self._http.post(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                json={"chat_id": recipient_id, "text": text[:4000], "disable_web_page_preview": True},
                timeout=20,
            )
        except httpx.HTTPError as exc:
            logger.warning("threads notify: сеть (%s)", type(exc).__name__)
            return False
        if response.status_code != 200:
            logger.warning("threads notify: Telegram status=%s для %s", response.status_code, recipient_id)
            return False
        return True


async def notify_all(notifier: Notifier, recipients: tuple[int, ...], text: str) -> int:
    sent = 0
    for rid in recipients:
        if await notifier.send(rid, text):
            sent += 1
    return sent
