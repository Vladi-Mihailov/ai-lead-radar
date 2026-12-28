import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402

from reader.checkout.lock_repository import CheckoutLockRepository  # noqa: E402
from reader.checkout.payment_gateway import (  # noqa: E402
    CardSecrets,
    CardSecretsError,
    PlaywrightBankGatewayClient,
    PlaywrightBrowserLauncher,
)
from reader.checkout.personal_info import OcrPersonalInfoProvider  # noqa: E402
from reader.checkout.reference_data import TplReferenceDataClient  # noqa: E402
from reader.checkout.service import CheckoutService  # noqa: E402
from reader.checkout.telegram_integration import CheckoutReplyHandler  # noqa: E402
from reader.checkout.tpl_client import TplGeClient  # noqa: E402
from reader.commands.album_collector import AlbumCollector  # noqa: E402
from reader.commands.dispatcher import CommandDispatcher  # noqa: E402
from reader.commands.fine import FineCommand  # noqa: E402
from reader.commands.insurance_ocr import InsuranceOcrCommand  # noqa: E402
from reader.core.engine import MatchEngine  # noqa: E402
from reader.core.pipeline import Pipeline  # noqa: E402
from reader.dm_campaigns.context import DmContextBuilder  # noqa: E402
from reader.dm_campaigns.draft_prompt import SenderPersona  # noqa: E402
from reader.dm_campaigns.draft_service import DmDraftService  # noqa: E402
from reader.dm_campaigns.feedback import DmFeedbackRepository, FeedbackRetriever  # noqa: E402
from reader.dm_campaigns.observer import DmOutreachObserver  # noqa: E402
from reader.dm_campaigns.outreach_repository import DmOutreachRepository  # noqa: E402
from reader.dm_campaigns.processor import DmDraftProcessor  # noqa: E402
from reader.dm_campaigns.recent_messages import RecentMessageRepository  # noqa: E402
from reader.dm_campaigns.repository import DmCampaignRepository  # noqa: E402
from reader.dm_campaigns.sender_client import build_session_exists  # noqa: E402
from reader.dm_campaigns.sender_selection import SenderSelector  # noqa: E402
from reader.dm_campaigns.sender_state import DmSenderStateRepository  # noqa: E402
from reader.dm_campaigns.source_access import DmSourceAccessRepository  # noqa: E402
from reader.fines.check_service import FineCheckService  # noqa: E402
from reader.fines.detected_fine_repository import DetectedFineRepository  # noqa: E402
from reader.fines.notification_control import GeorgiaNotificationControl  # noqa: E402
from reader.fines.notification_coordinator import FineNotificationCoordinator  # noqa: E402
from reader.fines.payable_amount import PayableAmountRepository  # noqa: E402
from reader.fines.payment_status import FineStatusRepository, FineStatusTracker  # noqa: E402
from reader.fines.plate_bootstrap_repository import GeorgiaPlateBootstrapRepository  # noqa: E402
from reader.fines.police_ge_circuit_breaker import PoliceGeCircuitBreaker  # noqa: E402
from reader.fines.police_ge_provider import PoliceGeProvider  # noqa: E402
from reader.fines.police_ge_session import PoliceGeSession  # noqa: E402
from reader.fines.public_feed_seen_repository import GeorgiaPublicFeedSeenRepository  # noqa: E402
from reader.fines.public_feed_state_repository import GeorgiaPublicFeedStateRepository  # noqa: E402
from reader.fines.task_repository import FineMonitoringTaskRepository  # noqa: E402
from reader.fines.translation import FineTranslationService  # noqa: E402
from reader.groups import Group, GroupLoadError, load_groups  # noqa: E402
from reader.inviter.repository import TelegramAccountRepository  # noqa: E402
from reader.jobs.archive_fine_job import ArchiveFineJob  # noqa: E402
from reader.jobs.fine_job import FineJob  # noqa: E402
from reader.jobs.georgia_public_feed_job import GeorgiaPublicFineFeedJob  # noqa: E402
from reader.jobs.notification_flush_job import NotificationFlushJob  # noqa: E402
from reader.jobs.scheduler import Scheduler  # noqa: E402
from reader.lead_ai.service import LeadAiService  # noqa: E402
from reader.logging_setup import setup_logging  # noqa: E402
from reader.notifications.telegram_notification_service import (  # noqa: E402
    TelegramNotificationService,
)
from reader.ocr.service import OcrService  # noqa: E402
from reader.public_bot.amount_delivery_service import AmountIncreaseOperatorNotifier  # noqa: E402
from reader.public_bot.subscription_repository import FineSubscriptionRepository  # noqa: E402
from reader.public_bot.subscription_service import (  # noqa: E402
    extend_client_bot_task_if_still_needed,
)
from reader.scenarios import (  # noqa: E402
    KeywordMatcher,
    Scenario,
    ScenarioLoadError,
    load_scenarios,
)
from reader.settings import ConfigError, Settings, load_settings  # noqa: E402
from reader.sinks.console_sink import ConsoleSink  # noqa: E402
from reader.sinks.file_sink import FileSink  # noqa: E402
from reader.sinks.lead_ai_sink import LeadAiSink  # noqa: E402
from reader.sinks.telegram_sink import TelegramSink  # noqa: E402
from reader.sources.telegram_source import TelegramSource  # noqa: E402
from reader.users.repository import UserRepository  # noqa: E402

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger(__name__)

_SCHEDULER_POLL_INTERVAL_SECONDS = 30.0
_POLICE_GE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def resolve_notification_chat_ids(settings: Settings) -> list[int | str]:
    """fine_monitor.notification_chat_ids, а если пусто — тот же чат(ы), куда
    уже уходят лиды (app.lead_forward_to / LEAD_FORWARD_TO)."""
    return settings.fine_monitor.notification_chat_ids or settings.app.lead_forward_to


def resolve_allowed_user_ids(settings: Settings) -> list[int]:
    """fine_monitor.allowed_user_ids как есть, без автофоллбэка: пустой
    список — штатное значение этой функции, отклонять его — забота
    validate_fine_monitor_config(), а не этой функции (см. её докстрок)."""
    return settings.fine_monitor.allowed_user_ids


