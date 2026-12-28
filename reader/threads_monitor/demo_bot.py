"""Изолированный демо-бот рабочего места операторов («💊 Медицина | Тбилиси»).

Отдельный тестовый Telegram-бот (токен THREADS_DEMO_BOT_TOKEN, создаёт
владелец у BotFather) с тем же интерфейсом, что и раздел в админ-боте:
ThreadsController (меню, списки, история, статистика, Excel, настройки) +
OperatorQueueDispatcher (карточки, взятие, возврат, предупреждение,
результат). Работает через Telegram Bot API (long polling, httpx) и
собственную БД data/threads_operator_demo/ — production-бот, его БД и Threads API не
используются.

Обсуждения — 20 выдуманных публикаций на русском, английском и грузинском
(+4 «шумовые», которые фильтр не пропускает). Они проходят настоящий
классификатор и фильтр очереди; ссылка «Открыть публикацию» ведёт на
страницу бренда @pharmmosttbilisi (?demo=N), а не на чужие аккаунты.
Сначала приходит 8 карточек, затем по одной раз в drip_seconds; команды
участников: /demo_more (+3), /demo_reset (только администратор), /demo_help.

Токен бота не логируется: ошибки Bot API пишутся только типом исключения."""

import asyncio
import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.conversation import BotReply
from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
from reader.inviter_admin_bot.texts import ACCESS_DENIED_TEXT, CANCEL_BUTTON_LABEL
from reader.inviter_admin_bot.threads_controller import ThreadsController
from reader.threads_monitor import coverage as cov
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import ROLE_ADMIN, ThreadsMonitorConfig
from reader.threads_monitor.factory import build_classifier
from reader.threads_monitor.panel import ThreadsPanelService
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost
from reader.threads_monitor.storage import ThreadsRepository

logger = logging.getLogger(__name__)

DIRECTION = "medicine_tbilisi"
DEMO_LINK = "https://www.threads.com/@pharmmosttbilisi?demo={n}"
# (текст, минут назад опубликовано). Все выдуманы; авторов нет.
DEMO_POSTS: tuple[tuple[str, int], ...] = (
    ("Где в Тбилиси купить Седжаро?", 4),
    ("Кто-нибудь видел Тирзетту в аптеках Тбилиси?", 7),
    ("Where can I buy Ozempic in Tbilisi?", 3),
    ("სად ვიყიდო ოზემპიკი თბილისში?", 9),
    ("Ищу Мунджаро в Тбилиси.", 12),
    ("Кто может привезти Семавик в Тбилиси?", 15),
    ("Does any pharmacy in Tbilisi have Mounjaro in stock?", 6),
    ("რა ღირს ვეგოვი თბილისში?", 20),
    ("Где заказать Оземпик в Тбилиси?", 2),
    ("В какой аптеке Тбилиси есть Квинсента?", 5),
    ("How much is Wegovy in Tbilisi?", 8),
    ("ვინ ჩამოიტანს საქსენდას თბილისში?", 11),
    ("Сколько стоит Вегови в Тбилиси?", 3),
    ("Подскажите, где в Ваке найти Саксенду?", 6),
    ("Looking for tirzepatide in Tbilisi, any pharmacy?", 4),
    ("მუნჯარო სად არის თბილისის აფთიაქებში?", 10),
    ("Есть ли тирзепатид в аптеках Сабуртало?", 7),
    ("Anyone flying to Tbilisi who could bring Saxenda?", 13),
    ("სემაგლუტიდი სად იყიდება ვაკეში?", 5),
    ("Где купить семаглутид в Тбилиси, нужен срочно", 2),
)
# Не должны стать карточками: продавец, другой город, личный опыт, вопрос уже решён.
NOISE_POSTS: tuple[str, ...] = (
    "Продаю Оземпик в Тбилиси, пишите в лс",
    "Ищу Мунджаро в Батуми",
    "Колю Семавик второй месяц, минус 5 кг",
    "Уже нашла Седжаро в Тбилиси, спасибо всем!",
)
STATE_NEXT = "demo_next_post"
STATE_OFFSET = "demo_update_offset"
HELP = (
    "🧪 Демо рабочего места операторов «💊 Медицина | Тбилиси».\n"
    "Все обсуждения выдуманы (RU/EN/KA), «🔗 Открыть публикацию» ведёт на страницу бренда, а не к авторам.\n\n"
    "Карточки приходят сами: сначала 8, затем по одной. Проверьте: 🙋 Взять в работу → 🔗 Открыть публикацию → "
    "✅ Ответ предоставлен; ⏭ Пропустить; 🔄 Вернуть в очередь; взять одну карточку вдвоём; списки, историю, "
    "статистику и Excel в разделе.\n"
    "Команды: /demo_more — ещё 3 обсуждения; /demo_reset — начать заново (администратор); /demo_help — эта справка."
)


