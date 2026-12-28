"""Экран и кнопки демо-режима раздела «💊 Медицина | Тбилиси» в
существующем админ-боте (reader/threads_monitor/demo_mode.py).

Только администраторам раздела (роль admin в config/threads_directions.yaml)
и доверенным администраторам бота. Операторы и посторонние получают отказ;
тестовые карточки (thd_) принимает только демо-диспетчер."""

from collections.abc import Callable

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.conversation import BotReply
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.demo_mode import DemoMode

DENIED_TEXT = "🔒 Демо-режим доступен только администраторам раздела."
DISABLED_TEXT = "🧪 Демо-режим недоступен."


class ThreadsDemoUI:
    def __init__(self, demo: DemoMode, *, is_trusted: Callable[[int], bool]):
        self.demo = demo
        self._is_trusted = is_trusted

    @staticmethod
    def is_screen_callback(data: bytes | None) -> bool:
        return cb.is_demo_callback(data)

    @staticmethod
    def is_card_callback(data: bytes | None) -> bool:
        return oq.is_queue_callback(data, test=True)

    def allowed(self, user_id: int) -> bool:
        return DemoMode.allowed(self.demo._base, user_id, trusted=self._is_trusted(user_id))

    def _label(self, user_id: int) -> str:
        return self.demo._base.operator_queue.operator_label(user_id) or "Администратор"

    def screen(self, direction: str, user_id: int, prefix: str = "") -> BotReply:
        on = self.demo.is_on(user_id)
        delivery = ("приходят уведомлением со ссылкой «🔗 Открыть карточку» (как от аккаунта ai-lead-radar "
                    "в рабочем режиме), по ссылке — карточка с кнопками"
                    if self.demo.feed_mode else "приходят карточками")
        lines = [
            "🧪 Демо-режим (ТЕСТ)",
            "",
            "Синтетические обсуждения на русском, английском и грузинском проходят настоящий фильтр "
            f"и {delivery} с пометкой «🧪 ТЕСТ» — только администраторам, включившим демо. "
            "Отдельная база: рабочая очередь, статистика и Threads не затрагиваются.",
            "",
            f"Состояние: {'🟢 включён для вас' if on else '⚪ выключен'} · осталось в наборе: {self.demo.remaining()}",
        ]
        if prefix:
            lines = [prefix, ""] + lines
        if on:
            rows = [[("➕ Ещё 5 обсуждений", cb.demo(direction, "more"))],
                    [("🔄 Начать заново", cb.demo(direction, "reset"))],
                    [("⏹ Выключить демо", cb.demo(direction, "off"))]]
        else:
            rows = [[("▶️ Включить демо", cb.demo(direction, "on"))]]
        rows.append([("⬅️ Назад", cb.view(direction, cb.VIEW_SETTINGS, cb.NO_PERIOD))])
        return BotReply(text="\n".join(lines), inline_rows=rows)

    async def handle_screen(self, data: bytes | None, user_id: int) -> BotReply | None:
        parsed = cb.decode(data)
        if parsed is None or parsed.kind != "demo":
            return None
        back = [[("⬅️ В раздел", cb.home(parsed.direction))]]
        if not self.allowed(user_id):
            return BotReply(text=DENIED_TEXT, inline_rows=back)
        action = parsed.ref
        if action == "on":
            prefix = await self.demo.enable(user_id, self._label(user_id))
        elif action == "more":
            prefix = await self.demo.more(user_id)
        elif action == "reset":
            prefix = await self.demo.reset(user_id)
        elif action == "off":
            prefix = await self.demo.disable(user_id)
        else:
            prefix = ""
        return self.screen(parsed.direction, user_id, prefix)

    async def handle_card(self, data: bytes | None, user_id: int, *, message_id: int | None = None):
        if not self.allowed(user_id):
            return oq.ActionResult(False, DENIED_TEXT)
        return await self.demo.handle_callback(data, user_id, message_id=message_id)

    async def open_card(self, payload: str | None, user_id: int):
        """/start thd_v_<id> — ссылка из тестового уведомления."""
        if not self.allowed(user_id):
            return oq.ActionResult(False, DENIED_TEXT)
        return await self.demo.open_card(payload, user_id)