def _georgia_remote_collector_mode_active(fine_monitor) -> bool:
    """True, если что-то ДРУГОЕ, помимо per-car FineJob/ArchiveFineJob, уже
    отвечает за проверку Georgia-номеров через police.ge — public_feed_
    enabled (in-process public-feed job) ИЛИ collector_api_enabled (REDNET
    remote collector architecture). См. задачу "fix the remaining issues
    discovered during live testing" — production-инцидент: с
    collector_api_enabled=true (REDNET реально опрашивает police.ge), но
    БЕЗ этой проверки, FineJob/ArchiveFineJob всё равно продолжали
    планироваться здесь и пытались обратиться к police.ge НАПРЯМУЮ с
    German IP (заблокирован, см. задачу "police.ge reachability") — каждый
    цикл проваливался целиком (circuit breaker open, "skipped 220/293
    task(s)"), ничего не проверяя. ТОТ ЖЕ приём, что и reader/public_bot/
    main.py::bootstrap_infrastructure_needed() — любой из двух флагов
    достаточен."""
    return fine_monitor.public_feed_enabled or fine_monitor.collector_api_enabled


def build_fine_monitor_components(
    settings: Settings,
    source: TelegramSource,
    task_repository: FineMonitoringTaskRepository,
    detected_fine_repository: DetectedFineRepository,
    http_client: httpx.AsyncClient,
    notification_chat_ids: list[int | str],
    allowed_user_ids: list[int],
    user_repository: UserRepository | None = None,
    client_subscription_repository: FineSubscriptionRepository | None = None,
    plate_bootstrap_repository: GeorgiaPlateBootstrapRepository | None = None,
    feed_state_repository: GeorgiaPublicFeedStateRepository | None = None,
    feed_seen_repository: GeorgiaPublicFeedSeenRepository | None = None,
    notification_control: GeorgiaNotificationControl | None = None,
    payable_amount_repository: PayableAmountRepository | None = None,
    fine_status_tracker: FineStatusTracker | None = None,
) -> tuple[FineJob, Scheduler, TelegramNotificationService, CommandDispatcher, FineCommand]:
    """Чистая сборка зависимостей мониторинга штрафов — без единого await,
    без обращения к сети/Telegram (конструкторы ничего не подключают, только
    сохраняют переданное). Вынесено отдельно от _run_fine_monitor именно
    для того, чтобы это можно было проверить unit/integration-тестом без
    реального HTTP и Telegram (см. test_main_wiring.py).

    user_repository — тот же самый UserRepository, что уже открыт в run()
    для Pipeline/TelegramSource (settings.app.users_db_file) — второе
    соединение с users.db не открывается. Нужен только для того, чтобы
    уведомление о новом штрафе показывало Telegram-пользователя, добавившего
    машину в мониторинг (см. FineNotificationCoordinator); None — тоже
    рабочий вариант (уведомление тогда покажет "Telegram: ID N").

    client_subscription_repository (см. design report Stage 4) — тот же
    приём: реальный экземпляр включает pre_complete_hook для client_bot-
    scope FineJob (см. extend_client_bot_task_if_still_needed), None —
    хук просто не подключается (client_bot-задачи заканчиваются как
    раньше, без пересчёта под ещё действующие подписки) — как и с
    user_repository=None, отсутствие не должно ронять запуск.

    plate_bootstrap_repository/feed_state_repository/feed_seen_repository
    (см. задачу "Georgia fines incremental public-feed monitoring") —
    None (по умолчанию, И всегда, когда settings.fine_monitor.
    public_feed_enabled=False) означает "public-feed архитектура выключена
    в этой сборке": fine_job/client_fine_job/archive_fine_job проверяют
    ВСЕ активные задачи как раньше, GeorgiaPublicFineFeedJob не создаётся
    и не регистрируется в Scheduler'е вовсе — поведение полностью
    совпадает с тем, что было до этой задачи."""
    fine_monitor = settings.fine_monitor
    tz = ZoneInfo(fine_monitor.timezone)

    notification_service = TelegramNotificationService(
        source.client, notification_chat_ids, fine_monitor.source_url
    )
    # notification_control — пауза и граница уведомлений Грузии (см.
    # reader/fines/notification_control.py): общая с ботом таблица в той же
    # БД, читается на каждом flush, поэтому пауза не требует перезапуска.
    notification_coordinator = FineNotificationCoordinator(
        detected_fine_repository, task_repository, notification_service, user_repository,
        notification_control=notification_control,
    )

    # Circuit breaker (см. задачу "back off when police.ge is
    # unavailable", production incident 2026-10-21) — один инстанс на
    # ВЕСЬ процесс (fine_job/client_fine_job/archive_fine_job делят ОДИН
    # и тот же check_service/police_ge_session выше, см. design report
    # про "ни второго обращения к police.ge, ни второго notification
    # flow"), поэтому один breaker здесь уже покрывает ВСЕ три job'а.
    police_ge_circuit_breaker = PoliceGeCircuitBreaker()
    police_ge_session = PoliceGeSession(
        http_client,
        page_url=fine_monitor.source_url,
        request_timeout=fine_monitor.request_timeout,
        circuit_breaker=police_ge_circuit_breaker,
    )
    fine_provider = PoliceGeProvider(police_ge_session)
    # Тот же общий OPENAI_API_KEY, что и у OCR/lead_ai (settings.ocr.
    # openai_api_key, см. reader/fines/translation.py) — второй ключ не
    # заводится. None ключа -> translator=None -> клиент/оператор видят
    # оригинальный грузинский текст вместо перевода (см. задачу: config
    # gap, а не ошибка запуска — тот же приём, что и с "insurance ocr").
    translator = (
        FineTranslationService(
            api_key=settings.ocr.openai_api_key, model=fine_monitor.translation_model,
        )
        if settings.ocr.openai_api_key
        else None
    )
    check_service = FineCheckService(
        fine_provider, task_repository, detected_fine_repository, translator,
    )

    # scope="operator" — явно (не None/list_active()): партиционирование
    # по monitoring_scope (см. reader/fines/models.py, Stage 1) требует,
    # чтобы ОБА FineJob-инстанса фильтровали, иначе client_bot-задачи
    # проверялись бы и здесь, и в client_fine_job ниже одновременно (см.
    # design report Stage 4, раздел "как исключается двойная проверка").
    # Для существующих production-данных это не меняет НИ ОДНОГО результата:
    # все сегодняшние задачи уже monitoring_scope='operator' по умолчанию
    # (см. Stage 1 миграцию) — меняется только код, не поведение для уже
    # существующих строк.
    fine_job = FineJob(
        task_repository=task_repository,
        check_service=check_service,
        notification_coordinator=notification_coordinator,
        run_times=fine_monitor.check_times,
        tz=tz,
        archive_check_enabled=fine_monitor.archive_check_enabled,
        archive_check_hour=fine_monitor.archive_check_hour,
        archive_interval_days=fine_monitor.archive_interval_days,
        scope="operator",
        plate_bootstrap_repository=plate_bootstrap_repository,
    )

    # Второй, независимый job — та же логика (тот же класс FineJob), но
    # только для задач, поставленных на мониторинг через @GEShtrafbot (см.
    # reader/public_bot/) — 2 раза в сутки (fine_monitor.client_check_times)
    # вместо 3, и с pre_complete_hook, который продлевает задачу вместо
    # завершения, пока у неё остаются действующие подписки (см. design
    # report Stage 4, раздел "Task lifecycle"). Тот же
    # task_repository/check_service/notification_coordinator, что и у
    # fine_job/archive_fine_job — ни второго обращения к police.ge, ни
    # второго notification flow не создаётся.
    client_pre_complete_hook = (
        partial(
            extend_client_bot_task_if_still_needed,
            task_repository=task_repository,
            subscription_repository=client_subscription_repository,
        )
        if client_subscription_repository is not None
        else None
    )
    client_fine_job = FineJob(
        task_repository=task_repository,
        check_service=check_service,
        notification_coordinator=notification_coordinator,
        run_times=fine_monitor.client_check_times,
        tz=tz,
        archive_check_enabled=fine_monitor.archive_check_enabled,
        archive_check_hour=fine_monitor.archive_check_hour,
        archive_interval_days=fine_monitor.archive_interval_days,
        scope="client_bot",
        name="fine_monitoring_client_bot",
        pre_complete_hook=client_pre_complete_hook,
        plate_bootstrap_repository=plate_bootstrap_repository,
    )

    # Третий, независимый job — архивные проверки (см. докстрок
    # ArchiveFineJob) для задач, у которых обычный период уже закончился
    # (не различает scope — та же логика для операторских и client_bot
    # задач, см. design report). Тот же task_repository/check_service/
    # notification_coordinator, что и у fine_job — ни второго обращения к
    # police.ge, ни второго notification flow не создаётся.
    archive_fine_job = ArchiveFineJob(
        task_repository=task_repository,
        check_service=check_service,
        notification_coordinator=notification_coordinator,
        enabled=fine_monitor.archive_check_enabled,
        hour=fine_monitor.archive_check_hour,
        interval_days=fine_monitor.archive_interval_days,
        daily_limit=fine_monitor.archive_daily_limit,
        tz=tz,
        plate_bootstrap_repository=plate_bootstrap_repository,
    )

    # Четвёртый job — НЕ проверяет штрафы, только максимально часто (на
    # каждом тике Scheduler'а) доставляет оператору уже накопленные, но ещё
    # не отправленные штрафы (см. reader/jobs/notification_flush_job.py) —
    # чтобы immediate-check из @GEShtrafbot (Add Car / 🔎 Проверить сейчас)
    # не ждал следующего планового запуска fine_job/client_fine_job (см.
    # design report Stage 4, раздел "Immediate-check race handling").
    # flush_pending() ВСЕГДА вызывается только отсюда и из конца run() у
    # fine_job/client_fine_job/archive_fine_job — все четыре живут в ОДНОМ
    # Scheduler'е, который выполняет job'ы строго последовательно (см.
    # Scheduler.tick()), поэтому конкурирующего вызова не бывает даже
    # внутри одного процесса, не говоря уже о бот-процессе (который вообще
    # не имеет доступа к notification_coordinator).
    # Увеличение суммы к оплате (см. AmountIncreaseOperatorNotifier) — тот же
    # тик, тот же канал и те же получатели, что у новых штрафов; только когда
    # сумма к оплате включена (payable_amount_repository передан).
    amount_increase_notifier = (
        AmountIncreaseOperatorNotifier(
            payable_amount_repository, fine_status_tracker, notification_service,
            user_repository=user_repository, notification_control=notification_control,
        )
        if payable_amount_repository is not None and fine_status_tracker is not None
        else None
    )
    notification_flush_job = NotificationFlushJob(notification_coordinator, amount_increase_notifier)

    # См. задачу "fix the remaining issues discovered during live testing" —
    # production-инцидент: fine_job/client_fine_job/archive_fine_job
    # раньше планировались БЕЗУСЛОВНО, даже когда REDNET remote collector
    # (или in-process public feed) уже ЕДИНСТВЕННО отвечает за проверку
    # police.ge для Georgia — каждый их цикл безрезультатно проваливался
    # (circuit breaker open, German IP заблокирован police.ge, см.
    # _georgia_remote_collector_mode_active() докстрок). Объекты
    # fine_job/client_fine_job/archive_fine_job по-прежнему КОНСТРУИРУЮТСЯ
    # безусловно выше (нужны FineCommand для "fine status"/ручных "fine
    # check"/"fine update-all" — те остаются доступны даже в remote-режиме
    # для намеренной ручной диагностики, см. задачу) — меняется ТОЛЬКО то,
    # планирует ли их Scheduler автоматически.
    georgia_remote_mode = _georgia_remote_collector_mode_active(fine_monitor)
    jobs: list = []
    if not georgia_remote_mode:
        jobs.extend([fine_job, client_fine_job, archive_fine_job])
    else:
        logger.info(
            "Georgia FineJob/ArchiveFineJob scheduling disabled -- remote "
            "collector mode active (public_feed_enabled=%s, collector_api_enabled=%s)",
            fine_monitor.public_feed_enabled, fine_monitor.collector_api_enabled,
        )
    jobs.append(notification_flush_job)

    # Пятый job — ТОЛЬКО когда public-feed архитектура включена (см. задачу
    # "Georgia fines incremental public-feed monitoring" + докстрок этой
    # функции про plate_bootstrap_repository/feed_state_repository/
    # feed_seen_repository=None). ТОТ ЖЕ police_ge_session/circuit
    # breaker/check_service, что и у fine_job/client_fine_job/
    # archive_fine_job выше — ни второго HTTP-клиента, ни второго
    # notification flow не создаётся.
    if (
        fine_monitor.public_feed_enabled
        and plate_bootstrap_repository is not None
        and feed_state_repository is not None
        and feed_seen_repository is not None
    ):
        georgia_public_feed_job = GeorgiaPublicFineFeedJob(
            police_ge_session,
            task_repository,
            check_service,
            feed_state_repository,
            feed_seen_repository,
            run_times=fine_monitor.public_feed_times,
            tz=tz,
            max_pages_per_cycle=fine_monitor.public_feed_max_pages_per_cycle,
            first_run_max_pages=fine_monitor.public_feed_first_run_max_pages,
            retention_days=fine_monitor.public_feed_seen_retention_days,
        )
        jobs.append(georgia_public_feed_job)
        logger.info(
            "Georgia public fine feed monitoring enabled (times=%s, timezone=%s)",
            [t.strftime("%H:%M") for t in fine_monitor.public_feed_times],
            fine_monitor.timezone,
        )

    scheduler = Scheduler(jobs, poll_interval_seconds=_SCHEDULER_POLL_INTERVAL_SECONDS)

    command_dispatcher = CommandDispatcher(
        source.client, notification_chat_ids[0], allowed_user_ids
    )
    fine_command = FineCommand(
        task_repository=task_repository,
        check_service=check_service,
        notification_coordinator=notification_coordinator,
        scheduler=scheduler,
        fine_job=fine_job,
        detected_fine_repository=detected_fine_repository,
        run_times=fine_monitor.check_times,
        tz=tz,
        user_repository=user_repository,
        telegram_client=source.client,
    )

    return fine_job, scheduler, notification_service, command_dispatcher, fine_command


