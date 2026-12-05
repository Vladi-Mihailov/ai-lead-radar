import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from telethon import TelegramClient  # noqa: E402

from reader.inviter.models import TelegramAccount  # noqa: E402
from reader.inviter.pool_refresher import LeadPoolAutoRefresher  # noqa: E402
from reader.inviter.repository import (  # noqa: E402
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import InviterRuntimeStateRepository  # noqa: E402
from reader.inviter.service import InviterService, TEST_MODE_MAX_SUCCESSFUL_INVITES  # noqa: E402
from reader.inviter.worker import InviterWorker  # noqa: E402
from reader.logging_setup import setup_logging  # noqa: E402
from reader.notifications.operator_notifier import OperatorNotifier  # noqa: E402
from reader.settings import ConfigError, Settings, load_settings  # noqa: E402
from reader.users.repository import UserRepository  # noqa: E402

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger(__name__)


def _build_client_factory(settings: Settings):
    """Каждый TelegramAccount — отдельная Telegram-сессия (session_path),
    но одно и то же приложение (api_id/api_hash из settings.telegram) — тот
    же принцип, что и у reader/sync_users.py. Клиент возвращается
    неподключённым — connect()/disconnect() делает вызывающий (см.
    InviterService._dry_run_account/_execute_account)."""

    def factory(account: TelegramAccount) -> TelegramClient:
        return TelegramClient(
            account.session_path,
            settings.telegram.api_id,
            settings.telegram.api_hash,
            receive_updates=False,
        )

    return factory


def _build_operator_notifier(settings: Settings) -> OperatorNotifier:
    """Отдельная сессия (session_path_notifier) — не делит .session-файл ни
    с main.py (session_path_live), ни с sync_users.py (session_path_sync),
    см. reader/settings.py. Получатели — ИМЕННО app.lead_forward_to, тот
    же рабочий чат проекта, куда Reader уже пересылает найденные лиды (см.
    reader/main.py, TelegramSink) — а не fine_monitor.notification_chat_ids
    (отдельный, потенциально другой, чат для алертов об оштрафованных
    авто): отчёты инвайтера — это статистика по проекту, а не персональное
    уведомление оператору, поэтому им место там же, где лиды, независимо
    от того, настроен ли отдельный чат для fine_monitor (см. задачу)."""
    client = TelegramClient(
        settings.telegram.session_path_notifier,
        settings.telegram.api_id,
        settings.telegram.api_hash,
        receive_updates=False,
    )
    return OperatorNotifier(
        client, settings.app.lead_forward_to,
        session_path=settings.telegram.session_path_notifier,
    )


def _build_pool_refresher(settings: Settings, campaign_repository) -> LeadPoolAutoRefresher | None:
    """Автосбор пула лидов (см. reader/inviter/pool_refresher.py) — та же
    сессия чтения истории (session_path_sync), что и у
    manage.py build-lead-pool / "🔄 Обновить лиды"; подключается только на
    время прохода. 0 в lead_pool_refresh_interval_seconds — выключен."""
    interval = settings.inviter.worker.lead_pool_refresh_interval_seconds
    if interval <= 0:
        return None
    return LeadPoolAutoRefresher(
        campaign_repository,
        db_path=settings.app.users_db_file,
        client_factory=lambda: TelegramClient(
            str(settings.telegram.session_path_sync),
            settings.telegram.api_id,
            settings.telegram.api_hash,
            receive_updates=False,
        ),
        interval_seconds=interval,
        # Та же блокировка, что у админ-бота и manage.py build-lead-pool.
        session_lock_path=settings.telegram.session_path_sync,
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Инвайтер — отбор кандидатов и приглашение их в target_chat кампаний."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Только подготовка и лог READY/FAILED, без единого изменения в "
            "Telegram (по умолчанию, можно указать явно)."
        ),
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Выполнить реальные приглашения в Telegram (InviteToChannelRequest/AddChatUserRequest).",
    )
    mode.add_argument(
        "--worker",
        action="store_true",
        help=(
            "Постоянный фоновый режим: вместо разовой дневной пачки равномерно "
            "распределяет приглашения во времени (см. inviter.worker в "
            "config.yaml) и работает до SIGTERM/Ctrl+C. Всегда выполняет "
            "реальные приглашения, как --execute — несовместим с --dry-run/--execute."
        ),
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help=(
            "Тестовый прогон: остановить весь запуск, как только он выполнит "
            "30 успешных приглашений (status='invited'). Имеет смысл только "
            "вместе с --execute."
        ),
    )
    parser.add_argument(
        "--campaign",
        default=None,
        metavar="SLUG_OR_ID",
        help=(
            "Только для dry-run: обработать ОДНУ кампанию (slug или id), в т.ч. "
            "выключенную — без единого изменения в Telegram."
        ),
    )
    args = parser.parse_args(argv)
    if args.worker and args.test:
        parser.error("--worker и --test нельзя использовать одновременно.")
    if args.campaign and (args.execute or args.worker):
        parser.error("--campaign допустим только в режиме dry-run.")
    return args


