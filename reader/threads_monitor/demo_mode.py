"""Демонстрационный режим раздела «💊 Медицина | Тбилиси» в СУЩЕСТВУЮЩЕМ
админ-боте (отдельные боты не создаются).

Доступен только администраторам раздела. Администратор включает демо в
«⚙️ Настройки» → «🧪 Демо-режим»; синтетические карточки приходят только
тем администраторам, кто включил демо (не операторам и не в рабочие
карточки). Каждая карточка помечена «🧪 ТЕСТ», кнопки — в пространстве thd_,
которое рабочий диспетчер не принимает.

Данные — отдельная БД data/threads_operator_demo/demo.db: рабочая очередь,
Threads API и токен не используются. Обсуждения — 20 выдуманных публикаций
на русском, английском и грузинском (+4 «шумовые», которые фильтр не
пропускает). Они проходят настоящий классификатор и фильтр очереди; ссылка
«Открыть публикацию» ведёт на страницу бренда @pharmmosttbilisi (?demo=N),
а не на чужие аккаунты. Сроки сокращены: автовозврат 10 мин, предупреждение
за 3 мин.

При operator_queue.delivery: user_account демо показывает ту же схему, что и
рабочий режим: сначала уведомление «🧪 ТЕСТ · 💊 Медицина | Обсуждение №…» со
ссылкой «🔗 Открыть карточку» (в рабочем режиме его присылает пользовательский
аккаунт ai-lead-radar в диалог с Telegram-лидами; в демо — сам бот, потому что
рабочий аккаунт для тестов не используется), по ссылке — карточка с кнопками."""

import asyncio
import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reader.threads_monitor import coverage as cov
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import DELIVERY_BOT, DELIVERY_USER_ACCOUNT, ROLE_ADMIN, ThreadsMonitorConfig
from reader.threads_monitor.lead_feed import ThreadsLeadFeed
from reader.threads_monitor.factory import build_classifier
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
STATE_MEMBERS = "demo_members"
BATCH = 5


def demo_config(base: ThreadsMonitorConfig, data_dir: Path, *, operators=(), feed: bool = True) -> ThreadsMonitorConfig:
    """Конфигурация демо: своя БД, без токена Threads, очередь включена,
    test_mode (метка «🧪 ТЕСТ», кнопки thd_), короткие сроки.
    operators — [(id, подпись)] администраторов, включивших демо;
    feed=False — уведомление-ссылку отправить нечем: карточки присылает бот."""
    ops = tuple(operators)
    delivery = base.operator_queue.delivery if feed else DELIVERY_BOT
    q = replace(
        base.operator_queue, enabled=True, direction=DIRECTION, take_timeout_minutes=10, warn_before_minutes=3,
        backlog_alert_minutes=15, poll_seconds=5, link_ttl_hours=1, test_mode=True,
        operators=ops, admins=tuple(uid for uid, _ in ops), delivery=delivery, deep_link_bot="",
    )
    token = replace(base.api.token, file=data_dir / "no_token.json", env_var="THREADS_DEMO_TOKEN_UNSET",
                    expires_at_env_var="THREADS_DEMO_TOKEN_EXPIRES_UNSET")
    return replace(
        base, operator_queue=q, api=replace(base.api, token=token),
        storage=replace(base.storage, db_file=data_dir / "demo.db"),
    )