def validate_fine_monitor_config(settings: Settings, notification_chat_ids: list[int | str]) -> None:
    """Fail-fast проверки перед запуском мониторинга штрафов — вынесены в
    отдельную синхронную функцию, чтобы их можно было проверить тестом без
    реального Telegram-клиента (см. test_main_wiring.py)."""
    if not notification_chat_ids:
        raise ConfigError(
            "fine_monitor.enabled=true, но не задан ни fine_monitor.notification_chat_ids, "
            "ни app.lead_forward_to (LEAD_FORWARD_TO) — некуда отправлять уведомления и "
            "не в каком чате слушать команды"
        )

    if not settings.fine_monitor.allowed_user_ids:
        raise ConfigError(
            "fine_monitor.allowed_user_ids не настроен.\n"
            "Добавьте Telegram User ID операторов, которым разрешено выполнять команды fine."
        )


async def _run_fine_monitor(
    settings: Settings,
    source: TelegramSource,
    task_repository: FineMonitoringTaskRepository,
    detected_fine_repository: DetectedFineRepository,
    user_repository: UserRepository | None = None,
    client_subscription_repository: FineSubscriptionRepository | None = None,
) -> None:
    """Композиция мониторинга штрафов: PoliceGeSession/Provider →
    FineCheckService → FineJob → Scheduler, плюс TelegramNotificationService
    и CommandDispatcher с зарегистрированным FineCommand — на том же
    Telegram-клиенте, что и основной Reader."""
    notification_chat_ids = resolve_notification_chat_ids(settings)
    validate_fine_monitor_config(settings, notification_chat_ids)

    await source.wait_until_ready()

    allowed_user_ids = resolve_allowed_user_ids(settings)

    http_client = httpx.AsyncClient(
        base_url="https://police.ge/protocol/",
        headers={"User-Agent": _POLICE_GE_USER_AGENT},
    )
    # "Georgia fines incremental public-feed monitoring" — ВСЕ ТРИ
    # репозитория открываются ТОЛЬКО когда архитектура явно включена (см.
    # докстрок build_fine_monitor_components) — та же БД
    # (settings.app.users_db_file), что и у остальных репозиториев этого
    # процесса, отдельные соединения, закрываются вместе с процессом (как
    # и все остальные репозитории здесь).
    plate_bootstrap_repository = (
        GeorgiaPlateBootstrapRepository(settings.app.users_db_file)
        if settings.fine_monitor.public_feed_enabled
        else None
    )
    feed_state_repository = (
        GeorgiaPublicFeedStateRepository(settings.app.users_db_file)
        if settings.fine_monitor.public_feed_enabled
        else None
    )
    feed_seen_repository = (
        GeorgiaPublicFeedSeenRepository(settings.app.users_db_file)
        if settings.fine_monitor.public_feed_enabled
        else None
    )
    # Уведомления оператору об увеличении суммы к оплате — та же БД, что у
    # бота; граница ставится при первом запуске и дальше не сдвигается.
    payable_amount_repository = None
    fine_status_tracker = None
    if settings.fine_monitor.payable_amount_enabled:
        payable_amount_repository = PayableAmountRepository(settings.app.users_db_file)
        fine_status_tracker = FineStatusTracker(
            FineStatusRepository(settings.app.users_db_file),
            disappearance_min_gap=timedelta(hours=settings.fine_monitor.fine_disappearance_min_gap_hours),
        )
        operator_since = payable_amount_repository.start_operator_increase_notifications(at=datetime.now(timezone.utc))
        logger.info("Georgia amount increase operator notifications: events after %s UTC", operator_since)
    try:
        _fine_job, scheduler, notification_service, command_dispatcher, fine_command = (
            build_fine_monitor_components(
                settings, source, task_repository, detected_fine_repository,
                http_client, notification_chat_ids, allowed_user_ids,
                user_repository=user_repository,
                client_subscription_repository=client_subscription_repository,
                plate_bootstrap_repository=plate_bootstrap_repository,
                feed_state_repository=feed_state_repository,
                feed_seen_repository=feed_seen_repository,
                notification_control=GeorgiaNotificationControl(settings.app.users_db_file),
                payable_amount_repository=payable_amount_repository,
                fine_status_tracker=fine_status_tracker,
            )
        )

        command_dispatcher.register(fine_command)

        await notification_service.start()
        await command_dispatcher.start()

        fine_monitor = settings.fine_monitor
        logger.info("Fine monitor enabled")
        logger.info("Scheduler started")
        logger.info(
            "Configured run times (operator scope): %s",
            ", ".join(t.strftime("%H:%M") for t in fine_monitor.check_times),
        )
        logger.info(
            "Configured run times (client_bot scope, @GEShtrafbot): %s",
            ", ".join(t.strftime("%H:%M") for t in fine_monitor.client_check_times),
        )
        logger.info("Timezone: %s", fine_monitor.timezone)
        logger.info(
            "Notification chats: %s",
            ", ".join(str(chat_id) for chat_id in notification_chat_ids),
        )
        logger.info(
            "Archive check: %s (hour=%02d:00, interval=%d days, daily_limit=%d)",
            "enabled" if fine_monitor.archive_check_enabled else "disabled",
            fine_monitor.archive_check_hour,
            fine_monitor.archive_interval_days,
            fine_monitor.archive_daily_limit,
        )

        await scheduler.run_forever()
    finally:
        await http_client.aclose()


