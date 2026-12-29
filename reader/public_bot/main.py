"""Bootstrap-процесс @GEShtrafbot — ОТДЕЛЬНЫЙ от reader/main.py (blast-radius
изоляция публичной поверхности, см. design report). Запускается только
вручную: `python -m reader.public_bot.main`, ни один существующий процесс
его не импортирует и не запускает автоматически.

Stage 4: бот + Add Car flow + "Мои авто" + 🔎 Проверить сейчас/⛔ Остановить
мониторинг + client delivery poller (owner/trusted_operator, см.
reader/public_bot/delivery_service.py). Этот процесс НИКОГДА не вызывает
FineNotificationCoordinator.flush_pending() — операторские уведомления
остаются исключительно в ai-lead-radar.service (см.
reader/jobs/notification_flush_job.py и design report Stage 4, раздел
"Immediate-check race handling") — здесь нет и не может быть операторской
Telegram-сессии для этого.
"""

import asyncio
import functools
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
from dotenv import load_dotenv
from telethon import TelegramClient

from reader.fines.batch_gate import BatchCheckGate
from reader.fines.check_service import FineCheckService
from reader.fines.detected_fine_repository import DetectedFineRepository
from reader.fines.georgian_card_client import GeorgianCardAmountClient, GeorgianCardConfig
from reader.fines.notification_control import (
    EXCLUSION_LATE_CLIENT_LINK,
    EXCLUSION_SUBSCRIPTION_RESTORED,
    GeorgiaNotificationControl,
)
from reader.fines.payable_amount import PayableAmountRepository
from reader.fines.payment_status import FineStatusRepository, FineStatusTracker, PaymentPageMarkers
from reader.fines.plate_bootstrap_repository import GeorgiaPlateBootstrapRepository
from reader.fines.police_ge_circuit_breaker import PoliceGeCircuitBreaker
from reader.fines.police_ge_provider import PoliceGeProvider
from reader.fines.police_ge_session import PoliceGeSession
from reader.fines.provider import FineProvider
from reader.fines.rednet_check_now_provider import (
    AutoFailoverCheckNowProvider,
    RednetCheckNowProvider,
)
from reader.fines.task_repository import FineMonitoringTaskRepository
from reader.fines.translation import FineTranslationService
from reader.logging_setup import setup_logging
from reader.max_bot.georgia.embedded import MaxGeorgiaDeps, build_max_georgia_runtime, telegram_manager_alert
from reader.max_bot.georgia.hooks import build_max_georgia_hooks
from reader.max_bot.runtime import embedded_max_bot_config, run_embedded_max_bot
from reader.protocol_support.repository import ProtocolSupportRepository
from reader.protocol_support.service import BotProfile, ProtocolSupportService
from reader.protocol_support.telethon_gateway import (
    TelethonSupportGateway,
    register_support_group_handlers,
)
from reader.public_bot.collector_api import run_collector_api_forever
from reader.public_bot.collector_ingest_service import CollectorIngestService
from reader.public_bot.client_names import CarClientNameRepository
from reader.public_bot.conversation import ConversationController
from reader.public_bot.daily_recheck import (
    DailyRecheckRepository,
    DailyRecheckService,
    run_daily_recheck_loop,
)
from reader.public_bot.conversation_state_repository import (
    BotConversationStateRepository,
)
from reader.public_bot.debt_refresh_service import DebtRefreshService
from reader.public_bot.delivery_repository import (
    ClientFineDeliveryRepository,
)
from reader.public_bot.amount_delivery_service import AmountIncreaseDeliveryService
from reader.public_bot.delivery_service import ClientDeliveryService, exclude_known_fines_for_subscription
from reader.public_bot.payable_amount_service import (
    PayableAmountLimits,
    PayableAmountService,
    run_payable_amount_loop,
)
from reader.public_bot.full_check_service import FullCheckService
from reader.public_bot.handlers import register
from reader.esim_shop import build_esim_shop, build_stars_recovery, run_esim_delivery_poller, run_stars_recovery
from reader.public_bot import keyboards as public_bot_keyboards
from reader.public_bot.keyboards import main_menu_keyboard
from reader.public_bot.texts import MAIN_MENU_TEXT as GE_MAIN_MENU_TEXT
from reader.public_bot.known_users_repository import (
    BotKnownUsersRepository,
)
from reader.public_bot.manual_bootstrap_service import ManualBootstrapService
from reader.public_bot.protocol_check_ephemeral_store import (
    ProtocolCheckEphemeralStore,
)
from reader.public_bot.protocol_check_provider import (
    ProtocolCheckProvider,
)
from reader.public_bot.protocol_check_session import VideosPoliceGeSession
from reader.public_bot.statistics_service import BotStatisticsService
from reader.public_bot.subscription_repository import (
    FineSubscriptionRepository,
)
from reader.public_bot.subscription_service import SubscriptionService
from reader.public_bot.unwatched_plates import UnwatchedMaxPlateFilter
from reader.settings import ConfigError, load_settings
from reader.users.repository import UserRepository

