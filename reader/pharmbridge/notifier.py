"""Уведомление сотрудников о новых обращениях «ФармМост» (процесс админ-бота).

Раз в poll_seconds читает fm_contact с id больше последнего уведомлённого и
шлёт менеджерам (если не заданы — доверенным администраторам) короткое
сообщение: номер, препарат, вопрос, язык — БЕЗ контакта; кнопка открывает
карточку (контакт виден только ответственному). Последний id — в fm_state:
перезапуск не повторяет уведомления. При первом запуске старые обращения
не рассылаются. Каждая проверка заодно стирает истёкшие контакты (срок
хранения не зависит от того, запущен ли клиентский бот).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timezone

from reader.pharmbridge import analytics as an
from reader.pharmbridge.storage import PharmBridgeStore

logger = logging.getLogger(__name__)

STATE_LAST = "notified_contact_id"


class PharmBridgeNotifier:
    def __init__(self, store: PharmBridgeStore, send: Callable[[int, object], Awaitable[None]],
                 recipients: Iterable[int], *, title: str, drug_name: Callable[[str], str],
                 card_callback: Callable[[int], bytes], poll_seconds: int = 60, reply_factory=None,
                 clock: Callable[[], datetime] | None = None):
        self._store = store
        self._send = send
        self._recipients = tuple(dict.fromkeys(int(r) for r in recipients))
        self._title = title
        self._drug_name = drug_name
        self._card = card_callback
        self._poll = poll_seconds
        if reply_factory is None:
            from reader.inviter_admin_bot.conversation import BotReply
            reply_factory = BotReply
        self._reply = reply_factory
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _last(self) -> int:
        value = self._store.get_state(STATE_LAST)
        if value is None:
            latest = self._store.contacts_after(0, limit=1_000_000)
            last = latest[-1].id if latest else 0
            self._store.set_state(STATE_LAST, str(last))
            return last
        return int(value)

    async def check_once(self) -> int:
        # Срок хранения контактов соблюдается и без клиентского бота: процесс
        # админ-бота стирает истёкшие контакты при каждой проверке.
        self._store.purge_expired(self._clock())
        last = self._last()
        sent = 0
        for c in self._store.contacts_after(last):
            if not c.active:            # отозвана / закрыта до проверки — не «новое обращение»
                self._store.set_state(STATE_LAST, str(c.id))
                continue
            text = (f"{self._title}\n📥 Новое обращение #{c.id}"
                    + (" · 🧪 тест" if c.is_test else "")
                    + f"\n{self._drug_name(c.drug)} · {an.KIND_LABELS.get(c.question, c.question)} · "
                    f"язык {(c.lang or '—').upper()}\nКонтакт — в карточке, после «🙋 Взять себе».")
            reply = self._reply(text=text, inline_rows=[[("📇 Открыть", self._card(c.id))]])
            for recipient in self._recipients:
                try:
                    await self._send(recipient, reply)
                except Exception as exc:  # noqa: BLE001 — один недоступный получатель не мешает остальным
                    logger.warning("ФармМост: уведомление не доставлено (%s)", type(exc).__name__)
            self._store.set_state(STATE_LAST, str(c.id))
            sent += 1
        return sent

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check_once()
            except Exception as exc:  # noqa: BLE001 — БД занята — попробуем в следующий раз
                logger.warning("ФармМост: проверка новых обращений не удалась (%s)", type(exc).__name__)
            await asyncio.sleep(self._poll)