def build_insurance_ocr_components(
    settings: Settings, source: TelegramSource,
) -> tuple[CommandDispatcher, InsuranceOcrCommand, AlbumCollector]:
    """Чистая сборка зависимостей "insurance ocr" — без единого await, без
    обращения к сети/Telegram (см. build_fine_monitor_components — тот же
    приём, ради тестируемости без реального Telegram/OpenAI, см.
    test_main_wiring.py). Полностью независима от fine_monitor: свой
    CommandDispatcher (свой chat_id), свой OcrService.

    Допуск к самому OCR не ограничен конкретным отправителем (см. задачу:
    "любой участник настроенного OCR-чата") — restrict_to_allowed_users=False
    только для ЭТОГО инстанса CommandDispatcher, поэтому проверка для
    fine-команды (отдельный инстанс, см. build_fine_monitor_components)
    не затрагивается. Допуск к checkout reply/pay/OTP (см.
    build_checkout_components) тоже больше НЕ проверяет ocr.allowed_user_ids
    (production показал, что sender_id вне этого списка молча игнорировался
    даже в правильном чате) — единственное оставшееся применение
    ocr.allowed_user_ids во всём OCR/checkout flow это стартовый sanity-гейт
    ниже (is_checkout_configured/"ocr.allowed_user_ids пуст — команда не
    поднята") и передача в конструктор CommandDispatcher (где она ни на что
    не влияет при restrict_to_allowed_users=False) — оставлены, чтобы
    случайно пустой список не включал сервис молча, а не как авторизация."""
    ocr = settings.ocr
    ocr_service = OcrService(api_key=ocr.openai_api_key, model=ocr.vision_model)
    insurance_command = InsuranceOcrCommand(
        ocr_service,
        default_email=settings.checkout.email,
        default_phone=settings.checkout.phone,
    )
    command_dispatcher = CommandDispatcher(
        source.client, ocr.service_chat_id, ocr.allowed_user_ids, restrict_to_allowed_users=False,
    )
    album_collector = AlbumCollector(
        on_group_ready=insurance_command.handle_album,
        debounce_seconds=ocr.album_debounce_seconds,
    )
    return command_dispatcher, insurance_command, album_collector