# Bot identity switch (см. audit report): @GEShtrafbot -> @ProtocolGEbot —
# НОВЫЙ, отдельно зарегистрированный bot (новый token, новый bot ID), а не
# переименование существующего. Существующие клиенты/подписки в БД этим не
# затрагиваются (ничто в схеме не хранит identity бота вовсе), но Telegram
# не позволяет боту писать первым тем, кто ни разу не написал ЕМУ — после
# переключения каждому, включая уже claimed-владельцев и trusted-
# операторов, потребуется самостоятельно открыть @ProtocolGEbot и нажать
# /start заново. Искусственных миграций/переноса identity здесь нет и не
# должно быть.
_BOT_USERNAME = "ProtocolGEbot"
# Как часто client delivery poller проверяет, есть ли что доставить —
# независимо от bounded backoff отдельных доставок (см.
# reader/public_bot/delivery_service.py::RETRY_BACKOFF) — это просто как
# часто вообще опрашивать, не то же самое, что интервал повтора одной
# доставки.
_DELIVERY_POLL_INTERVAL_SECONDS = 180.0

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"
# Отдельный .session-файл — своя, третья Telethon-сессия проекта (см.
# data/sessions/reader_live.session, reader_sync.session, reader_notifier.
# session): bot-mode-подключение @ProtocolGEbot не делит ни credential, ни
# файл сессии ни с одним из них. НОВЫЙ путь (protocolgebot, не geshtrafbot) —
# ОБЯЗАТЕЛЬНО, не косметика: переиспользование старого geshtrafbot.session
# рискует тем, что Telethon сочтёт себя уже авторизованным под СТАРОЙ
# identity и молча проигнорирует новый token (см. audit report). Старые
# data/sessions/geshtrafbot.session* НЕ удаляются и не трогаются этим
# изменением — они остаются на диске нетронутыми ради rollback.
_SESSION_PATH = PROJECT_ROOT / "data" / "sessions" / "protocolgebot"
_POLICE_GE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
# "📸 Проверить протокол" (см. задачу) — ОТДЕЛЬНЫЙ внешний сайт от
# police.ge/protocol (см. _POLICE_GE_USER_AGENT выше) — свой
# httpx.AsyncClient, пинится на этот base_url (тот же приём "один
# httpx.AsyncClient на внешний сайт", что и у http_client ниже, см. run()).
_VIDEOS_POLICE_GE_BASE_URL = "https://videos.police.ge"
_VIDEOS_POLICE_GE_REQUEST_TIMEOUT = 15.0

logger = logging.getLogger(__name__)


class _TelethonBotSender:
    """Адаптер reader.public_bot.delivery_service.BotMessageSenderLike
    поверх уже подключённого bot-mode TelegramClient — второе подключение
    не создаётся."""

    def __init__(self, client: TelegramClient):
        self._client = client

    async def send_message(self, chat_id: int, text: str, *, buttons: list[list] | None = None) -> None:
        await self._client.send_message(chat_id, text, buttons=buttons)


