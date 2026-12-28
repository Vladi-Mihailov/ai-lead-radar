"""Единая лента уведомлений: обсуждения Threads приходят туда же, куда
Telegram-лиды.

Режим operator_queue.delivery: user_account (config/threads_directions.yaml).
Первичное уведомление о новом обсуждении отправляет СУЩЕСТВУЮЩИЙ
пользовательский аккаунт ai-lead-radar (процесс reader/main.py, тот же
Telethon-клиент, что пересылает Telegram-лиды) — в те же личные диалоги
получателей LEAD_FORWARD_TO:

    💊 Медицина | Обсуждение №125
    ⚫ Источник — Threads
    📍 Тбилиси
    🕐 5 минут назад

    🔗 Открыть карточку      ← ссылка https://t.me/<админ-бот>?start=thq_v_125

Ссылка открывает карточку в существующем админ-боте: там кнопки, роли,
распределение, статистика и история (operator_queue.py). Бот первичных
карточек в этом режиме не рассылает — одно уведомление, один чат. Если
админ-бот всё же работает в режиме bot (не перезапущен после смены
конфигурации), лента молчит и сообщает о несовпадении режимов.

Кому: получатели LEAD_FORWARD_TO, у которых есть роль в направлении очереди
(operator_queue.operators) и не выключены уведомления в «⚙️»; не тем, кто
пропустил карточку. Повторно — только когда карточка вернулась в очередь
(notify_on_return), кроме вернувшего её сотрудника.

Аккаунт общий с пересылкой Telegram-лидов, поэтому темп щадящий: не больше
per_check сообщений за проверку с паузой gap_seconds; при первом включении
старые свободные карточки (старше FIRST_RUN_GRACE) не рассылаются.

Приватность: в сообщении нет текста публикации, препарата, автора и ссылки
на публикацию; в базе (thr_opq_feed) — только номер карточки, id сотрудника
и время. Авторам публикаций ничего не отправляется.

Ошибки ленты не останавливают reader: run_user_account_feed() перехватывает
всё, кроме отмены. FloodWait — пауза всей ленты на указанный срок; обрыв
связи — пауза на минуту; недоступный получатель — повтор через 5, 10, 20,
40, 60 мин. Состояние каждой проверки пишется в thr_opq_meta — его читает
контроль работоспособности (health.py)."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import DELIVERY_BOT, OperatorQueueConfig

logger = logging.getLogger(__name__)

FeedSend = Callable[[Any, str], Awaitable[int | None]]

META_FEED_AT = "feed_at"                    # время последней проверки
META_FEED_STATE = "feed_state"              # состояние последней проверки
META_FEED_SENT_AT = "feed_sent_at"          # последняя успешная отправка
META_FEED_SINCE = "feed_since"              # граница первого включения
META_FEED_FAILING = "feed_failing"          # получателей с ≥3 неудачами подряд
META_FEED_WITHOUT_ROLE = "feed_without_role"  # получателей LEAD_FORWARD_TO без роли
META_BOT_USERNAME = "bot_username"
STATE_OK = "ok"
STATE_NO_BOT = "no_bot_username"
STATE_NO_RECIPIENTS = "no_recipients"
STATE_PAUSED = "paused"
STATE_FAILING = "failing"
STATE_MODE_MISMATCH = "mode_mismatch"
STATE_LABELS = {
    STATE_OK: "уведомления отправляются",
    STATE_NO_BOT: "неизвестен username админ-бота: запустите админ-бот с включённой очередью",
    STATE_NO_RECIPIENTS: "нет получателей: ни у кого из LEAD_FORWARD_TO нет роли в направлении",
    STATE_PAUSED: "пауза по ограничению Telegram",
    STATE_FAILING: "Telegram не принимает уведомления (ни одно не доставлено)",
    STATE_MODE_MISMATCH: "админ-бот работает в режиме bot и сам рассылает карточки — перезапустите его "
                         "с delivery: user_account",
}
_BACKOFF_MINUTES = (5, 10, 20, 40, 60)
FAILING_AFTER = 3                            # неудач подряд у получателя → предупреждение
# Ограничение аккаунта на отправку (не FloodWait с явным сроком) — пауза.
_PEER_FLOOD_PAUSE = timedelta(minutes=30)
_CONNECTION_PAUSE = timedelta(minutes=1)
# Первое включение: карточки старше этого не рассылаются (накопленная очередь).
FIRST_RUN_GRACE = timedelta(minutes=15)
# Повторный резолв ненайденных получателей LEAD_FORWARD_TO, секунды.
RESOLVE_RETRY_SECONDS = (60, 300, 900, 3600)


def _flood_wait(exc: Exception) -> timedelta | None:
    name = type(exc).__name__
    if name in ("FloodWaitError", "FloodPremiumWaitError", "SlowModeWaitError"):
        return timedelta(seconds=max(1, int(getattr(exc, "seconds", 60) or 60)))
    if name == "PeerFloodError":
        return _PEER_FLOOD_PAUSE
    return None


def _connection_error(exc: Exception) -> bool:
    # ConnectionError ⊂ OSError; asyncio.TimeoutError — TimeoutError (3.11+).
    return isinstance(exc, (OSError, asyncio.TimeoutError))


class ThreadsLeadFeed:
    """Отправка первичных уведомлений; состояние — в базе очереди."""

    def __init__(self, store: oq.OperatorQueueStore, cfg: OperatorQueueConfig, send: FeedSend, *,
                 clock: Callable[[], datetime] | None = None, per_check: int = 4,
                 bot_username: Callable[[], str | None] | None = None, gap_seconds: float = 2.0):
        self._store = store
        self._cfg = cfg
        self._send = send
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._per_check = per_check
        self._bot_username = bot_username
        self._gap = gap_seconds
        self._targets: dict[int, Any] = {}
        self._backoff: dict[int, tuple[datetime, int]] = {}
        self._paused_until: datetime | None = None
        self._warned: set[str] = set()
        # Отправлено, но запись в БД не удалась (занята) — не повторять.
        self._sent_mem: set[tuple[int, int, int]] = set()
        self._lock = asyncio.Lock()
        self.last_error: str | None = None

    # ---- получатели ----

    @property
    def targets(self) -> dict[int, Any]:
        return dict(self._targets)

    def set_targets(self, targets: dict[int, Any]) -> None:
        """numeric Telegram id → entity (резолв LEAD_FORWARD_TO). Получатели с
        ролью публикуются для диспетчера («пропущено всеми»), число получателей
        без роли — для контроля работоспособности."""
        self._targets = dict(targets)
        with_role = sorted(uid for uid in self._targets if self._cfg.role(uid) is not None)
        without_role = len(self._targets) - len(with_role)
        self._store.set_meta(oq.META_FEED_RECIPIENTS, ",".join(str(uid) for uid in with_role))
        self._store.set_meta(META_FEED_WITHOUT_ROLE, str(without_role))
        if without_role:
            logger.warning("лента Threads: у %d получател(ей) LEAD_FORWARD_TO нет роли в направлении — "
                           "им уведомления Threads не отправляются", without_role)

    def recipients(self) -> tuple[int, ...]:
        return tuple(uid for uid in self._targets
                     if self._cfg.role(uid) is not None and self._store.notify_enabled(uid))

    def bot_username(self) -> str | None:
        if self._cfg.deep_link_bot:
            return self._cfg.deep_link_bot
        if self._bot_username is not None:
            name = self._bot_username()
            if name:
                return name
        return self._store.meta(META_BOT_USERNAME) or None

    # ---- состояние ----

    def _reachable(self, uid: int, now: datetime) -> bool:
        state = self._backoff.get(uid)
        return state is None or state[0] <= now

    def _failed(self, uid: int, now: datetime) -> None:
        _until, failures = self._backoff.get(uid, (now, 0))
        failures += 1
        delay = _BACKOFF_MINUTES[min(failures, len(_BACKOFF_MINUTES)) - 1]
        self._backoff[uid] = (now + timedelta(minutes=delay), failures)

    def _mark(self, state: str, now: datetime) -> None:
        self._store.set_meta(META_FEED_STATE, state)
        self._store.set_meta(META_FEED_AT, oq._fmt(now))
        failing = sum(1 for _until, failures in self._backoff.values() if failures >= FAILING_AFTER)
        self._store.set_meta(META_FEED_FAILING, str(failing))
        if state != STATE_OK and state not in self._warned:
            self._warned.add(state)
            logger.warning("лента Threads: %s", STATE_LABELS.get(state, state))
        if state == STATE_OK:
            self._warned.clear()

    def _since(self, now: datetime) -> datetime:
        """Граница первого включения: накопленную до него очередь не рассылать."""
        raw = self._store.meta(META_FEED_SINCE)
        try:
            since = oq._parse(raw)
        except ValueError:
            since = None
        if since is None:
            since = now - FIRST_RUN_GRACE
            self._store.set_meta(META_FEED_SINCE, oq._fmt(since))
        return since

    async def _record(self, item_id: int, uid: int, feed_round: int, message_id: int | None, now: datetime) -> None:
        self._sent_mem.add((item_id, uid, feed_round))
        for attempt in range(3):
            try:
                self._store.record_feed(item_id, uid, feed_round, message_id, now)
                return
            except sqlite3.OperationalError as exc:  # база занята другим процессом
                if attempt == 2:
                    logger.warning("лента Threads: отметка об отправке %s не записана (%s) — повтор не будет "
                                   "отправлен до перезапуска", oq.card_number(item_id), type(exc).__name__)
                    return
                await asyncio.sleep(0.2 * (attempt + 1))

    # ---- проверка ----

    async def check_once(self) -> int:
        async with self._lock:
            return await self._check(self._clock())

    async def _check(self, now: datetime) -> int:
        if self._paused_until is not None and now < self._paused_until:
            self._mark(STATE_PAUSED if self._store.meta(META_FEED_STATE) != STATE_FAILING else STATE_FAILING, now)
            return 0
        self._paused_until = None
        bot = self.bot_username()
        if not bot:
            self._mark(STATE_NO_BOT, now)
            return 0
        if self._store.meta(oq.META_DISPATCHER_DELIVERY) == DELIVERY_BOT:
            self._mark(STATE_MODE_MISMATCH, now)
            return 0
        recipients = self.recipients()
        if not recipients:
            self._mark(STATE_NO_RECIPIENTS, now)
            return 0
        since = self._since(now)
        sent = attempts = 0
        for item in self._store.open_new():
            if item.created_at is not None and item.created_at < since:
                continue
            feed_round = self._store.feed_round(item.id)
            if feed_round > 1 and not self._cfg.notify_on_return:
                continue
            done = self._store.feed_sent(item.id, feed_round)
            skipped = self._store.skipped_by(item.id)
            returner = self._store.last_returned_by(item.id) if feed_round > 1 else None
            # Переход с режима bot: у кого карточка уже есть в боте (её копию
            # бот обновляет сам) — не дублировать.
            with_card = {oid for oid, _ in self._store.cards(item.id)}
            for uid in recipients:
                if (uid in done or (item.id, uid, feed_round) in self._sent_mem or uid in skipped
                        or uid == returner or uid in with_card or not self._reachable(uid, now)):
                    continue
                fresh = self._store.get(item.id)
                if fresh is None or fresh.status != oq.NEW:
                    break  # уже взяли — остальным ссылка не нужна
                text = oq.render_feed(fresh, self._cfg, now, bot_username=bot, feed_round=feed_round)
                attempts += 1
                try:
                    message_id = await self._send(self._targets[uid], text)
                except Exception as exc:  # noqa: BLE001 — один получатель не мешает остальным
                    wait = _flood_wait(exc)
                    if wait is not None:
                        self._paused_until = now + wait
                        self._mark(STATE_PAUSED, now)
                        return sent
                    if _connection_error(exc):
                        # Обрыв связи — общий сбой, а не проблема получателя:
                        # пауза всей ленты без штрафа получателям.
                        self._paused_until = now + _CONNECTION_PAUSE
                        self._mark(STATE_FAILING, now)
                        return sent
                    self._failed(uid, now)
                    logger.warning("лента Threads: уведомление %s не доставлено (%s)",
                                   fresh.number, type(exc).__name__)
                    continue
                self._backoff.pop(uid, None)
                await self._record(item.id, uid, feed_round, message_id, now)
                self._store.set_meta(META_FEED_SENT_AT, oq._fmt(now))
                sent += 1
                if sent >= self._per_check:
                    self._mark(STATE_OK, now)
                    return sent
                if self._gap:
                    await asyncio.sleep(self._gap)
        self._mark(STATE_FAILING if attempts and not sent else STATE_OK, now)
        return sent


async def _resolve_one(client, target: int | str) -> tuple[int | None, Any]:
    """Сначала кэш сессии (get_input_entity: без запроса ResolveUsername, если
    TelegramSink или прошлый запуск уже резолвили), затем get_entity."""
    getter = getattr(client, "get_input_entity", None)
    if getter is not None:
        peer = await getter(target)
        uid = getattr(peer, "user_id", None)
        if isinstance(uid, int):
            return uid, peer
    entity = await client.get_entity(target)
    uid = getattr(entity, "id", None)
    return (uid if isinstance(uid, int) else None), entity


async def resolve_targets(client, forward_to: Iterable[int | str]) -> tuple[dict[int, Any], list[int | str]]:
    """Те же получатели, что у TelegramSink (LEAD_FORWARD_TO): резолв в peer,
    дубликаты (username и numeric id одного аккаунта) — один раз.
    Возвращает (numeric id → peer, нерезолвленные цели)."""
    out: dict[int, Any] = {}
    failed: list[int | str] = []
    for target in forward_to:
        try:
            uid, peer = await _resolve_one(client, target)
        except Exception as exc:  # noqa: BLE001 — переименован / ещё не в кэше: остальные получают
            logger.warning("лента Threads: получатель пока не найден (%s)", type(exc).__name__)
            failed.append(target)
            continue
        if uid is not None and uid not in out:
            out[uid] = peer
    return out, failed


async def run_user_account_feed(client, wait_ready: Callable[[], Awaitable[None]], feed: ThreadsLeadFeed,
                                forward_to: Iterable[int | str], *, poll_seconds: int,
                                retry_seconds: tuple[int, ...] = RESOLVE_RETRY_SECONDS) -> None:
    """Фоновая задача процесса reader/main.py. Не бросает исключений (кроме
    отмены): сбой ленты не должен останавливать поиск и пересылку Telegram-лидов.
    Ненайденные получатели (кэш сессии ещё не заполнен, переименование)
    резолвятся повторно через 1, 5, 15 мин, затем раз в час."""
    pending = list(forward_to)
    loop = asyncio.get_running_loop()
    try:
        await wait_ready()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("лента Threads: клиент не готов (%s) — лента не запущена", type(exc).__name__)
        return
    next_resolve = loop.time()
    retries = 0
    while True:
        try:
            if pending and loop.time() >= next_resolve:
                found, pending = await resolve_targets(client, pending)
                if found or not feed.targets:
                    feed.set_targets({**feed.targets, **found})
                if pending:
                    next_resolve = loop.time() + retry_seconds[min(retries, len(retry_seconds) - 1)]
                    retries += 1
            await feed.check_once()
            feed.last_error = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — БД занята и т. п.: в следующий раз
            feed.last_error = type(exc).__name__
            logger.warning("лента Threads: проверка не удалась (%s)", type(exc).__name__)
        await asyncio.sleep(poll_seconds)


def user_account_sender(client) -> FeedSend:
    async def send(entity, text: str) -> int | None:
        message = await client.send_message(entity, text, parse_mode="html", link_preview=False)
        return getattr(message, "id", None)

    return send