def build_lead_ai_sink(settings: Settings, source: TelegramSource) -> LeadAiSink | None:
    """Чистая сборка LeadAiSink — без единого await, без обращения к
    сети/Telegram (тот же приём, что и build_insurance_ocr_components, ради
    тестируемости, см. test_main_wiring.py). None, если lead_ai.enabled=false
    ЛИБО recipient/OPENAI_API_KEY не заданы — тогда run() просто не
    добавляет этот sink в список, и pipeline/остальные sinks (в т.ч.
    TelegramSink для @ali_na_l_i/@alenaogir) ведут себя ровно так же, как
    до этой задачи (см. reader/settings.py::LeadAiSettings).

    openai_api_key берётся из settings.ocr (см. LeadAiSettings docstring) —
    второй OPENAI_API_KEY не заводится."""
    lead_ai = settings.lead_ai
    if not lead_ai.enabled:
        return None
    if not lead_ai.recipient or not settings.ocr.openai_api_key:
        logger.warning(
            "lead_ai.enabled=true, но lead_ai.recipient/OPENAI_API_KEY не заданы — "
            "AI-анализ лидов не поднят."
        )
        return None

    service = LeadAiService(api_key=settings.ocr.openai_api_key, model=lead_ai.model)
    return LeadAiSink(source.client, lead_ai.recipient, service)