class _TelethonProgressSender:
    """Адаптер reader.public_bot.full_check_service.ProgressSenderLike (см.
    задачу "add silent Georgia full database check command") — тот же
    приём, что и _TelethonBotSender выше: второе Telegram-подключение не
    заводится. edit() глотает любое исключение (сообщение могло быть
    удалено пользователем, или Telegram вернул "message not modified") —
    сбой progress-репортинга НЕ должен прерывать сам scan."""

    def __init__(self, client: TelegramClient):
        self._client = client

    async def send(self, chat_id: int, text: str) -> int:
        message = await self._client.send_message(chat_id, text)
        return message.id

    async def edit(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            await self._client.edit_message(chat_id, message_id, text)
        except Exception:
            logger.warning(
                "fine check-all: не удалось отредактировать progress-сообщение", exc_info=True,
            )


def bootstrap_infrastructure_needed(fine_monitor) -> bool:
    """True, если ЭТОТ процесс (@ProtocolGEbot, reader/public_bot/main.py)
    должен сконструировать plate_bootstrap_repository/manual_bootstrap_
    service — public_feed_enabled ИЛИ collector_api_enabled, любой из двух
    (см. задачу "controlled production deployment": production-инцидент
    2026-10-25, когда здесь проверялся ТОЛЬКО public_feed_enabled —
    GeorgiaPlateBootstrapRepository(...) ниже и validate_collector_api_
    config() оба зависят от результата этой функции; именно отсутствие
    отдельного юнит-теста для этого ОДНОГО boolean-выражения позволило
    багу остаться незамеченным, поэтому вынесено в отдельную,
    напрямую тестируемую функцию — см. test_public_bot_main.py)."""
    return fine_monitor.public_feed_enabled or fine_monitor.collector_api_enabled


def validate_collector_api_config(settings) -> None:
    """Fail-fast проверки для "Georgia remote collector architecture
    (REDNET)" — вынесены в отдельную синхронную функцию, чтобы их можно
    было проверить тестом без реального Telegram-клиента (ТОТ ЖЕ приём, что
    и reader/main.py::validate_fine_monitor_config). Ничего не делает, если
    collector_api_enabled=False (по умолчанию).

    ИСПРАВЛЕНО (см. задачу "controlled production deployment"): раньше здесь
    ещё проверялся manual_bootstrap_available (производная от public_feed_
    enabled) — удалено как МЁРТВЫЙ код после того, как plate_bootstrap_
    repository (а с ним и manual_bootstrap_service) стал конструироваться
    при public_feed_enabled ИЛИ collector_api_enabled (см. run() ниже): раз
    эта функция уже вернулась бы на строке выше при collector_api_enabled=
    False, то к этому месту collector_api_enabled гарантированно True, а
    значит plate_bootstrap_repository/manual_bootstrap_service гарантированно
    не None — отдельная проверка этого факта больше ничего не может поймать."""
    if not settings.fine_monitor.collector_api_enabled:
        return
    if not settings.fine_monitor.collector_hmac_secret:
        raise ConfigError(
            "fine_monitor.collector_api_enabled=true, но "
            "GEORGIA_COLLECTOR_HMAC_SECRET не задан в .env."
        )
    # "Fix the Georgia public bot Check Now flow" — collector_checknow_
    # base_url нужен ТОЛЬКО когда Check Now реально может постучаться в
    # REDNET (routing="auto"/"rednet"). routing="local" намеренно никогда
    # не трогает REDNET (см. _build_check_now_provider ниже) — требовать
    # здесь base_url в этом режиме было бы ложной зависимостью, которую
    # потом надо было бы объяснять в .env, хотя она ни во что не
    # используется.
    if (
        settings.fine_monitor.georgia_checknow_routing != "local"
        and not settings.fine_monitor.collector_checknow_base_url
    ):
        raise ConfigError(
            "fine_monitor.collector_api_enabled=true и "
            f"georgia_checknow_routing={settings.fine_monitor.georgia_checknow_routing!r}, "
            "но fine_monitor.collector_checknow_base_url не задан в config.yaml."
        )


def build_check_now_provider(
    fine_monitor, police_ge_session: PoliceGeSession, *,
    rednet_client: httpx.AsyncClient | None = None,
) -> FineProvider:
    """Собирает FineProvider для 🔎 Проверить сейчас/Add Car onboarding/
    trusted debt-refresh (ТОТ ЖЕ общий fine_provider, что передаётся в
    FineCheckService ниже в run() — см. задачу "Fix the Georgia public bot
    Check Now flow": сознательно ОДИН провайдер на все live-check call
    site'ы этого процесса, не отдельная реализация только для одной кнопки).

    collector_api_enabled=False ИЛИ georgia_checknow_routing="local" —
    ровно сегодняшнее поведение, REDNET вообще не упоминается (rednet_client
    может быть None, не используется), police_ge_session используется КАК
    ЕСТЬ — с общим fine_monitor.request_timeout, БЕЗ короткого
    georgia_checknow_local_timeout ниже: у "local" нет fallback-назначения
    вовсе, короткий probe-timeout имеет смысл только когда есть куда
    упасть при быстром отказе (см. задачу "fix Georgia Check Now local
    timeout" — иначе это была бы чистая деградация для единственного
    режима, где короткий timeout ничем не компенсируется). "rednet" —
    ТОЛЬКО через REDNET, local police.ge не конструируется и не трогается
    вовсе (диагностика/принудительный тест REDNET-пути). "auto" (по
    умолчанию, см. reader/settings.py) — AutoFailoverCheckNowProvider:
    local первым, но ТОЛЬКО с коротким georgia_checknow_local_timeout (см.
    PoliceGeSession.with_timeout() — тот же client/circuit breaker, другой
    per-request timeout), REDNET — только при его сбое (см. AutoFailover
    CheckNowProvider модульный докстрок про то, почему REDNET остаётся
    fallback-транспортом, а не обязательной зависимостью).

    Вынесено в отдельную синхронную функцию (ТОТ ЖЕ приём, что и
    validate_collector_api_config() выше) — тестируется без реального
    event loop/HTTP-клиента."""
    if not fine_monitor.collector_api_enabled or fine_monitor.georgia_checknow_routing == "local":
        return PoliceGeProvider(police_ge_session)

    if rednet_client is None:
        raise ValueError(
            "rednet_client обязателен, когда collector_api_enabled=true и "
            f"georgia_checknow_routing={fine_monitor.georgia_checknow_routing!r} != 'local'"
        )
    rednet = RednetCheckNowProvider(rednet_client, hmac_secret=fine_monitor.collector_hmac_secret)
    if fine_monitor.georgia_checknow_routing == "rednet":
        return rednet

    local = PoliceGeProvider(police_ge_session.with_timeout(fine_monitor.georgia_checknow_local_timeout))
    return AutoFailoverCheckNowProvider(local, rednet)


def read_bot_token() -> str:
    """ТОЛЬКО из окружения (GESHTRAFBOT_TOKEN, см. .env.example) — никогда
    из config.yaml. Не сохраняется ни в Settings, ни в каком-либо другом
    долгоживущем объекте/атрибуте и никогда не логируется — возвращается
    один раз, как обычная локальная переменная, живущая ровно до передачи
    в TelegramClient.start(bot_token=...) в run()."""
    load_dotenv()
    token = os.getenv("GESHTRAFBOT_TOKEN")
    if not token:
        raise ConfigError(
            "GESHTRAFBOT_TOKEN не задан в .env — @ProtocolGEbot не может быть запущен. "
            "См. .env.example."
        )
    return token


async def _run_delivery_poller(
    delivery_service: ClientDeliveryService, amount_delivery_service: AmountIncreaseDeliveryService | None = None,
) -> None:
    """Бесконечный цикл — тикает раз в _DELIVERY_POLL_INTERVAL_SECONDS,
    независимо от результата предыдущего тика (ошибка одного тика не
    останавливает поллер, см. design report: "failure одного recipient не
    блокирует другого" — то же самое верно и для тика целиком).
    amount_delivery_service — уведомления об увеличении суммы к оплате
    (только при fine_monitor.payable_amount_enabled и
    payable_amount_increase_notifications_enabled), в том же тике после
    новых штрафов."""
    while True:
        try:
            result = await delivery_service.run_once()
            if result.delivered or result.failed or result.flood_wait_hit:
                logger.info(
                    "Client delivery tick: delivered=%d, failed=%d, flood_wait=%s",
                    result.delivered, result.failed, result.flood_wait_hit,
                )
        except Exception:
            logger.exception("Client delivery poller: тик завершился с ошибкой")
        if amount_delivery_service is not None:
            try:
                result = await amount_delivery_service.run_once()
                if result.delivered or result.failed or result.flood_wait_hit:
                    logger.info(
                        "Amount increase delivery tick: delivered=%d, failed=%d, flood_wait=%s",
                        result.delivered, result.failed, result.flood_wait_hit,
                    )
            except Exception:
                logger.exception("Amount increase delivery: тик завершился с ошибкой")

        await asyncio.sleep(_DELIVERY_POLL_INTERVAL_SECONDS)


def build_payable_amount_service(
    fine_monitor, repository, status_tracker, subscription_repository, *, trusted_user_ids,
    external_subscribers=None,
) -> PayableAmountService:
    """settings.fine_monitor.payable_amount_* -> PayableAmountService."""
    client = GeorgianCardAmountClient(GeorgianCardConfig(
        base_url=fine_monitor.payable_amount_gc_base_url,
        merchant_id=fine_monitor.payable_amount_gc_merchant_id,
        page_id=fine_monitor.payable_amount_gc_page_id,
        amount_unit=fine_monitor.payable_amount_gc_amount_unit,
        request_timeout_seconds=fine_monitor.payable_amount_request_timeout_seconds,
    ))
    return PayableAmountService(
        repository, client, status_tracker, subscription_repository,
        tz=ZoneInfo(fine_monitor.timezone),
        external_subscribers=external_subscribers,
        limits=PayableAmountLimits(
            max_sessions_per_day=fine_monitor.payable_amount_max_sessions_per_day,
            max_auto_sessions_per_day=fine_monitor.payable_amount_max_auto_sessions_per_day,
            max_overdue_initial_per_day=fine_monitor.payable_amount_max_overdue_initial_per_day,
            max_stale_refresh_per_day=fine_monitor.payable_amount_max_stale_refresh_per_day,
            max_consecutive_errors=fine_monitor.payable_amount_max_consecutive_errors,
            manual_min_interval=timedelta(hours=fine_monitor.payable_amount_manual_min_interval_hours),
            manual_max_sessions_per_user_per_day=fine_monitor.payable_amount_manual_max_sessions_per_user_per_day,
            blocked_suspension=timedelta(hours=fine_monitor.payable_amount_blocked_suspension_hours),
            auto_delay_seconds=fine_monitor.payable_amount_auto_delay_seconds,
        ),
        trusted_user_ids=frozenset(trusted_user_ids),
        auto_enabled=fine_monitor.payable_amount_auto_checks_enabled,
        overdue_initial_enabled=fine_monitor.payable_amount_overdue_initial_enabled,
        immediate_enabled=fine_monitor.payable_amount_immediate_enabled,
        all_monitored_enabled=fine_monitor.payable_amount_all_monitored_cars_enabled,
        auto_start_time=fine_monitor.payable_amount_auto_time,
        auto_cutoff_time=fine_monitor.payable_amount_auto_cutoff_time,
    )


def build_payment_page_markers(fine_monitor) -> PaymentPageMarkers:
    """settings.fine_monitor.payment_page_*_markers -> PaymentPageMarkers
    (None у payment_failed — встроенный список, см. PaymentPageMarkers)."""
    defaults = PaymentPageMarkers()
    return PaymentPageMarkers(
        already_paid=tuple(fine_monitor.payment_page_already_paid_markers),
        payment_failed=(
            tuple(fine_monitor.payment_page_failed_markers)
            if fine_monitor.payment_page_failed_markers is not None
            else defaults.payment_failed
        ),
        technical_error=tuple(fine_monitor.payment_page_technical_error_markers),
    )


def build_daily_recheck_service(
    fine_monitor, repository, task_repository, check_service, status_tracker, *, gate, plate_filter=None,
) -> DailyRecheckService:
    """settings.fine_monitor.daily_recheck_* -> DailyRecheckService (окно —
    по fine_monitor.timezone)."""
    return DailyRecheckService(
        repository, task_repository, check_service, status_tracker,
        gate=gate,
        tz=ZoneInfo(fine_monitor.timezone),
        start_time=fine_monitor.daily_recheck_time,
        cutoff_time=fine_monitor.daily_recheck_cutoff_time,
        inter_car_delay_seconds=fine_monitor.daily_recheck_inter_car_delay_seconds,
        batch_size=fine_monitor.daily_recheck_batch_size,
        batch_pause_seconds=fine_monitor.daily_recheck_batch_pause_seconds,
        max_plates=fine_monitor.daily_recheck_max_plates,
        max_consecutive_errors=fine_monitor.daily_recheck_max_consecutive_errors,
        scope=fine_monitor.daily_recheck_scope,
        unverified_backlog=fine_monitor.daily_recheck_unverified_backlog,
        plate_filter=plate_filter,
    )



def _max_georgia_bot(
    *, db_path, task_repository, detected_fine_repository, check_service, subscription_service, controller,
    status_tracker, notification_control, settings, payable_amount_service, plate_bootstrap_repository, hooks, client,
):
    """Корутина MAX-бота Грузии из объектов процесса (см.
    reader/max_bot/georgia/embedded.py)."""
    return run_embedded_max_bot("ge", os.environ, functools.partial(
        build_max_georgia_runtime,
        deps=MaxGeorgiaDeps(
            db_path=db_path,
            task_repository=task_repository,
            detected_fine_repository=detected_fine_repository,
            check_service=check_service,
            subscription_service=subscription_service,
            controller=controller,
            status_tracker=status_tracker,
            notification_control=notification_control,
            tz=ZoneInfo(settings.fine_monitor.timezone),
            payment_help_url=f"https://t.me/{settings.public_bot.payment_help_contact_username}",
            payable_amount_service=payable_amount_service,
            plate_bootstrap_repository=plate_bootstrap_repository,
            hooks=hooks,
            manager_alert=telegram_manager_alert(
                client, chat_id=settings.public_bot.support_chat_id, paused=notification_control.is_paused,
            ),
        ),
    ))

async def _run_concurrently(coroutines: list) -> None:
    """Как asyncio.gather, но при ошибке в одной корутине отменяет
    остальные — тот же приём, что и reader/main.py::_run_concurrently (не
    импортируется оттуда напрямую: это отдельный, самостоятельный процесс/
    entrypoint, а не библиотека)."""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    for task in done:
        exc = task.exception()
        if exc is not None:
            raise exc


async def run() -> None:
    settings = load_settings(CONFIG_PATH)
    setup_logging(settings.app.log_level)

    token = read_bot_token()

    # api_id/api_hash — те же учётные данные Telegram-приложения, что и у
    # остального Reader (см. .env) — новых переменных окружения для них не
    # заводим, второе Telegram-приложение не регистрируем: bot-mode
    # Telethon требует api_id/api_hash даже с bot_token, но это не то же
    # самое, что "делить сессию" — .session-файл у бота свой (см. выше).
    missing = [name for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH") if not os.getenv(name)]
    if missing:
        raise ConfigError(
            "Не заданы переменные окружения: " + ", ".join(missing) + ". Заполните .env."
        )
    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]

    _SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)

    db_path = settings.app.users_db_file
    task_repository = FineMonitoringTaskRepository(db_path)
    detected_fine_repository = DetectedFineRepository(db_path)
    user_repository = UserRepository(db_path)
    subscription_repository = FineSubscriptionRepository(db_path)
    conversation_state_repository = BotConversationStateRepository(db_path)
    known_users_repository = BotKnownUsersRepository(db_path)
    delivery_repository = ClientFineDeliveryRepository(db_path)
    # Пауза и граница уведомлений Грузии (см. reader/fines/notification_control.py)
    # — одно состояние на БД, общее с операторским flush'ем main-процесса.
    notification_control = GeorgiaNotificationControl(db_path)
    # Статусы оплаты (см. reader/fines/payment_status.py) — та же БД.
    fine_status_repository = FineStatusRepository(db_path)
    fine_status_tracker = FineStatusTracker(
        fine_status_repository,
        disappearance_min_gap=timedelta(hours=settings.fine_monitor.fine_disappearance_min_gap_hours),
        markers=build_payment_page_markers(settings.fine_monitor),
    )
    # Идемпотентно: статусы для штрафов, которые police.ge показывал на
    # последней успешной проверке (до появления статусов они жили только
    # в detected_fines). Повторный запуск ничего не добавляет.
    seeded = fine_status_tracker.seed_from_detected_fines()
    if seeded:
        logger.info("Georgia fine status: seeded %d receipt statuses from detected_fines", seeded)
    daily_recheck_repository = (
        DailyRecheckRepository(db_path) if settings.fine_monitor.daily_recheck_enabled else None
    )
    # Сумма к оплате (см. docs/georgia-payable-amount.md) — только когда
    # явно включена: таблицы появляются только тогда.
    payable_amount_repository = (
        PayableAmountRepository(db_path) if settings.fine_monitor.payable_amount_enabled else None
    )

    http_client = httpx.AsyncClient(
        base_url="https://police.ge/protocol/",
        headers={"User-Agent": _POLICE_GE_USER_AGENT},
    )
    videos_police_ge_http_client = httpx.AsyncClient(
        base_url=_VIDEOS_POLICE_GE_BASE_URL,
        headers={"User-Agent": _POLICE_GE_USER_AGENT},
    )

    support_repository = None
    esim_shop = None
    stars_recovery = None
    # None, пока не сконструирован ниже (только когда реально нужен) —
    # ТОТ ЖЕ приём, что и у support_repository выше: виден в finally,
    # даже если исключение произошло ДО соответствующего присваивания.
    rednet_checknow_http_client = None
    # Подписки MAX Грузии в общих механизмах (⛔/▶️ менеджера, счётчики,
    # автоматические проверки суммы) — только при MAX_GE_ENABLED=on (см.
    # reader/max_bot/georgia/hooks.py); иначе None и всё как раньше.
    max_ge_hooks = None
    try:
        # Тот же PoliceGeSession/PoliceGeProvider/FineCheckService, что и у
        # операторского Fine Monitor (см. reader/main.py::
        # build_fine_monitor_components) — второй независимый провайдер
        # реализация не заводится, второй экземпляр нужен только потому, что
        # это отдельный ПРОЦЕСС, а не потому, что логика проверки другая.
        # Используется и для immediate-check в Add Car flow, и для
        # 🔎 Проверить сейчас — ни то, ни другое не обходит
        # FineCheckService/дедуп (см. design report Stage 4).
        # Circuit breaker (см. задачу "back off when police.ge is
        # unavailable", production incident 2026-10-21) — ОТДЕЛЬНЫЙ
        # инстанс от reader/main.py (разные процессы, см. комментарий
        # выше про "второй экземпляр нужен только потому, что это
        # отдельный процесс") — обоснование, почему per-process достаточно
        # (а не требуется DB-persisted/cross-process состояние), см.
        # финальный отчёт задачи.
        police_ge_circuit_breaker = PoliceGeCircuitBreaker()
        police_ge_session = PoliceGeSession(
            http_client,
            page_url=settings.fine_monitor.source_url,
            request_timeout=settings.fine_monitor.request_timeout,
            circuit_breaker=police_ge_circuit_breaker,
        )
        # "Fix the Georgia public bot Check Now flow" — rednet_checknow_
        # http_client только когда он реально может понадобиться
        # (validate_collector_api_config() выше уже гарантирует
        # collector_checknow_base_url в этом случае); None иначе, тот же
        # приём, что и у support_repository ниже (см. finally-блок).
        rednet_checknow_http_client = (
            httpx.AsyncClient(base_url=settings.fine_monitor.collector_checknow_base_url)
            if (
                settings.fine_monitor.collector_api_enabled
                and settings.fine_monitor.georgia_checknow_routing != "local"
            )
            else None
        )
        fine_provider = build_check_now_provider(
            settings.fine_monitor, police_ge_session, rednet_client=rednet_checknow_http_client,
        )
        # Тот же общий OPENAI_API_KEY/приём, что и в reader/main.py::
        # build_fine_monitor_components — второй ключ/клиент не заводится.
        translator = (
            FineTranslationService(
                api_key=settings.ocr.openai_api_key,
                model=settings.fine_monitor.translation_model,
            )
            if settings.ocr.openai_api_key
            else None
        )
        check_service = FineCheckService(
            fine_provider, task_repository, detected_fine_repository, translator,
            status_tracker=fine_status_tracker,
            # Уже известная оператору квитанция номера не уведомляется
            # повторно через другую задачу (вечерняя перепроверка трогает
            # и задачи, которые этот штраф раньше не видели).
            dedupe_known_receipts=True,
        )
        # Один массовый проход по police.ge за раз (ручное "🔄 Проверить
        # авто", "fine check-all", вечерняя перепроверка) — см.
        # reader/fines/batch_gate.py.
        batch_gate = BatchCheckGate()

        # client конструируется ДО SubscriptionService — тот же самый бот-
        # клиент передаётся туда как owner_resolver_client (см.
        # reader/public_bot/owner_resolution.py) и как отправитель для
        # client delivery poller'а (см. _TelethonBotSender ниже) —
        # client.start(bot_token=...) вызывается позже — на момент
        # конструирования достаточно самого объекта (тот же приём, что и
        # register(client, ...) ниже, тоже до start()).
        client = TelegramClient(str(_SESSION_PATH), api_id, api_hash)

        # "Georgia fines incremental public-feed monitoring" — та же БД
        # (settings.app.users_db_file), что и у остальных репозиториев этого
        # процесса; None, если НИ public_feed_enabled, НИ collector_api_enabled
        # не включены (см. docstring SubscriptionService.add_car) — add_car()
        # тогда вообще не трогает bootstrap state, поведение не меняется.
        #
        # ИСПРАВЛЕНО (см. задачу "controlled production deployment" + PR #34
        # review): раньше здесь проверялся ТОЛЬКО public_feed_enabled —
        # production-инцидент 2026-10-25 показал, что collector_api_enabled=
        # true САМ ПО СЕБЕ (без public_feed_enabled) должен быть достаточным
        # основанием для существования bootstrap-инфраструктуры в ЭТОМ
        # процессе (REDNET делает polling вместо production — см.
        # GeorgiaCollectorJob, reader/georgia_collector/), но public_feed_
        # enabled=true ТАКЖЕ заставляет reader/main.py (другой процесс, своя
        # копия той же settings.yaml) запланировать in-process
        # GeorgiaPublicFineFeedJob, который на production не может достучаться
        # до police.ge (см. задачу "police.ge reachability") — то есть
        # включение одного флага ради другого процесса ломало цель "ТОЛЬКО
        # ОДИН scheduled collector path активен" (см. "Critical scheduling
        # check"). collector_api_enabled теперь decoupled от public_feed_
        # enabled именно для этого случая — см. bootstrap_infrastructure_
        # needed() выше (единственное место, где это условие определено).
        plate_bootstrap_repository = (
            GeorgiaPlateBootstrapRepository(settings.app.users_db_file)
            if bootstrap_infrastructure_needed(settings.fine_monitor)
            else None
        )
        max_ge_hooks = build_max_georgia_hooks(os.environ, db_path)
        # MAX выключен или подписчик недоступен — номера, которые мониторит
        # только MAX, не проверяются (см. reader/public_bot/unwatched_plates.py).
        unwatched_plate_filter = UnwatchedMaxPlateFilter(subscription_repository, max_ge_hooks)
        subscription_service = SubscriptionService(
            task_repository, subscription_repository, user_repository, check_service,
            owner_resolver_client=client, bot_username=_BOT_USERNAME,
            external_subscribers=max_ge_hooks,
            plate_bootstrap_repository=plate_bootstrap_repository,
            # ▶️ менеджера возвращает отключённые его ⛔ подписки клиентов без
            # повторной рассылки уже известных штрафов.
            restored_history_excluder=functools.partial(
                exclude_known_fines_for_subscription,
                detected_fine_repository=detected_fine_repository, delivery_repository=delivery_repository,
                reason=EXCLUSION_SUBSCRIPTION_RESTORED,
            ),
            # «🔗 Telegram клиента» на уже добавленной машине — без повторной
            # рассылки уже известных штрафов клиенту и менеджеру.
            late_link_history_excluder=functools.partial(
                exclude_known_fines_for_subscription,
                detected_fine_repository=detected_fine_repository, delivery_repository=delivery_repository,
                reason=EXCLUSION_LATE_CLIENT_LINK,
            ),
        )
        # "📊 Статистика" (trusted-operator-only) — поверх уже открытых
        # known_users_repository/subscription_repository/
        # detected_fine_repository, без отдельной БД/tracking-таблицы.
        statistics_service = BotStatisticsService(
            known_users_repository, subscription_repository, detected_fine_repository,
        )
        # Trusted-manager "🔄 Проверить авто со штрафами" (см. задачу
        # "manager Statistics / refresh для обоих ботов") — переиспользует
        # ТЕ ЖЕ task_repository/check_service, что и всё остальное выше,
        # никакой отдельной проверки police.ge не заводит.
        debt_refresh_service = DebtRefreshService(task_repository, check_service, gate=batch_gate)

        # "📸 Проверить протокол" (см. задачу) — ОТДЕЛЬНЫЙ сайт
        # (videos.police.ge, не police.ge/protocol), поэтому отдельная
        # сессия/провайдер, НЕ переиспользующие FineCheckService (см.
        # задачу п.5: "не смешивать с текущим FineCheckService").
        # Ephemeral store — единственное состояние этого процесса,
        # сознательно НЕ переживающее restart (см. модуль docstring
        # protocol_check_ephemeral_store.py).
        videos_police_ge_session = VideosPoliceGeSession(
            videos_police_ge_http_client, request_timeout=_VIDEOS_POLICE_GE_REQUEST_TIMEOUT,
        )
        protocol_check_provider = ProtocolCheckProvider(videos_police_ge_session)
        protocol_check_ephemeral_store = ProtocolCheckEphemeralStore()

        # Скрытая "fine check-all" (см. задачу "add silent Georgia full
        # database check command") — ТОТ ЖЕ authoritative check_service, что
        # и debt_refresh_service выше (см. задачу п.3: "не писать отдельный
        # police.ge client/parser/check implementation") — единственное
        # новое: progress-сообщение через уже подключённый client (см.
        # _TelethonProgressSender). fine_admin_user_ids — settings.
        # fine_monitor.allowed_user_ids (см. задачу п.6) — ОТДЕЛЬНЫЙ список
        # от trusted_operator_user_ids ниже, намеренно не смешиваются.
        full_check_service = FullCheckService(
            task_repository, check_service, _TelethonProgressSender(client), gate=batch_gate,
        )

        # Ежедневная вечерняя перепроверка (см. reader/public_bot/
        # daily_recheck.py) — только когда явно включена в config.yaml:
        # она добавляет запросы к police.ge через REDNET.
        daily_recheck_service = None
        if daily_recheck_repository is not None:
            daily_recheck_service = build_daily_recheck_service(
                settings.fine_monitor, daily_recheck_repository, task_repository, check_service,
                fine_status_tracker, gate=batch_gate, plate_filter=unwatched_plate_filter,
            )
            logger.info(
                "Georgia daily recheck enabled: %s-%s %s, scope %s, at most %d plates, unverified backlog %s",
                settings.fine_monitor.daily_recheck_time.strftime("%H:%M"),
                settings.fine_monitor.daily_recheck_cutoff_time.strftime("%H:%M"), settings.fine_monitor.timezone,
                daily_recheck_service.scope, daily_recheck_service.max_plates,
                "on" if settings.fine_monitor.daily_recheck_unverified_backlog else "off",
            )

        # "ВРЕМЕННЫЙ manager workflow для Georgia fines bot" (см. задачу) —
        # None, когда НИ public-feed архитектура, НИ collector_api_enabled не
        # включены в этой сборке (ТОТ ЖЕ guard, что и у plate_bootstrap_
        # repository выше) — тогда georgia_plate_bootstrap_state вообще не
        # используется нигде в этом процессе, manual-bootstrap кнопки/команда
        # просто не работают (см. ConversationController._manual_bootstrap
        # докстрок). ТОТ ЖЕ
        # task_repository/detected_fine_repository/check_service, что и у
        # всего остального выше — ни второго соединения с БД, ни второго
        # fingerprint/dedup/notification пути не заводится (см.
        # reader/public_bot/manual_bootstrap_service.py модульный докстрок).
        manual_bootstrap_service = (
            ManualBootstrapService(
                plate_bootstrap_repository, task_repository, detected_fine_repository, check_service,
                subscription_repository=subscription_repository,
                tz=ZoneInfo(settings.fine_monitor.timezone),
            )
            if plate_bootstrap_repository is not None
            else None
        )

        # "Georgia remote collector architecture (REDNET)" (см. задачу) —
        # узкий internal API для REDNET-коллектора, явно включённый через
        # collector_api_enabled (по умолчанию False — существующий production
        # ничего не обязан менять). Не требует public_feed_enabled=true (см.
        # исправленный guard у plate_bootstrap_repository выше) — НАМЕРЕННО:
        # production-инцидент 2026-10-25 показал, что public_feed_enabled=true
        # заставил бы ДРУГОЙ процесс (reader/main.py) при своём следующем
        # restart запланировать in-process GeorgiaPublicFineFeedJob, который
        # не может достучаться до police.ge с production IP — ломая цель
        # "только один scheduled collector path активен" (см. "Critical
        # scheduling check"). ЖИВЁТ именно в этом процессе (а не
        # reader/main.py), а не потому что это "главный" процесс — потому что
        # только здесь есть bot-mode `client` (@ProtocolGEbot), которым можно
        # отправить клиенту прямое "штрафов не найдено" (см.
        # collector_ingest_service.py) той же identity, в которую он уже
        # пишет — отправка из reader/main.py выглядела бы как сообщение от
        # другого бота.
        validate_collector_api_config(settings)
        collector_api_coroutine = None
        if settings.fine_monitor.collector_api_enabled:
            collector_ingest_service = CollectorIngestService(
                task_repository, detected_fine_repository, check_service,
                plate_bootstrap_repository, manual_bootstrap_service,
                plate_filter=unwatched_plate_filter,
            )
            collector_api_coroutine = run_collector_api_forever(
                collector_ingest_service,
                hmac_secret=settings.fine_monitor.collector_hmac_secret,
                telegram_client=client,
                host=settings.fine_monitor.collector_api_host,
                port=settings.fine_monitor.collector_api_port,
                notification_paused=notification_control.is_paused,
            )

        payable_amount_service = None
        amount_delivery_service = None
        if payable_amount_repository is not None:
            payable_amount_service = build_payable_amount_service(
                settings.fine_monitor, payable_amount_repository, fine_status_tracker, subscription_repository,
                trusted_user_ids=settings.public_bot.trusted_operator_user_ids,
                external_subscribers=max_ge_hooks,
            )
            # Уведомления об увеличении — отдельный флаг; граница включения
            # хранится в БД (события до неё не рассылаются никогда).
            increase_notifications = settings.fine_monitor.payable_amount_increase_notifications_enabled
            payable_amount_repository.set_increase_notifications(
                enabled=increase_notifications, at=datetime.now(timezone.utc),
            )
            # Сервис нужен и при выключенных уведомлениях: ответ на «🔄 Уточнить
            # сумму» исключает показанное увеличение для своего чата.
            amount_delivery_service = AmountIncreaseDeliveryService(
                payable_amount_repository, subscription_repository, fine_status_tracker, _TelethonBotSender(client),
                tz=ZoneInfo(settings.fine_monitor.timezone),
                payment_help_contact_username=settings.public_bot.payment_help_contact_username,
                notification_control=notification_control,
            )
            logger.info(
                "Georgia payable amount enabled: Georgian Card %s, auto checks %s, overdue initial %s, "
                "immediate %s, all monitored cars %s (stale catch-up %d/day), increase notifications %s",
                "configured" if settings.fine_monitor.payable_amount_gc_merchant_id
                and settings.fine_monitor.payable_amount_gc_page_id else "NOT configured",
                "on" if payable_amount_service.auto_enabled else "off",
                "on" if payable_amount_service.auto_enabled
                and settings.fine_monitor.payable_amount_overdue_initial_enabled else "off",
                "on" if payable_amount_service.auto_enabled
                and settings.fine_monitor.payable_amount_overdue_initial_enabled
                and settings.fine_monitor.payable_amount_immediate_enabled else "off",
                "on" if payable_amount_service.auto_enabled
                and settings.fine_monitor.payable_amount_all_monitored_cars_enabled else "off",
                settings.fine_monitor.payable_amount_max_stale_refresh_per_day,
                "on" if increase_notifications else "off",
            )

        controller = ConversationController(
            conversation_state_repository,
            subscription_service,
            statistics_service,
            known_users_repository,
            tz=ZoneInfo(settings.fine_monitor.timezone),
            trusted_operator_user_ids=frozenset(settings.public_bot.trusted_operator_user_ids),
            payment_help_contact_username=settings.public_bot.payment_help_contact_username,
            debt_refresh_service=debt_refresh_service,
            protocol_check_provider=protocol_check_provider,
            protocol_check_ephemeral_store=protocol_check_ephemeral_store,
            full_check_service=full_check_service,
            fine_admin_user_ids=frozenset(settings.fine_monitor.allowed_user_ids),
            manual_bootstrap_service=manual_bootstrap_service,
            fine_status_tracker=fine_status_tracker,
            daily_recheck_service=daily_recheck_service,
            payable_amount_service=payable_amount_service,
            amount_delivery_service=amount_delivery_service,
            client_name_repository=CarClientNameRepository(settings.app.users_db_file),
        )

        # «👨‍💼 Оператор»: живой диалог через группу менеджеров (общая
        # реализация reader/protocol_support, bot_key='ge').
        support_repository = ProtocolSupportRepository(settings.app.users_db_file)
        support = ProtocolSupportService(
            support_repository, BotProfile(key="ge", username=_BOT_USERNAME, flag="🇬🇪"),
            TelethonSupportGateway(
                client, user_main_menu=lambda: main_menu_keyboard(is_trusted=False),
                # меню именно этого клиента: кнопка eSIM — только допущенным (иначе как раньше)
                user_main_menu_for=lambda user_id: main_menu_keyboard(is_trusted=False, user_id=user_id),
            ),
            support_chat_id=settings.public_bot.support_chat_id, is_trusted=controller.is_trusted,
        )
        # «📶 Интернет в Грузии» (reader/esim_shop): GESHTRAFBOT_ESIM_ENABLED по умолчанию
        # выключен — тогда esim_shop=None, меню и обработчики в точности прежние. Включён —
        # кнопка и раздел только у допущенных (GESHTRAFBOT_ESIM_ALLOWED_IDS / _PUBLIC=1).
        esim_stars_spool = settings.app.users_db_file.parent / "esim_stars_ge.sqlite3"
        esim_shop = build_esim_shop(
            "GE", os.environ,
            main_menu=lambda trusted, user_id: main_menu_keyboard(is_trusted=trusted, user_id=user_id),
            main_menu_text=GE_MAIN_MENU_TEXT, reset_conversation=controller.reset_conversation,
            stars_spool_path=esim_stars_spool,
        )
        if esim_shop is not None:
            public_bot_keyboards.ESIM_MENU_LABEL_FOR = esim_shop.menu_label_for
            logger.info("✔ Раздел eSIM включён (%s): %s", esim_shop.label, esim_shop.settings.audience)
        # Принятые, но не записанные сервисом оплаты Stars — повтор и при выключенном разделе/Stars
        # (файла очереди нет — None, ничего не делается).
        stars_recovery = build_stars_recovery("GE", os.environ, spool_path=esim_stars_spool, shop=esim_shop)
        register(
            client, controller, known_users_repository, support=support,
            manager_chat_id=settings.public_bot.support_chat_id,
            notification_paused=notification_control.is_paused,
            esim=esim_shop,
        )
        if esim_shop is not None:
            esim_shop.attach_payment_handlers(client)   # только при GESHTRAFBOT_ESIM_STARS=1
        register_support_group_handlers(client, support)

        delivery_service = ClientDeliveryService(
            detected_fine_repository, subscription_repository, delivery_repository,
            _TelethonBotSender(client),
            tz=ZoneInfo(settings.fine_monitor.timezone),
            payment_help_contact_username=settings.public_bot.payment_help_contact_username,
            status_lookup=fine_status_tracker,
            notification_control=notification_control,
        )

        # token передаётся ЗДЕСЬ и только здесь.
        await client.start(bot_token=token)
        # f-string от _BOT_USERNAME, а не отдельный hardcode — так лог
        # всегда отражает реально сконфигурированную identity (см. audit
        # report: используется как сигнал верификации при переключении бота).
        logger.info(f"✔ @{_BOT_USERNAME} подключён")

        # Бот и client delivery poller работают в одном event loop'е,
        # параллельно, без второго Telegram-подключения (poller использует
        # ТОТ ЖЕ уже подключённый client через _TelethonBotSender). Ошибка
        # одного не должна тихо остановить другой незамеченной — тот же
        # принцип, что и в reader/main.py::run().
        background_tasks = [
            client.run_until_disconnected(),
            _run_delivery_poller(
                delivery_service,
                amount_delivery_service
                if settings.fine_monitor.payable_amount_increase_notifications_enabled else None,
            ),
        ]
        if collector_api_coroutine is not None:
            background_tasks.append(collector_api_coroutine)
        if esim_shop is not None:
            # Никогда не падает (fail-open): сбой eSIM не останавливает бота штрафов.
            background_tasks.append(run_esim_delivery_poller(esim_shop, client))
        if stars_recovery is not None:
            background_tasks.append(run_stars_recovery(stars_recovery))   # завершается, когда очередь пуста
        if daily_recheck_service is not None:
            background_tasks.append(run_daily_recheck_loop(daily_recheck_service))
        if payable_amount_service is not None and payable_amount_service.auto_enabled:
            background_tasks.append(run_payable_amount_loop(payable_amount_service))
        # MAX-бот Грузии (см. reader/max_bot/georgia/embedded.py) — из тех же
        # объектов процесса; MAX_GE_ENABLED != on — сразу завершается, ошибки
        # MAX наружу не выходят (run_supervised), Telegram не затрагивают.
        # MAX включён, но хуки не собрались — MAX-бот не запускается: без
        # хуков ⛔/▶️ менеджера и проверки суммы не видели бы MAX-подписок.
        if max_ge_hooks is None and embedded_max_bot_config("ge", os.environ, log=False) is not None:
            logger.error("MAX GE: хуки подписок не собраны — MAX-бот Грузии не запущен, Telegram работает как обычно")
        else:
            background_tasks.append(_max_georgia_bot(
                db_path=db_path, task_repository=task_repository, detected_fine_repository=detected_fine_repository,
                check_service=check_service, subscription_service=subscription_service, controller=controller,
                status_tracker=fine_status_tracker, notification_control=notification_control,
                settings=settings, payable_amount_service=payable_amount_service,
                plate_bootstrap_repository=plate_bootstrap_repository, hooks=max_ge_hooks, client=client,
            ))
        await _run_concurrently(background_tasks)
    finally:
        await http_client.aclose()
        await videos_police_ge_http_client.aclose()
        if rednet_checknow_http_client is not None:
            await rednet_checknow_http_client.aclose()
        task_repository.close()
        detected_fine_repository.close()
        user_repository.close()
        subscription_repository.close()
        conversation_state_repository.close()
        known_users_repository.close()
        if support_repository is not None:
            support_repository.close()
        delivery_repository.close()
        notification_control.close()
        fine_status_repository.close()
        if daily_recheck_repository is not None:
            daily_recheck_repository.close()
        if payable_amount_repository is not None:
            payable_amount_repository.close()
        if max_ge_hooks is not None:
            max_ge_hooks.close()
        if esim_shop is not None:
            await esim_shop.aclose()
        if stars_recovery is not None:
            await stars_recovery.aclose()


def main() -> None:
    try:
        asyncio.run(run())
    except ConfigError as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        sys.exit(0)


if __name__ == "__main__":
    main()
