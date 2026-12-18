"""Транспорт MAX-бота: webhook (production) или long polling (только
локальная разработка — MAX ограничивает его скорость и срок хранения
событий), общий диспетчер и отправка ответов.

MAX-бот работает внутри процесса Telegram-бота своей страны (см.
run_embedded_max_bot): его ошибки не останавливают Telegram — MAX-часть
перезапускается сама с паузой, а Telegram-бот продолжает работу.

Допуск: при MAX_<bot>_ACCESS=allowlist (по умолчанию) бот обслуживает только
MAX ID из списка допуска (max_allowed_users); остальным — одно короткое
сообщение «закрытое тестирование» с их MAX ID (чтобы владелец мог добавить
тестировщика), без записи пользователя и без обработки команд.

Webhook: aiohttp на 127.0.0.1, снаружи — reverse proxy с TLS на 443 (MAX
доставляет только на https://, порт 443, сертификат доверенного УЦ, один
endpoint на бота). Каждый POST сверяет заголовок X-Max-Bot-Api-Secret и
отвечает 200 сразу после постановки апдейта в очередь — медленные проверки
(police.ge, GİB/KGM, Georgian Card) идут в воркерах, иначе MAX счёл бы
доставку неудачной (лимит 30 секунд) и прислал бы апдейт повторно.

Повторная доставка: ключ апдейта (updates.MaxEvent.dedup_key) фиксируется в
max_processed_updates ДО обработки — повторный POST, повтор после рестарта и
двойной polling не обрабатываются дважды. Цена — at-most-once: если процесс
упадёт посреди обработки, нажатие придётся повторить; дубль добавления
машины или второй сессии Georgian Card хуже.

Отвечает бот ТОЛЬКО в личном диалоге: сообщения из групп и каналов
игнорируются (личные сведения о штрафах в общие чаты не уходят).
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from aiohttp import web

from reader.max_bot import keyboards
from reader.max_bot.api import DEFAULT_BASE_URL, MaxApi, MaxApiError
from reader.max_bot.formatting import plain_to_html, split_text, telethon_md_to_html
from reader.max_bot.settings import (
    MaxBotConfig,
    MaxConfigError,
    enabled_env_name,
    load_max_bot_config,
    max_bot_enabled,
)
from reader.max_bot.storage import MaxBotStorage
from reader.max_bot.updates import SUPPORTED_UPDATE_TYPES, MaxEvent, parse_update

logger = logging.getLogger(__name__)

SECRET_HEADER = "X-Max-Bot-Api-Secret"
_MAX_WEBHOOK_BODY = 256 * 1024
_QUEUE_SIZE = 1000
_WORKERS = 4
_POLL_ERROR_PAUSE_SECONDS = 5.0
_PURGE_INTERVAL_SECONDS = 6 * 3600
_ACCESS_DENIED_REPLY_INTERVAL_SECONDS = 600.0
_GET_ME_TIMEOUT_SECONDS = 30.0
_SUBSCRIPTION_CHECK_INTERVAL_SECONDS = 3600.0
_RESTART_DELAY_SECONDS = 60.0
_MAX_RESTART_DELAY_SECONDS = 1800.0
_STABLE_RUN_SECONDS = 600.0
ERROR_TEXT = "⚠️ Не удалось выполнить действие. Попробуйте ещё раз чуть позже."
BUSY_TEXT = "⏳ Предыдущее действие ещё выполняется — дождитесь результата."
ACCESS_DENIED_TEMPLATE = (
    "🔒 Бот сейчас в закрытом тестировании и доступен только участникам теста.\n\n"
    "Ваш MAX ID: {user_id}"
)


@dataclass(frozen=True)
class Reply:
    """text — в разметке общих Telegram-текстов (Telethon md), если
    markdown=True; иначе обычный текст. extra_texts — следующие сообщения
    (длинные списки), клавиатура — под последним."""

    text: str
    keyboard: keyboards.Keyboard | None = None
    extra_texts: tuple[str, ...] = field(default_factory=tuple)
    markdown: bool = True


def _render(reply: Reply) -> list[str]:
    convert = telethon_md_to_html if reply.markdown else plain_to_html
    chunks: list[str] = []
    for text in (reply.text, *reply.extra_texts):
        chunks.extend(split_text(convert(text)))
    return chunks


class MaxResponder:
    """error_keyboard — что показать вместо «⏳», если медленное действие
    упало (обычно кнопка главного меню бота)."""

    def __init__(self, api: MaxApi, *, error_keyboard: keyboards.Keyboard | None = None):
        self._api = api
        self._error_keyboard = error_keyboard

    async def send(self, user_id: int, reply: Reply, *, notify: bool = True) -> str | None:
        """Новое сообщение (одно или несколько) в диалог с user_id. mid
        последнего — для последующей правки."""
        chunks = _render(reply)
        mid = None
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            mid = await self._api.send_message(
                user_id=user_id, text=chunk,
                attachments=keyboards.attachments(reply.keyboard) if last else None, notify=notify,
            )
        return mid

    async def answer(self, event: MaxEvent, reply: Reply) -> None:
        """Ответ на событие: нажатие кнопки правит сообщение с этой кнопкой
        (как edit-in-place у Telegram-ботов), текст — новым сообщением."""
        if event.kind == "callback" and event.callback_id:
            chunks = _render(reply)
            first_keyboard = reply.keyboard if len(chunks) == 1 else None
            await self._api.answer_callback(
                event.callback_id,
                message={"text": chunks[0], "format": "html", "attachments": keyboards.attachments(first_keyboard)},
                pace_key=f"u{event.user.user_id}",
            )
            for index, chunk in enumerate(chunks[1:], start=1):
                last = index == len(chunks) - 1
                await self._api.send_message(
                    user_id=event.user.user_id, text=chunk,
                    attachments=keyboards.attachments(reply.keyboard) if last else None,
                )
            return
        await self.send(event.user.user_id, reply)

    async def notify(self, event: MaxEvent, text: str) -> None:
        """Короткое всплывающее уведомление на нажатие без изменения сообщения."""
        if event.kind == "callback" and event.callback_id:
            await self._api.answer_callback(event.callback_id, notification=text, pace_key=f"u{event.user.user_id}")
        else:
            await self.send(event.user.user_id, Reply(text=text, markdown=False))

    async def run_slow(
        self, event: MaxEvent, progress_text: str, work: Callable[[], Awaitable[Reply | None]],
    ) -> None:
        """«⏳ ...» сразу, затем результат в том же сообщении. Для нажатия —
        ответ на callback (MAX ждёт его быстро), для текста — новое
        сообщение. Если правка не удалась — результат новым сообщением.
        work() вернул None — ничего не меняется (прогресс убирать нечем).
        Ошибка внутри work() не оставляет «⏳» навсегда: сообщение заменяется
        текстом ошибки (на уже отвеченный callback второй ответ не послать)."""
        progress = Reply(text=progress_text, markdown=False)
        mid = None
        if event.kind == "callback" and event.callback_id:
            await self.answer(event, progress)
            mid = event.message_id
        else:
            mid = await self.send(event.user.user_id, progress)
        try:
            result = await work()
        except Exception:
            logger.exception("MAX: медленное действие завершилось ошибкой")
            result = Reply(text=ERROR_TEXT, keyboard=self._error_keyboard, markdown=False)
        if result is None:
            return
        chunks = _render(result)
        if mid is not None and len(chunks) == 1:
            try:
                await self._api.edit_message(
                    mid, text=chunks[0], attachments=keyboards.attachments(result.keyboard),
                    pace_key=f"u{event.user.user_id}",
                )
                return
            except MaxApiError:
                logger.warning("MAX: не удалось заменить «⏳» результатом — отправляю новым сообщением")
        await self.send(event.user.user_id, result)


class MaxNotificationSender:
    """Уведомления по инициативе бота (новые штрафы, увеличения, изменения
    задолженности): отправка в диалог; заблокировавший бота пользователь
    помечается в max_bot_users."""

    def __init__(self, responder: MaxResponder, storage: MaxBotStorage):
        self._responder = responder
        self._storage = storage

    async def send_notification(self, max_user_id: int, text: str, keyboard) -> None:
        await self._responder.send(max_user_id, Reply(text=text, keyboard=keyboard))

    def mark_blocked(self, max_user_id: int) -> None:
        self._storage.mark_blocked(max_user_id)


class EventHandler(Protocol):
    async def handle(self, event: MaxEvent, responder: MaxResponder) -> None: ...


class MaxDispatcher:
    """Очередь апдейтов + воркеры. События одного пользователя
    обрабатываются строго по очереди (lock на user_id). Нажатие кнопки, пока
    предыдущее действие того же пользователя ещё идёт, не ставится в очередь,
    а сразу получает «⏳ ещё выполняется»: двойное нажатие не запускает вторую
    живую проверку и не занимает воркер, нужный другим пользователям."""

    def __init__(
        self, storage: MaxBotStorage, handler: EventHandler, responder: MaxResponder, *,
        workers: int = _WORKERS, queue_size: int = _QUEUE_SIZE, public_access: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._storage = storage
        # False — только MAX ID из списка допуска (см. модуль docstring).
        self._public_access = public_access
        self._clock = clock
        # user_id -> когда последний раз ответили «закрытое тестирование».
        self._denied_replied_at: dict[int, float] = {}
        self._handler = handler
        self._responder = responder
        self._workers = workers
        self._queue: asyncio.Queue[MaxEvent] = asyncio.Queue(maxsize=queue_size)
        # user_id -> [lock, сколько событий его держат или ждут]; запись
        # удаляется, когда счётчик доходит до нуля.
        self._user_locks: dict[int, list] = {}

    def submit(self, raw: dict) -> bool:
        """False — очередь переполнена: webhook отвечает 503 и MAX повторит
        доставку позже (ключ апдейта в этом случае НЕ фиксируется)."""
        event = parse_update(raw)
        if event is None:
            return True
        if self._queue.full():
            return False
        if not self._storage.claim_update(event.dedup_key):
            logger.info("MAX %s: повторная доставка апдейта %s — пропускаю", self._storage.bot, event.update_type)
            return True
        self._queue.put_nowait(event)
        return True

    async def run_forever(self) -> None:
        await asyncio.gather(*(self._worker() for _ in range(self._workers)), self._maintenance())

    async def process(self, event: MaxEvent) -> None:
        """Обработка одного события (воркер; тесты вызывают напрямую)."""
        if event.kind == "other" or event.user is None:
            return
        if not event.is_private:
            logger.info("MAX %s: событие не из личного диалога — игнорирую", self._storage.bot)
            return
        if event.user.is_bot:
            return
        if self._storage.is_paused():
            # Быстрый откат (scripts/max_bot_admin.py pause): событие принято
            # (200 для MAX), но не обрабатывается и ответа нет.
            logger.info("MAX %s: бот на паузе — событие не обрабатывается", self._storage.bot)
            return
        user_id = event.user.user_id
        if not self._public_access and not self._storage.is_allowed(user_id):
            await self._deny(event)
            return
        entry = self._user_locks.get(user_id)
        # Пока у пользователя идёт действие: нажатие — сразу «⏳»; текст ждёт
        # своей очереди, но не больше одного — остальные получают «⏳», иначе
        # один пользователь занял бы ожиданием всех воркеров. bot_started /
        # bot_stopped обрабатываются всегда (bot_stopped — отметка блокировки).
        busy = event.kind == "callback" or (event.kind == "message" and entry is not None and entry[1] >= 2)
        if entry is not None and entry[0].locked() and busy:
            try:
                await self._responder.notify(event, BUSY_TEXT)
            except Exception:
                logger.warning("MAX %s: не удалось ответить на повторное нажатие", self._storage.bot)
            return
        if entry is None:
            entry = self._user_locks[user_id] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                await self._process_locked(event)
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._user_locks.pop(user_id, None)

    async def _deny(self, event: MaxEvent) -> None:
        """Не из списка допуска: ничего не записывается и не выполняется.
        Ответ — не чаще раза в _ACCESS_DENIED_REPLY_INTERVAL_SECONDS на
        пользователя; на bot_stopped — без ответа."""
        user_id = event.user.user_id
        logger.info("MAX %s: событие от пользователя вне списка допуска — не обрабатывается", self._storage.bot)
        if event.kind == "stopped":
            return
        now = self._clock()
        last = self._denied_replied_at.get(user_id)
        if last is not None and now - last < _ACCESS_DENIED_REPLY_INTERVAL_SECONDS:
            return
        if len(self._denied_replied_at) > 10_000:
            self._denied_replied_at.clear()
        self._denied_replied_at[user_id] = now
        try:
            await self._responder.answer(
                event, Reply(text=ACCESS_DENIED_TEMPLATE.format(user_id=user_id), markdown=False),
            )
        except Exception:
            logger.warning("MAX %s: не удалось ответить пользователю вне списка допуска", self._storage.bot)

    async def _process_locked(self, event: MaxEvent) -> None:
        if event.kind == "stopped":
            self._storage.mark_blocked(event.user.user_id)
            return
        self._storage.record_user(event.user, chat_id=event.chat_id)
        try:
            await self._handler.handle(event, self._responder)
        except Exception:
            logger.exception("MAX %s: ошибка обработки %s", self._storage.bot, event.update_type)
            try:
                await self._responder.notify(event, ERROR_TEXT)
            except Exception:
                logger.warning("MAX %s: не удалось сообщить пользователю об ошибке", self._storage.bot)

    async def _worker(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                await self.process(event)
            except Exception:
                # Сбой одного события (например, «database is locked») не
                # останавливает воркер и не перезапускает MAX-часть.
                logger.exception("MAX %s: событие %s не обработано", self._storage.bot, event.update_type)
            finally:
                self._queue.task_done()

    async def _maintenance(self) -> None:
        while True:
            try:
                purged = self._storage.purge_processed_updates()
                if purged:
                    logger.info("MAX %s: удалено %d старых ключей апдейтов", self._storage.bot, purged)
            except Exception:
                logger.exception("MAX %s: очистка ключей апдейтов не удалась", self._storage.bot)
            await asyncio.sleep(_PURGE_INTERVAL_SECONDS)


def build_webhook_app(dispatcher: MaxDispatcher, *, secret: str, path: str) -> web.Application:
    if not secret:
        raise ValueError("webhook secret обязателен")

    async def webhook(request: web.Request) -> web.Response:
        received = request.headers.get(SECRET_HEADER, "")
        if not hmac.compare_digest(received.encode("utf-8"), secret.encode("utf-8")):
            logger.warning("MAX webhook: запрос без верного секрета отклонён")
            return web.Response(status=401)
        try:
            raw = await request.json()
        except ValueError:
            return web.Response(status=400)
        if not dispatcher.submit(raw):
            return web.Response(status=503)
        return web.json_response({"ok": True})

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(client_max_size=_MAX_WEBHOOK_BODY)
    app.router.add_post(path, webhook)
    app.router.add_get("/healthz", health)
    return app


async def start_webhook_server(app: web.Application, *, host: str, port: int) -> web.AppRunner:
    """Только 127.0.0.1: снаружи — Caddy с TLS на 443 (docs/max-bots.md)."""
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    try:
        await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    logger.info("MAX webhook слушает %s:%d", host, port)
    return runner


async def run_polling_forever(api: MaxApi, dispatcher: MaxDispatcher) -> None:
    """Только для локальной разработки (MAX: long polling не для production,
    и он не работает, пока у бота есть webhook-подписка)."""
    marker = None
    while True:
        try:
            updates, marker = await api.get_updates(marker=marker, timeout=30, types=SUPPORTED_UPDATE_TYPES)
        except MaxApiError as exc:
            logger.warning("MAX polling: %s", exc)
            await asyncio.sleep(_POLL_ERROR_PAUSE_SECONDS)
            continue
        for raw in updates:
            while not dispatcher.submit(raw):
                await asyncio.sleep(1.0)


async def watch_webhook_subscription(
    api: MaxApi, config: MaxBotConfig, *, interval: float = _SUBSCRIPTION_CHECK_INTERVAL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Раз в interval сверяет, что у бота в MAX есть webhook-подписка на наш
    адрес (MAX снимает подписку после 8 часов неудачных доставок, и бот
    молча перестаёт получать события). Сам подписку НЕ создаёт и не меняет —
    это отдельный согласованный шаг (scripts/max_bot_admin.py subscribe);
    при её отсутствии — ERROR в журнале. Адрес и токен в лог не пишутся."""
    label = f"MAX {config.bot.upper()}"
    if config.webhook_url is None:
        logger.warning("%s: MAX_%s_WEBHOOK_URL не задан — состояние webhook-подписки не проверяется",
                       label, config.bot.upper())
        return
    was_ok: bool | None = None
    while True:
        try:
            urls = {subscription.get("url") for subscription in await api.subscriptions()}
        except MaxApiError as exc:
            logger.warning("%s: не удалось проверить webhook-подписку: status=%s code=%s", label, exc.status, exc.code)
        else:
            ok = config.webhook_url in urls
            if ok and was_ok is not True:
                logger.info("✔ %s: webhook-подписка активна", label)
            elif not ok:
                logger.error(
                    "%s: webhook-подписки на наш адрес нет — MAX не доставляет события боту (подписка ещё не "
                    "создана или снята MAX после 8 часов ошибок доставки). Других подписок: %d. "
                    "Восстановление — отдельным согласованным шагом: scripts/max_bot_admin.py %s subscribe",
                    label, len(urls), config.bot,
                )
            was_ok = ok
        await sleep(interval)