def build_dm_outreach_components(
    settings: Settings, scenarios: list[Scenario], groups: list[Group],
) -> tuple[DmOutreachObserver, DmDraftProcessor, list] | None:
    """ЛС-кампании, Phase 2 — только ЧЕРНОВИКИ (см. reader/dm_campaigns/):
    наблюдатель для Pipeline + фоновый обработчик черновиков, в том же
    процессе и на той же users.db, без Telegram-отправки. Чистая сборка без
    await (тот же приём, что и build_lead_ai_sink). None — нет
    OPENAI_API_KEY: функциональность не поднимается вовсе (кандидаты без
    генерации копились бы бесполезно). Третий элемент — репозитории для
    закрытия в run().

    Само наличие компонентов ничего не запускает: пока ни одна кампания не
    включена в admin-боте (dm_campaigns.enabled), наблюдатель не пишет ни
    буфер, ни кандидатов, а обработчику нечего обрабатывать."""
    if not settings.ocr.openai_api_key:
        logger.info("dm_outreach disabled (OPENAI_API_KEY не задан)")
        return None
    dm = settings.dm_outreach
    db_path = settings.app.users_db_file
    campaign_repository = DmCampaignRepository(db_path)
    outreach_repository = DmOutreachRepository(db_path)
    recent_repository = RecentMessageRepository(db_path)
    observer = DmOutreachObserver(
        campaign_repository, outreach_repository, recent_repository,
        context_wait_seconds=dm.context_wait_seconds,
    )
    context_builder = DmContextBuilder(
        recent_repository, scenarios,
        group_titles={str(g.identifier): g.title for g in groups if g.title},
        max_context_messages=dm.max_context_messages,
        fresh_context_hours=dm.fresh_context_hours,
        max_evidence_messages=dm.max_evidence_messages,
    )
    # Ожидаемый отправитель (тот же порядок выбора, что и preview; только БД,
    # без сети) — для формы речи от первого лица в черновике.
    account_repository = TelegramAccountRepository(db_path)
    sender_states = DmSenderStateRepository(db_path)
    source_access = DmSourceAccessRepository(db_path)
    sender_selection = SenderSelector(
        outreach_repository, campaign_repository, account_repository, sender_states,
        session_exists=build_session_exists(PROJECT_ROOT), source_access=source_access,
    )

    def sender_persona(item) -> SenderPersona | None:
        account = sender_selection.expected_sender(item, datetime.now(timezone.utc), cap=dm.sender_daily_cap,
                                                   cap_overrides=dm.sender_daily_cap_overrides)
        if account is None:
            return None
        persona = dm.sender_personas.get(account.id)
        return SenderPersona(username=account.name, gender=persona.gender if persona else None)

    draft_service = DmDraftService(api_key=settings.ocr.openai_api_key, model=dm.model)
    closables = [campaign_repository, outreach_repository, recent_repository, account_repository, sender_states,
                 source_access]
    feedback_retriever = None
    if dm.feedback_learning_enabled:
        feedback_repository = DmFeedbackRepository(db_path)
        closables.append(feedback_repository)
        feedback_retriever = FeedbackRetriever(
            feedback_repository, draft_service.embed, max_examples=dm.feedback_learning_max_examples,
            candidate_limit=dm.feedback_learning_candidate_limit, model=dm.feedback_learning_embedding_model,
        )
    logger.info("dm_outreach feedback learning: %s", "enabled" if feedback_retriever else "disabled")
    processor = DmDraftProcessor(
        outreach_repository, campaign_repository, recent_repository, context_builder, draft_service,
        interval_seconds=dm.draft_processor_interval_seconds,
        drafting_recovery_seconds=dm.drafting_recovery_seconds,
        retention_hours=dm.recent_message_retention_hours,
        group_resource_regions={str(g.identifier): g.resource_region for g in groups},
        tplgee_purchase_date=dm.tplgee_purchase_date,
        sender_persona=sender_persona,
        feedback_retriever=feedback_retriever,
    )
    return observer, processor, closables


THREADS_CONFIG_PATH = PROJECT_ROOT / "config" / "threads_directions.yaml"