async def run(*, execute: bool = False, test: bool = False, campaign_ref: str | None = None) -> None:
    """Поднимает инфраструктуру инвайтера (репозитории + миграции БД) и
    делегирует запуск InviterService — отбор кандидатов и, при execute=True,
    реальные приглашения (см. service.py). execute=False (по умолчанию) —
    только dry-run, без единого изменения в Telegram. test=True (--test) —
    имеет смысл только вместе с execute=True: останавливает весь запуск
    после TEST_MODE_MAX_SUCCESSFUL_INVITES успешных приглашений (см.
    InviterService(max_successful_invites=...))."""
    settings = load_settings(CONFIG_PATH)
    setup_logging(settings.app.log_level)
    logger.info(
        "Инвайтер запущен в режиме: %s%s",
        "EXECUTE" if execute else "DRY RUN",
        " (TEST)" if test else "",
    )

    account_repository = TelegramAccountRepository(settings.app.users_db_file)
    campaign_repository = InviteCampaignRepository(settings.app.users_db_file)
    invite_repository = UserCampaignInviteRepository(settings.app.users_db_file)
    # Инвайтер резолвит некоторых кандидатов лично своим же аккаунтом (см.
    # InviterService._resolve_input_peer) — свежий access_hash из этого
    # резолва сохраняется через UserRepository, ту же таблицу users, что
    # ведут sync_users.py/main.py.
    user_repository = UserRepository(settings.app.users_db_file)
    logger.info(
        "Инфраструктура инвайтера готова: аккаунтов=%d, кампаний=%d, приглашений=%d",
        len(account_repository.list()),
        len(campaign_repository.list()),
        len(invite_repository.list()),
    )

    only_campaign_id = None
    if campaign_ref is not None:
        campaign = campaign_repository.get_by_slug(campaign_ref)
        if campaign is None and campaign_ref.isdigit():
            campaign = campaign_repository.get(int(campaign_ref))
        if campaign is None:
            raise ConfigError(f"Кампания '{campaign_ref}' не найдена.")
        only_campaign_id = campaign.id
        logger.info("Только кампания: %s (id=%d, enabled=%s)", campaign.label, campaign.id, campaign.enabled)

    notifier = _build_operator_notifier(settings)
    await notifier.start()

    try:
        service = InviterService(
            account_repository, campaign_repository, invite_repository,
            client_factory=_build_client_factory(settings),
            notifier=notifier,
            user_repository=user_repository,
            max_successful_invites=TEST_MODE_MAX_SUCCESSFUL_INVITES if test else None,
        )
        await service.run(execute=execute, only_campaign_id=only_campaign_id)
    finally:
        await notifier.close()
        account_repository.close()
        campaign_repository.close()
        invite_repository.close()
        user_repository.close()