def demo_config(base: ThreadsMonitorConfig, data_dir: Path, *, operators=None) -> ThreadsMonitorConfig:
    """Конфигурация демо: своя БД, без токена Threads, очередь включена,
    короткие сроки (автовозврат 10 мин, предупреждение за 3 мин)."""
    q = replace(
        base.operator_queue, enabled=True, direction=DIRECTION, take_timeout_minutes=10, warn_before_minutes=3,
        backlog_alert_minutes=15, poll_seconds=5,
    )
    if operators is not None:
        q = replace(q, operators=tuple((uid, label) for uid, label, _r in operators),
                    admins=tuple(uid for uid, _l, role in operators if role == ROLE_ADMIN))
    token = replace(base.api.token, file=data_dir / "no_token.json", env_var="THREADS_DEMO_TOKEN_UNSET",
                    expires_at_env_var="THREADS_DEMO_TOKEN_EXPIRES_UNSET")
    return replace(
        base, admin_panel_enabled=True, operator_queue=q, api=replace(base.api, token=token),
        storage=replace(base.storage, db_file=data_dir / "demo.db"),
    )


class BotApiError(Exception):
    pass


class BotApi:
    """Минимальный клиент Telegram Bot API. URL с токеном нигде не логируется."""

    def __init__(self, http: httpx.AsyncClient, token: str, *, base_url: str = "https://api.telegram.org"):
        self._http = http
        self._url = f"{base_url}/bot{token}/"

    async def call(self, method: str, *, http_timeout: float = 30.0, **params):
        try:
            response = await self._http.post(self._url + method, json=params, timeout=http_timeout)
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 — исключение httpx содержит URL с токеном: только тип
            raise BotApiError(f"{method}: {type(exc).__name__}") from None
        if not payload.get("ok"):
            raise BotApiError(f"{method}: {payload.get('error_code')} {str(payload.get('description'))[:120]}")
        return payload.get("result")

    async def send_document(self, chat_id: int, filename: str, content: bytes, caption: str, markup) -> dict:
        data = {"chat_id": str(chat_id), "caption": caption[:1024]}
        if markup:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        try:
            response = await self._http.post(self._url + "sendDocument", data=data,
                                             files={"document": (filename, content)}, timeout=60.0)
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            raise BotApiError(f"sendDocument: {type(exc).__name__}") from None
        if not payload.get("ok"):
            raise BotApiError(f"sendDocument: {payload.get('error_code')}")
        return payload.get("result")


def inline_markup(rows) -> dict | None:
    keyboard = []
    for row in rows or []:
        buttons = []
        for label, data in row:
            if isinstance(data, str):
                buttons.append({"text": label, "url": data})
            else:
                buttons.append({"text": label, "callback_data": data.decode("ascii")})
        if buttons:
            keyboard.append(buttons)
    return {"inline_keyboard": keyboard} if keyboard else None


def reply_markup(reply: BotReply, menu: tuple[str, ...]) -> tuple[dict | None, bool]:
    """(разметка, можно ли редактировать сообщение этим ответом)."""
    if reply.text == ACCESS_DENIED_TEXT:
        return {"remove_keyboard": True}, False
    if reply.inline_rows is not None:
        return inline_markup(reply.inline_rows), True
    if reply.show_cancel_button:
        return {"keyboard": [[{"text": CANCEL_BUTTON_LABEL}]], "resize_keyboard": True}, False
    labels = reply.member_menu if reply.member_menu is not None else (menu if reply.show_main_menu else None)
    if labels is not None:
        return {"keyboard": [[{"text": label}] for label in labels], "resize_keyboard": True}, False
    return None, True