def build_threads_feed(settings: Settings, source: TelegramSource, *, config_path: Path | None = None):
    """(корутина, closable) или (None, None) — единая лента уведомлений
    Threads (reader/threads_monitor/lead_feed.py).

    Только при operator_queue.enabled и operator_queue.delivery: user_account
    в config/threads_directions.yaml: обсуждения Threads приходят от этого же
    пользовательского аккаунта в те же личные диалоги, что и Telegram-лиды
    (app.lead_forward_to / LEAD_FORWARD_TO), со ссылкой на карточку в
    админ-боте. Поиск и пересылку Telegram-лидов не затрагивает: отдельная
    фоновая задача, любая ошибка сборки — ленты просто нет, reader работает."""
    path = config_path or THREADS_CONFIG_PATH
    if not settings.app.lead_forward_to or not path.exists():
        return None, None
    repository = None
    try:
        from reader.threads_monitor.config import DELIVERY_USER_ACCOUNT, load_threads_config
        from reader.threads_monitor.lead_feed import ThreadsLeadFeed, run_user_account_feed, user_account_sender
        from reader.threads_monitor.operator_queue import OperatorQueueStore
        from reader.threads_monitor.storage import ThreadsRepository

        cfg = load_threads_config(path, root=PROJECT_ROOT)
        queue = cfg.operator_queue
        if not queue.enabled or queue.delivery != DELIVERY_USER_ACCOUNT:
            return None, None
        repository = ThreadsRepository(cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
        store = OperatorQueueStore(repository.conn)
        feed = ThreadsLeadFeed(store, queue, user_account_sender(source.client))
    except Exception as exc:  # noqa: BLE001 — лента Threads не должна мешать запуску reader
        logger.warning("Лента уведомлений Threads не подключена: %s", type(exc).__name__)
        if repository is not None:
            repository.close()
        return None, None
    logger.info("Лента уведомлений Threads включена: те же получатели, что у Telegram-лидов")
    coroutine = run_user_account_feed(
        source.client, source.wait_until_ready, feed, settings.app.lead_forward_to,
        poll_seconds=queue.poll_seconds,
    )
    return coroutine, repository


def resolve_telegram_sink_recipients(
    forward_to: list[int | str], lead_ai_recipient: int | str | None,
) -> list[int | str]:
    """app.lead_forward_to (LEAD_FORWARD_TO) БЕЗ lead_ai_recipient, если он
    задан — доставка этому получателю теперь целиком управляется
    LeadAiSink (сначала AI-классификация, оригинал отправляется только при
    relevant=True, см. reader/sinks/lead_ai_sink.py) — обычный TelegramSink
    не должен доставлять ему оригинал сразу, до AI-решения (см. задачу).

    lead_ai_recipient должен передаваться вызывающим кодом (см. run()) РОВНО
    когда build_lead_ai_sink() реально вернул sink (а не просто когда
    lead_ai.enabled=true) — иначе при отсутствии recipient/OPENAI_API_KEY
    получатель не получил бы лид вообще ниоткуда. Если lead_ai_recipient
    is None — список возвращается как есть, TelegramSink получает всех
    сконфигурированных получателей, как и до появления lead_ai."""
    if lead_ai_recipient is None:
        return forward_to
    return [target for target in forward_to if not _same_recipient(target, lead_ai_recipient)]


def _same_recipient(a: int | str, b: int | str) -> bool:
    """Username'ы в Telegram регистронезависимы (см. TelegramSink.start() —
    та же дедупликация по факту "один и тот же аккаунт" применяется и там,
    хоть и после резолва в entity.id, а не по сырой строке, как здесь)."""
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def is_checkout_configured(settings: Settings) -> bool:
    """checkout.phone и checkout.email оба обязательны (см.
    reader/settings.py::CheckoutSettings) — как и с "insurance ocr", их
    отсутствие означает "функциональность не поднята", а не ошибку запуска.
    payment_bank/policy_period больше НЕ участвуют в этом решении — это
    поля конкретной Telegram-заявки (см. reader/ocr/models.py::OcrResult),
    а не runtime-конфигурация."""
    return bool(settings.checkout.phone and settings.checkout.email)


def build_checkout_components(
    settings: Settings,
    source: TelegramSource,
    http_client: httpx.AsyncClient,
    *,
    card_secrets: CardSecrets | None = None,
) -> CheckoutReplyHandler:
    """Чистая сборка зависимостей checkout tpl.ge (см. reader/checkout/) —
    без единого await, тот же приём, что и build_insurance_ocr_components.
    Работает в ТОМ ЖЕ служебном чате, что и "insurance ocr" (см.
    reader/settings.py::CheckoutSettings) — отдельного chat_id для checkout
    нет. Допуск к reply/pay/OTP — любой участник этого чата (см.
    reader/checkout/telegram_integration.py::CheckoutReplyHandler,
    ocr.allowed_user_ids здесь больше НЕ используется как authorization) —
    ownership конкретного checkout при этом определяется фактическим
    sender_id "pay", см. CheckoutState.operator_user_id.

    card_secrets — если не передан явно, читается из окружения
    (CardSecrets.load(), см. reader/checkout/payment_gateway.py) — параметр
    существует ради тестируемости (см. test_main_wiring.py), в реальном
    запуске (_run_insurance_ocr) не передаётся."""
    checkout = settings.checkout
    tpl_client = TplGeClient(http_client)
    reference_data = TplReferenceDataClient(http_client)
    # phone/email гарантированно заданы здесь (см. reader/settings.py::
    # load_settings — fail-fast, если одно из них задано без другого).
    personal_info_provider = OcrPersonalInfoProvider(
        reference_data=reference_data, phone=checkout.phone, email=checkout.email,
    )
    card_secrets = card_secrets if card_secrets is not None else CardSecrets.load()
    bank_gateway = PlaywrightBankGatewayClient(
        launcher=PlaywrightBrowserLauncher(), card_secrets=card_secrets,
    )
    lock_repository = CheckoutLockRepository(settings.app.users_db_file)
    checkout_service = CheckoutService(
        tpl_client=tpl_client,
        reference_data=reference_data,
        lock_repository=lock_repository,
        personal_info_provider=personal_info_provider,
        bank_gateway=bank_gateway,
    )
    return CheckoutReplyHandler(checkout_service=checkout_service)


async def _run_insurance_ocr(settings: Settings, source: TelegramSource) -> None:
    """"insurance ocr" — свой CommandDispatcher (свой служебный чат, не
    Fine Monitor, см. задачу) плюс AlbumCollector, зарегистрированный ещё
    одним независимым NewMessage-handler'ом на том же чате (см.
    reader/commands/album_collector.py), плюс (если настроен, см.
    is_checkout_configured) CheckoutReplyHandler (см. reader/checkout/) —
    ещё один независимый NewMessage-handler на том же чате, реагирующий на
    reply "pay"/исправленными полями на "Распознано: ..." (см. задачу про
    checkout tpl.ge). На том же Telegram-клиенте, что и основной Reader,
    второе подключение не создаётся.

    Никогда не завершается сама по себе (await asyncio.Event().wait() —
    вся работа происходит в зарегистрированных event handler'ах), как и
    _run_fine_monitor()'s scheduler.run_forever()."""
    await source.wait_until_ready()

    command_dispatcher, insurance_command, album_collector = build_insurance_ocr_components(
        settings, source,
    )
    command_dispatcher.register(insurance_command)

    await command_dispatcher.start()
    await album_collector.start(source.client, settings.ocr.service_chat_id)

    logger.info("Insurance OCR command enabled (chat=%s)", settings.ocr.service_chat_id)

    checkout_http_client: httpx.AsyncClient | None = None
    try:
        if is_checkout_configured(settings):
            try:
                card_secrets = CardSecrets.load()
            except CardSecretsError as exc:
                # Fail-fast, но только для checkout — не роняем весь Reader
                # (тот же приём, что и с пустым ocr.allowed_user_ids). str(exc)
                # безопасен для лога — перечисляет только ИМЕНА переменных
                # окружения, никогда их значения (см.
                # reader/checkout/payment_gateway.py::CardSecrets).
                logger.warning("Checkout tpl.ge disabled: %s", exc)
                card_secrets = None

            if card_secrets is not None:
                checkout_http_client = httpx.AsyncClient()
                checkout_handler = build_checkout_components(
                    settings, source, checkout_http_client, card_secrets=card_secrets,
                )
                await checkout_handler.start(source.client, settings.ocr.service_chat_id)
                # Банк/период — теперь поля конкретной Telegram-заявки (см.
                # reader/ocr/models.py::OcrResult), не runtime-настройки —
                # в этом логе больше нечего показывать про них.
                logger.info("Checkout tpl.ge enabled")
        else:
            logger.info(
                "Checkout tpl.ge disabled (checkout.phone/email не заданы)"
            )

        await asyncio.Event().wait()
    finally:
        if checkout_http_client is not None:
            await checkout_http_client.aclose()


async def _run_concurrently(coroutines: list) -> None:
    """Как asyncio.gather, но при ошибке в одной корутине отменяет
    остальные, а не оставляет их работать дальше (или висеть навсегда:
    например, если Pipeline.run() падает до TelegramSource.start() успевает
    выставить готовность, _run_fine_monitor() иначе завис бы на
    source.wait_until_ready() бесконечно)."""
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
    logger.info("Конфигурация загружена из %s", CONFIG_PATH)
    logger.info(
        "Using Telegram session: %s (%s)",
        settings.telegram.session_path_live.name,
        settings.telegram.session_path_live,
    )

    groups = load_groups(settings.app.groups_file)
    scenarios = load_scenarios(settings.app.scenarios_file)
    logger.info("Загружено групп: %d, сценариев: %d", len(groups), len(scenarios))

    matcher = KeywordMatcher(scenarios)
    engine = MatchEngine(matcher)

    user_repository = UserRepository(settings.app.users_db_file)
    source = TelegramSource(
        settings.telegram,
        groups,
        user_repository,
        debug_events=settings.app.debug_telegram_events,
    )
    sinks = [
        ConsoleSink(),
        FileSink(settings.app.leads_output_file),
    ]
    # build_lead_ai_sink() — ДО построения TelegramSink: если он поднят,
    # его recipient должен быть исключён из обычной пересылки (см.
    # resolve_telegram_sink_recipients — AI должен решить ДО первой
    # отправки этому получателю, TelegramSink его больше не касается).
    lead_ai_sink = build_lead_ai_sink(settings, source)

    telegram_forward_to = resolve_telegram_sink_recipients(
        settings.app.lead_forward_to,
        settings.lead_ai.recipient if lead_ai_sink is not None else None,
    )
    if telegram_forward_to:
        sinks.append(TelegramSink(source.client, telegram_forward_to))
        logger.info("Пересылка лидов включена, чатов: %d", len(telegram_forward_to))

    if lead_ai_sink is not None:
        sinks.append(lead_ai_sink)
        logger.info("Lead AI анализ включён (получатель=%s)", settings.lead_ai.recipient)
    else:
        logger.info("Lead AI анализ отключён (lead_ai.enabled=false либо не настроен)")

    dm_components = build_dm_outreach_components(settings, scenarios, groups)
    dm_observer = dm_components[0] if dm_components else None
    pipeline = Pipeline(source, engine, sinks, user_repository, dm_observer=dm_observer)

    # Reader (Pipeline.run() — авторизует и подключает единственный
    # TelegramClient) и мониторинг штрафов работают в одном event loop'е,
    # параллельно, без второго подключения к Telegram.
    background: list = [pipeline.run()]
    if dm_components is not None:
        # Обработчик черновиков ЛС-кампаний — тот же процесс, без Telegram.
        background.append(dm_components[1].run_forever())
    # Обсуждения Threads — в ту же ленту, что и Telegram-лиды (выключено,
    # пока operator_queue не включена с delivery: user_account).
    threads_feed, threads_feed_repository = build_threads_feed(settings, source)
    if threads_feed is not None:
        background.append(threads_feed)

    fine_task_repository = None
    detected_fine_repository = None
    fine_subscription_repository = None
    if settings.fine_monitor.enabled:
        fine_task_repository = FineMonitoringTaskRepository(settings.app.users_db_file)
        detected_fine_repository = DetectedFineRepository(settings.app.users_db_file)
        # Та же БД, что и у остальных репозиториев (settings.app.users_db_file) —
        # третий писатель в fine_monitoring_subscriptions наряду с
        # ai-lead-radar-geshtrafbot.service (см. design report Stage 4:
        # SQLite WAL уже безопасно обслуживает несколько процессов, тот же
        # принцип, что и main.py/sync_users.py/inviter worker). Нужен
        # ТОЛЬКО для pre_complete_hook client_bot-scope FineJob (см.
        # build_fine_monitor_components) — сам main-процесс ничего в эту
        # таблицу не пишет, только читает.
        fine_subscription_repository = FineSubscriptionRepository(settings.app.users_db_file)
        background.append(
            _run_fine_monitor(
                settings, source, fine_task_repository, detected_fine_repository,
                user_repository,
                client_subscription_repository=fine_subscription_repository,
            )
        )
    else:
        logger.info("Fine monitor disabled (fine_monitor.enabled=false)")

    if settings.ocr.service_chat_id and settings.ocr.openai_api_key:
        if settings.ocr.allowed_user_ids:
            background.append(_run_insurance_ocr(settings, source))
        else:
            logger.warning(
                "Insurance OCR: ocr.service_chat_id/OPENAI_API_KEY заданы, но "
                "ocr.allowed_user_ids пуст — команда не поднята (иначе ей не "
                "смог бы воспользоваться ни один оператор)."
            )
    else:
        logger.info(
            "Insurance OCR disabled (ocr.service_chat_id/OPENAI_API_KEY не заданы)"
        )

    try:
        await _run_concurrently(background)
    finally:
        user_repository.close()
        if threads_feed_repository is not None:
            threads_feed_repository.close()
        for repository in (dm_components[2] if dm_components else []):
            repository.close()
        if fine_task_repository is not None:
            fine_task_repository.close()
        if detected_fine_repository is not None:
            detected_fine_repository.close()
        if fine_subscription_repository is not None:
            fine_subscription_repository.close()


def main() -> None:
    try:
        asyncio.run(run())
    except (ConfigError, GroupLoadError, ScenarioLoadError, RuntimeError) as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        sys.exit(0)


if __name__ == "__main__":
    main()