async def _run_all(coroutines: list) -> None:
    """Как asyncio.gather, но ошибка одной корутины отменяет остальные."""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()


class MaxBotRuntime:
    """Запущенный MAX-бот одной страны: webhook-listener (или polling для
    разработки), воркеры диспетчера, проверка webhook-подписки и фоновые
    задачи страны (background — фабрики корутин, например доставка
    уведомлений). close — закрыть ресурсы страны (соединения с БД)."""

    def __init__(
        self, config: MaxBotConfig, api: MaxApi, dispatcher: MaxDispatcher, *,
        background: tuple[Callable[[], Awaitable[None]], ...] = (),
        close: Callable[[], None] = lambda: None,
    ):
        self.config = config
        self._api = api
        self._dispatcher = dispatcher
        self._background = background
        self._close = close

    def close(self) -> None:
        self._close()

    async def run(self) -> None:
        config = self.config
        me = await asyncio.wait_for(self._api.get_me(), timeout=_GET_ME_TIMEOUT_SECONDS)
        logger.info(
            "✔ MAX %s подключён: @%s, режим %s, доступ %s", config.bot.upper(), me.get("username"), config.mode,
            config.access,
        )
        coroutines = [self._dispatcher.run_forever(), *(factory() for factory in self._background)]
        if config.mode == "polling":
            await _run_all([run_polling_forever(self._api, self._dispatcher), *coroutines])
            return
        runner = await start_webhook_server(
            build_webhook_app(self._dispatcher, secret=config.webhook_secret, path=config.webhook_path),
            host=config.webhook_host, port=config.webhook_port,
        )
        try:
            await _run_all([watch_webhook_subscription(self._api, config), *coroutines])
        finally:
            await runner.cleanup()