class DemoBot:
    def __init__(self, cfg: ThreadsMonitorConfig, api: BotApi, data_dir: Path, *,
                 clock: Callable[[], datetime] | None = None, initial: int = 8, drip_seconds: int = 90):
        self.cfg = cfg
        self.api = api
        self.data_dir = Path(data_dir)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.initial = initial
        self.drip_seconds = drip_seconds
        self._open()

    # ---- состояние ----

    def _open(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.repo = ThreadsRepository(self.cfg.resolve(self.cfg.storage.db_file), timezone_name=self.cfg.timezone)
        self.repo.set_state(cov.STATE_DEMO, "1")
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)
        self.states = AdminBotConversationStateRepository(self.data_dir / "states.db")
        self.panel = ThreadsPanelService(self.cfg, self.repo, clock=self.clock)
        self.controller = ThreadsController(self.panel, self.states, is_trusted=lambda _uid: False)
        self.dispatcher = oq.OperatorQueueDispatcher(
            self.store, self.cfg.operator_queue, self._send_card, self._edit_card, clock=self.clock,
            back_row=[("⬅️ В раздел", cb.home(DIRECTION))],
        )
        d = self.cfg.direction(DIRECTION)
        self.processor = DirectionProcessor(
            d.id, build_classifier(self.cfg, d), self.repo, b"threads-demo-salt",
            queue_intake=oq.QueueIntake(self.store, self.cfg.operator_queue),
        )

    def close(self) -> None:
        self.states.close()
        self.repo.close()

    async def reset(self) -> None:
        offset = self.repo.get_state(STATE_OFFSET)
        self.close()
        for name in ("demo.db", "demo.db-wal", "demo.db-shm", "states.db"):
            path = self.data_dir / name
            if path.exists():
                path.unlink()
        self._open()
        if offset:
            self.repo.set_state(STATE_OFFSET, offset)

    def menu(self) -> tuple[str, ...]:
        return tuple(self.controller.menu_labels())

    # ---- синтетические обсуждения ----

    async def seed(self, count: int) -> int:
        """Ещё count обсуждений (по кругу не идёт: максимум 20). На первом
        вызове — также шумовые публикации, которые фильтр отсекает."""
        now = self.clock()
        start = int(self.repo.get_state(STATE_NEXT) or 0)
        if start == 0:
            noise = [ThreadsPost(id=f"demo-noise-{i}", text=text, timestamp=now - timedelta(minutes=10 + i),
                                 permalink=DEMO_LINK.format(n=900 + i)) for i, text in enumerate(NOISE_POSTS)]
            await self.processor.process(noise, query_key="demo", now=now)
        batch = []
        for i in range(start, min(start + count, len(DEMO_POSTS))):
            text, minutes = DEMO_POSTS[i]
            batch.append(ThreadsPost(id=f"demo-{i + 1}", text=text, timestamp=now - timedelta(minutes=minutes),
                                     permalink=DEMO_LINK.format(n=i + 1)))
        if not batch:
            return 0
        stats = await self.processor.process(batch, query_key="demo", now=now)
        self.repo.set_state(STATE_NEXT, str(start + len(batch)))
        return stats.queued

    def remaining(self) -> int:
        return len(DEMO_POSTS) - int(self.repo.get_state(STATE_NEXT) or 0)

    # ---- отправка ----

    async def _send_card(self, chat_id: int, text: str, rows) -> int:
        result = await self.api.call("sendMessage", chat_id=chat_id, text=text, reply_markup=inline_markup(rows),
                                     disable_web_page_preview=True)
        return int(result["message_id"])

    async def _edit_card(self, chat_id: int, message_id: int, text: str, rows) -> None:
        await self.api.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                            reply_markup=inline_markup(rows) or {"inline_keyboard": []},
                            disable_web_page_preview=True)

    async def _send_reply(self, chat_id: int, reply: BotReply, *, edit_message_id: int | None = None) -> None:
        markup, editable = reply_markup(reply, self.menu())
        if reply.document is not None:
            filename, content = reply.document
            await self.api.send_document(chat_id, filename, content, reply.text, markup)
            return
        if edit_message_id is not None and editable:
            try:
                await self.api.call("editMessageText", chat_id=chat_id, message_id=edit_message_id, text=reply.text,
                                    reply_markup=markup or {"inline_keyboard": []}, disable_web_page_preview=True)
                return
            except BotApiError as exc:
                logger.info("демо: сообщение не отредактировано (%s), отправляю новое", exc)
        params = {"chat_id": chat_id, "text": reply.text, "disable_web_page_preview": True}
        if markup:
            params["reply_markup"] = markup
        await self.api.call("sendMessage", **params)

    # ---- входящие ----

    async def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            await self._on_callback(update["callback_query"])
        elif "message" in update:
            await self._on_message(update["message"])

    async def _on_message(self, message: dict) -> None:
        chat = message.get("chat") or {}
        sender = (message.get("from") or {}).get("id")
        text = (message.get("text") or "").strip()
        if chat.get("type") != "private" or sender is None or not text:
            return
        uid = int(sender)
        role = self.controller.role(uid)
        if text.startswith("/demo_"):
            await self._command(uid, text.split()[0], role)
            return
        reply = self.controller.handle_member_text(text, chat_id=uid, telegram_user_id=uid)
        if text == "/start" and role is not None:
            reply = replace(reply, text=HELP)
        await self._send_reply(uid, reply)

    async def _command(self, uid: int, command: str, role: str | None) -> None:
        if role is None:
            await self._send_reply(uid, BotReply(text=ACCESS_DENIED_TEXT))
            return
        if command == "/demo_more":
            added = await self.seed(3)
            await self.dispatcher.check_once()
            text = (f"➕ Добавлено обсуждений: {added}. Осталось в запасе: {self.remaining()}."
                    if added else "Запас из 20 демо-обсуждений исчерпан — /demo_reset начнёт заново.")
        elif command == "/demo_reset":
            if role != ROLE_ADMIN:
                text = "🔒 Начать демо заново может администратор раздела."
            else:
                await self.reset()
                await self.seed(self.initial)
                await self.dispatcher.check_once()
                text = "🔄 Демо начато заново: очередь, история и статистика очищены, пришли новые карточки."
        else:
            text = HELP
        await self._send_reply(uid, BotReply(text=text, member_menu=self.menu()))

    async def _on_callback(self, query: dict) -> None:
        uid = int((query.get("from") or {}).get("id"))
        data = (query.get("data") or "").encode("ascii", "replace")
        message = query.get("message") or {}
        message_id = message.get("message_id")
        chat_id = int((message.get("chat") or {}).get("id", uid))
        if oq.is_queue_callback(data):
            result = await self.dispatcher.handle_callback(data, uid, message_id=message_id)
            await self._answer(query, result.toast, alert=not result.ok)
            if result.text is not None and message_id is not None:
                try:
                    await self._edit_card(chat_id, message_id, result.text, result.rows or [])
                except BotApiError as exc:
                    logger.info("демо: нажатое сообщение не обновлено (%s)", exc)
            return
        reply = self.controller.handle_callback(data, chat_id=chat_id, telegram_user_id=uid)
        if reply is None:
            await self._answer(query, "Неизвестная или устаревшая кнопка", alert=True)
            return
        await self._answer(query, "")
        await self._send_reply(chat_id, reply, edit_message_id=message_id)

    async def _answer(self, query: dict, text: str, *, alert: bool = False) -> None:
        try:
            params = {"callback_query_id": query["id"]}
            if text:
                params.update(text=text[:190], show_alert=alert)
            await self.api.call("answerCallbackQuery", **params)
        except BotApiError as exc:
            logger.info("демо: ответ на кнопку не отправлен (%s)", exc)

    # ---- циклы ----

    async def poll_once(self, timeout: int = 25) -> int:
        offset = int(self.repo.get_state(STATE_OFFSET) or 0)
        updates = await self.api.call(
            "getUpdates", http_timeout=timeout + 10.0, offset=offset, timeout=timeout,
            allowed_updates=["message", "callback_query"],
        )
        for update in updates or []:
            try:
                await self.handle_update(update)
            except Exception as exc:  # noqa: BLE001 — одно сломанное обновление не останавливает бота
                logger.warning("демо: обновление не обработано (%s)", type(exc).__name__)
            self.repo.set_state(STATE_OFFSET, str(int(update["update_id"]) + 1))
        return len(updates or [])

    async def start(self) -> None:
        await self.api.call("deleteWebhook", drop_pending_updates=False)
        await self.api.call("setMyCommands", commands=[
            {"command": "start", "description": "Меню рабочего места"},
            {"command": "demo_more", "description": "Ещё 3 демо-обсуждения"},
            {"command": "demo_reset", "description": "Начать демо заново (администратор)"},
            {"command": "demo_help", "description": "Как проверить"},
        ])
        if int(self.repo.get_state(STATE_NEXT) or 0) == 0:
            await self.seed(self.initial)

    async def _drip(self) -> None:
        while True:
            await asyncio.sleep(self.drip_seconds)
            try:
                if self.remaining():
                    await self.seed(1)
            except Exception as exc:  # noqa: BLE001
                logger.warning("демо: новое обсуждение не добавлено (%s)", type(exc).__name__)

    async def run_forever(self) -> None:
        await self.start()
        tasks = [asyncio.create_task(self.dispatcher.run_forever()), asyncio.create_task(self._drip())]
        try:
            while True:
                try:
                    await self.poll_once()
                except BotApiError as exc:
                    logger.warning("демо: getUpdates — %s; повтор через 5 с", exc)
                    await asyncio.sleep(5)
        finally:
            for task in tasks:
                task.cancel()


def wipe(data_dir: Path) -> None:
    """Удалить демо-данные целиком (только папку демо)."""
    if data_dir.name != "threads_operator_demo":
        raise ValueError("ожидается папка data/threads_operator_demo")
    shutil.rmtree(data_dir, ignore_errors=True)