def _install_shutdown_handlers(shutdown_event: asyncio.Event) -> None:
    """SIGTERM (systemd stop/restart) и SIGINT (Ctrl+C) ставят
    shutdown_event, а не поднимают исключение — InviterWorker.run_forever()
    проверяет его МЕЖДУ тиками (см. reader/inviter/worker.py), поэтому уже
    начатая попытка приглашения всегда успевает завершиться штатно,
    включая disconnect() клиента, прежде чем процесс остановится (graceful
    shutdown для systemd, см. задачу).

    loop.add_signal_handler недоступен на Windows (NotImplementedError) —
    тогда используется обычный signal.signal(); в проде (Linux/systemd)
    всегда берётся asyncio-вариант."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown_event.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_args: shutdown_event.set())


async def run_worker() -> None:
    """Постоянный фоновый режим (см. reader/inviter/worker.py) — та же
    инфраструктура (репозитории/notifier/client_factory), что и run(), но
    вместо одного прохода поднимает InviterWorker.run_forever() и работает
    до SIGTERM/Ctrl+C (см. _install_shutdown_handlers). Lifecycle
    TelegramClient остаётся ровно тем же, что и у run(execute=True): клиент
    создаётся заново на каждую попытку приглашения внутри
    InviterService._execute_account и закрывается сразу после (см. её
    докстрок) — worker не держит ни одного клиента открытым между тиками."""
    settings = load_settings(CONFIG_PATH)
    setup_logging(settings.app.log_level)
    logger.info(
        "Инвайтер запущен в постоянном фоновом режиме (worker): "
        "%d/час на аккаунт, тик каждые %d сек.",
        settings.inviter.worker.invitations_per_account_per_hour,
        settings.inviter.worker.poll_interval_seconds,
    )

    account_repository = TelegramAccountRepository(settings.app.users_db_file)
    campaign_repository = InviteCampaignRepository(settings.app.users_db_file)
    invite_repository = UserCampaignInviteRepository(settings.app.users_db_file)
    user_repository = UserRepository(settings.app.users_db_file)
    # Глобальная пауза/heartbeat (см. reader/inviter/runtime_state_repository.py
    # и reader/inviter_admin_bot/) — единственный способ приостановить
    # автоприглашения из Telegram-бота без systemctl. Тот же users_db_file,
    # что и у остальных репозиториев инвайтера.
    runtime_state_repository = InviterRuntimeStateRepository(settings.app.users_db_file)
    pool_refresher = _build_pool_refresher(settings, campaign_repository)
    logger.info(
        "Автосбор пула лидов: %s",
        f"каждые {settings.inviter.worker.lead_pool_refresh_interval_seconds} сек."
        if pool_refresher else "выключен",
    )

    notifier = _build_operator_notifier(settings)
    await notifier.start()

    try:
        service = InviterService(
            account_repository, campaign_repository, invite_repository,
            client_factory=_build_client_factory(settings),
            notifier=notifier,
            user_repository=user_repository,
        )
        shutdown_event = asyncio.Event()
        _install_shutdown_handlers(shutdown_event)
        worker = InviterWorker(
            service, campaign_repository, account_repository,
            invitations_per_account_per_hour=settings.inviter.worker.invitations_per_account_per_hour,
            poll_interval_seconds=settings.inviter.worker.poll_interval_seconds,
            shutdown_event=shutdown_event,
            runtime_state_repository=runtime_state_repository,
            pool_refresher=pool_refresher,
        )
        await worker.run_forever()
        logger.info("Инвайтер (worker): получен сигнал остановки — завершение работы.")
    finally:
        if pool_refresher is not None:
            pool_refresher.close()
        await notifier.close()
        account_repository.close()
        campaign_repository.close()
        invite_repository.close()
        user_repository.close()
        runtime_state_repository.close()


def main() -> None:
    args = _parse_args(sys.argv[1:])
    try:
        if args.worker:
            asyncio.run(run_worker())
        else:
            asyncio.run(run(execute=args.execute, test=args.test, campaign_ref=args.campaign))
    except ConfigError as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        sys.exit(0)


if __name__ == "__main__":
    main()