async def run_supervised(
    name: str, run_once: Callable[[], Awaitable[None]], *,
    delay: float = _RESTART_DELAY_SECONDS, max_delay: float = _MAX_RESTART_DELAY_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = time.monotonic,
) -> None:
    """Изоляция MAX от Telegram-бота: любая ошибка run_once (нет связи с MAX,
    занят порт, сбой обработчика) только логируется, и через паузу MAX-часть
    запускается заново (пауза растёт до max_delay, после долгой нормальной
    работы — снова delay). Исключение наружу не выходит никогда, кроме
    отмены (остановка процесса)."""
    current = delay
    while True:
        started = clock()
        try:
            await run_once()
            logger.warning("%s: завершился — перезапуск через %d с", name, int(current))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s: ошибка — Telegram-бот продолжает работу, перезапуск MAX через %d с",
                             name, int(current))
        if clock() - started >= _STABLE_RUN_SECONDS:
            current = delay
        await sleep(current)
        current = min(current * 2, max_delay)


def _config_problem(config: MaxBotConfig) -> str | None:
    if config.api_base_url == DEFAULT_BASE_URL and config.ca_bundle is None:
        return ("MAX_CA_BUNDLE не задан: platform-api2.max.ru подписан Russian Trusted Root CA (Минцифры), "
                "без него TLS MAX API не проверить (см. scripts/max_setup_secrets.py)")
    if config.ca_bundle is not None and not os.path.isfile(config.ca_bundle):
        return "MAX_CA_BUNDLE: файл не найден"
    return None