class DemoMode:
    """Демо внутри процесса админ-бота: своя БД и свой диспетчер (test_mode)."""

    def __init__(self, base: ThreadsMonitorConfig, data_dir: Path, send, edit, *,
                 clock: Callable[[], datetime] | None = None, back_row=None, send_html=None):
        """send_html(chat_id, html) → message id: уведомление-ссылка (режим
        user_account); без него карточки присылает бот, как в режиме bot."""
        if Path(data_dir).name != "threads_operator_demo":
            raise ValueError("демо-данные — только в папке data/threads_operator_demo")
        self._base = base
        self.data_dir = Path(data_dir)
        self._send = send
        self._edit = edit
        self._send_html = send_html
        # @username админ-бота для ссылки «🔗 Открыть карточку» (main.py
        # выставляет после запуска бота). Пока его нет — карточки присылает
        # сам бот, как в режиме bot: демо не молчит.
        self._bot_username: str | None = None
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._back_row = back_row
        self._lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()
        self._open()

    @property
    def bot_username(self) -> str | None:
        return self._bot_username

    @bot_username.setter
    def bot_username(self, value: str | None) -> None:
        self._bot_username = value or None
        self._rebuild()

    # ---- состояние ----

    def _open(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.repo = ThreadsRepository(self.data_dir / "demo.db", timezone_name=self._base.timezone)
        self.repo.set_state(cov.STATE_DEMO, "1")
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)
        self._rebuild()

    def _rebuild(self) -> None:
        members = self.members()
        self.cfg = demo_config(self._base, self.data_dir, operators=members,
                               feed=self._send_html is not None and bool(self._bot_username))
        self.dispatcher = oq.OperatorQueueDispatcher(
            self.store, self.cfg.operator_queue, self._send, self._edit, clock=self.clock, back_row=self._back_row,
        )
        self.feed = None
        if self.feed_mode:
            self.feed = ThreadsLeadFeed(self.store, self.cfg.operator_queue, self._send_html, clock=self.clock,
                                        bot_username=lambda: self._bot_username, gap_seconds=0)
            self.feed.set_targets({uid: uid for uid, _ in members})
        d = self.cfg.direction(DIRECTION)
        self.processor = DirectionProcessor(
            d.id, build_classifier(self.cfg, d), self.repo, b"threads-demo-salt",
            queue_intake=oq.QueueIntake(self.store, self.cfg.operator_queue),
        )

    @property
    def feed_mode(self) -> bool:
        return self.cfg.operator_queue.delivery == DELIVERY_USER_ACCOUNT

    def close(self) -> None:
        self.repo.close()

    def members(self) -> list[tuple[int, str]]:
        raw = self.repo.get_state(STATE_MEMBERS)
        try:
            return [(int(uid), str(label)) for uid, label in json.loads(raw or "[]")]
        except (ValueError, TypeError):
            return []

    def is_on(self, user_id: int) -> bool:
        return any(uid == user_id for uid, _ in self.members())

    def _save_members(self, members: list[tuple[int, str]]) -> None:
        self.repo.set_state(STATE_MEMBERS, json.dumps(members, ensure_ascii=False))
        self._rebuild()

    @staticmethod
    def allowed(base: ThreadsMonitorConfig, user_id: int, *, trusted: bool) -> bool:
        """Демо — только администраторам раздела (или доверенным администраторам бота)."""
        return trusted or base.operator_queue.role(user_id) == ROLE_ADMIN

    # ---- действия администратора ----

    async def enable(self, user_id: int, label: str) -> str:
        async with self._lock:
            members = [m for m in self.members() if m[0] != user_id] + [(user_id, label)]
            self._save_members(members)
            queued = await self._seed(BATCH) if self._next() == 0 else 0
        await self.check_once()
        how = ("Сначала приходит уведомление со ссылкой «🔗 Открыть карточку» — в рабочем режиме его присылает "
               "аккаунт ai-lead-radar в диалог с Telegram-лидами, в демо — бот; по ссылке — карточка с кнопками. "
               if self.feed_mode else "")
        return (f"🧪 Демо-режим включён. Тестовые сообщения («🧪 ТЕСТ») приходят только вам"
                f"{' и другим администраторам, включившим демо' if len(members) > 1 else ''}. {how}"
                f"Добавлено обсуждений: {queued}, осталось в наборе: {self.remaining()}. "
                "Возврат в очередь без отметки — через 10 мин, предупреждение — за 3 мин.")

    async def more(self, user_id: int) -> str:
        async with self._lock:
            if not self.is_on(user_id):
                return "Сначала включите демо-режим."
            queued = await self._seed(BATCH)
        await self.check_once()
        if not queued and not self.remaining():
            return "🧪 Набор из 20 тестовых обсуждений исчерпан — «🔄 Начать заново»."
        return f"🧪 Добавлено тестовых обсуждений: {queued}, осталось: {self.remaining()}."

    async def reset(self, user_id: int) -> str:
        async with self._lock:
            members = self.members()
            self.close()
            for name in ("demo.db", "demo.db-wal", "demo.db-shm"):
                (self.data_dir / name).unlink(missing_ok=True)
            self._open()
            if members:
                self._save_members(members)
            queued = await self._seed(BATCH) if self.is_on(user_id) else 0
        await self.check_once()
        return f"🧪 Демо начато заново: {queued} тестовых обсуждений. Старые тестовые карточки больше не работают."

    async def disable(self, user_id: int) -> str:
        async with self._lock:
            self._save_members([m for m in self.members() if m[0] != user_id])
        return "🧪 Демо-режим выключен для вас: тестовые карточки больше не придут."

    # ---- кнопки и фоновая проверка ----

    async def handle_callback(self, data: bytes | None, user_id: int, *, message_id: int | None = None):
        if not self.is_on(user_id):
            return oq.ActionResult(False, "🧪 Демо-режим выключен — включите его в «⚙️ Настройки».")
        return await self.dispatcher.handle_callback(data, user_id, message_id=message_id)

    async def open_card(self, payload: str | None, user_id: int):
        """Ссылка «🔗 Открыть карточку» из тестового уведомления (/start thd_v_<id>)."""
        if not self.is_on(user_id):
            return oq.ActionResult(False, "🧪 Демо-режим выключен — включите его в «⚙️ Настройки».")
        return await self.dispatcher.open_card(payload, user_id)

    async def check_once(self) -> int:
        if not self.members():
            return 0
        # enable/more/reset и run_forever не проверяют одновременно: иначе
        # тестовое уведомление могло бы уйти дважды.
        async with self._check_lock:
            dispatcher, feed = self.dispatcher, self.feed
            sent = await dispatcher.check_once()
            if feed is not None:
                sent += await feed.check_once()
            return sent

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check_once()
            except Exception as exc:  # noqa: BLE001 — демо не должно мешать боту
                logger.warning("демо-режим: проверка не удалась (%s)", type(exc).__name__)
            await asyncio.sleep(self.cfg.operator_queue.poll_seconds)

    # ---- синтетические обсуждения ----

    def _next(self) -> int:
        return int(self.repo.get_state(STATE_NEXT) or 0)

    def remaining(self) -> int:
        return len(DEMO_POSTS) - self._next()

    async def _seed(self, count: int) -> int:
        now = self.clock()
        start = self._next()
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


def wipe(data_dir: Path) -> None:
    """Удалить демо-данные целиком (только папку демо)."""
    if Path(data_dir).name != "threads_operator_demo":
        raise ValueError("ожидается папка data/threads_operator_demo")
    shutil.rmtree(data_dir, ignore_errors=True)