def embedded_max_bot_config(bot: str, env: Mapping[str, str], *, log: bool = True) -> MaxBotConfig | None:
    """Настройки MAX-бота, если он включён (MAX_<bot>_ENABLED=on) и настроен
    без ошибок; иначе None. Одно решение для MAX-части и для хука планового
    прохода: при неверных настройках MAX не запускается и номера MAX-подписчиков
    в проход не попадают. log=False — без строк лога (их пишет
    run_embedded_max_bot); значения переменных в лог не попадают."""
    if log:
        if not max_bot_enabled(bot, env):
            return None
    elif (env.get(enabled_env_name(bot)) or "").strip().lower() != "on":
        return None
    try:
        config = load_max_bot_config(bot, env)
    except MaxConfigError as exc:
        if log:
            logger.error("MAX %s не запущен: %s", bot.upper(), exc)
        return None
    problem = _config_problem(config)
    if problem is not None:
        if log:
            logger.error("MAX %s не запущен: %s", bot.upper(), problem)
        return None
    return config


async def run_embedded_max_bot(
    bot: str, env: Mapping[str, str], build_runtime: Callable[[MaxBotConfig, MaxApi], MaxBotRuntime],
) -> None:
    """Точка входа MAX-бота внутри процесса Telegram-бота. Выключен (по
    умолчанию) или настроен неверно — одна строка лога и немедленный
    возврат: Telegram-бот работает как без MAX. Включён — run_supervised,
    исключения наружу не выходят."""
    config = embedded_max_bot_config(bot, env)
    if config is None:
        return

    async def run_once() -> None:
        api = MaxApi(config.token, base_url=config.api_base_url, verify=config.tls_verify)
        try:
            runtime = build_runtime(config, api)
            try:
                await runtime.run()
            finally:
                runtime.close()
        finally:
            await api.close()

    await run_supervised(f"MAX {bot.upper()}", run_once)
