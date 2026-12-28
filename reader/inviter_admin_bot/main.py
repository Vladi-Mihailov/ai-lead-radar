"""Точка входа reader/inviter_admin_bot/ — закрытый control-plane бот над
УЖЕ существующим reader/inviter/ (НЕ второй инвайтер, см. design report).
Структура — тот же шаблон, что и у reader/public_bot/main.py: Settings ->
репозитории -> сервис/контроллер -> register(handlers) -> client.start(
bot_token=...) -> run_until_disconnected()."""

import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
from telethon import Button, TelegramClient

from reader.dm_campaigns.feedback import DmFeedbackRepository
from reader.dm_campaigns.outreach_repository import DmOutreachRepository
from reader.dm_campaigns.repository import DmCampaignRepository
from reader.dm_campaigns.send_service import DmSendService
from reader.dm_campaigns.sender_client import build_sender_client_factory, build_session_exists
from reader.dm_campaigns.sender_state import DmSenderStateRepository
from reader.dm_campaigns.source_access import DmSourceAccessRepository
from datetime import timedelta

from reader.groups import load_groups
from reader.inviter.repository import (
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import (
    InviterRuntimeStateRepository,
)
from reader.inviter_admin_bot.auth import AccountAuthCoordinator
from reader.inviter_admin_bot.conversation import AdminBotController
from reader.inviter_admin_bot.conversation_state_repository import (
    AdminBotConversationStateRepository,
)
from reader.inviter_admin_bot import dm_campaign_callbacks
from reader.inviter_admin_bot.dm_campaign_controller import DmCampaignController
from reader.inviter_admin_bot.dm_draft_controller import DmDraftController
from reader.inviter_admin_bot.dm_draft_notifier import DmDraftNotifier
from reader.inviter_admin_bot.handlers import register
from reader.inviter.lead_pool import CampaignLeadRepository
from reader.inviter_admin_bot.service import InviterAdminService
from reader.logging_setup import setup_logging
from reader.settings import ConfigError, Settings, load_settings

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"
# Раздел Threads-аналитики (reader/threads_monitor/) — необязательный.
THREADS_CONFIG_PATH = PROJECT_ROOT / "config" / "threads_directions.yaml"
# Раздел «ФармМост | Тбилиси» (reader/pharmbridge/) — необязательный.
PHARMBRIDGE_CONFIG_PATH = PROJECT_ROOT / "config" / "pharmbridge.yaml"
# Своя, отдельная сессия — не .session ни одного из аккаунтов инвайтера
# (те лежат в data/sessions/<slug>, см. reader/inviter/) и не сессия
# другого bot-процесса (тот же принцип, что и у protocolgebot/turkeybot).
_SESSION_PATH = PROJECT_ROOT / "data" / "sessions" / "inviter_admin_bot"
_ACCOUNT_SESSIONS_DIR = PROJECT_ROOT / "data" / "sessions"

logger = logging.getLogger(__name__)


def read_bot_token() -> str:
    """ТОЛЬКО из окружения (INVITER_ADMIN_BOT_TOKEN, см. .env.example) —
    никогда из config.yaml, никогда не логируется (тот же принцип, что и
    reader/public_bot/main.py::read_bot_token)."""
    load_dotenv()
    token = os.getenv("INVITER_ADMIN_BOT_TOKEN")
    if not token:
        raise ConfigError(
            "INVITER_ADMIN_BOT_TOKEN не задан в .env — inviter admin bot не может быть запущен. "
            "См. .env.example."
        )
    return token


def _build_account_client_factory(settings: Settings):
    """Тот же инлайн-приём, что и везде в reader/inviter/ (authorize.py/
    manage.py/main.py каждый строит такую же фабрику самостоятельно, не
    делясь одной реализацией) — используется и для AccountAuthCoordinator
    (новые/переавторизуемые аккаунты), и для sync (уже существующие)."""

    def factory(session_path) -> TelegramClient:
        return TelegramClient(
            session_path, settings.telegram.api_id, settings.telegram.api_hash,
            receive_updates=False,
        )

    return factory


def _build_threads_panel(state_repository, is_trusted, trusted_ids=(), inbound=None):
    """(ThreadsController, ThreadsRepository) или (None, None).

    inbound — счётчик добровольных обращений из Threads (раздел «ФармМост»)
    для сводной статистики; trusted_ids — доверенные администраторы бота
    (для экрана «👥 Операторы»).

    Подключается, только если есть config/threads_directions.yaml с
    admin_panel.enabled и хотя бы одним включённым направлением. Ошибка
    конфигурации/БД Threads не мешает запуску бота — раздела просто нет."""
    if not THREADS_CONFIG_PATH.exists():
        return None, None
    try:
        from reader.inviter_admin_bot.threads_controller import ThreadsController
        from reader.threads_monitor.config import ThreadsConfigError, load_threads_config
        from reader.threads_monitor.factory import build_lexicon
        from reader.threads_monitor.panel import ThreadsPanelService
        from reader.threads_monitor.storage import ThreadsRepository
    except Exception as exc:
        logger.warning("Раздел Threads-аналитики не подключён: %s", type(exc).__name__)
        return None, None
    try:
        cfg = load_threads_config(THREADS_CONFIG_PATH, root=PROJECT_ROOT)
        if not cfg.admin_panel_enabled or not cfg.enabled_directions():
            return None, None
        min_terms = {d.id: build_lexicon(cfg, d).unknown_min_occurrences for d in cfg.enabled_directions()}
        repository = ThreadsRepository(cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
    except ThreadsConfigError as exc:
        logger.warning("Раздел Threads-аналитики не подключён: %s", exc)
        return None, None
    except Exception as exc:
        logger.warning("Раздел Threads-аналитики не подключён: %s", type(exc).__name__)
        return None, None
    panel = ThreadsPanelService(cfg, repository, min_term_occurrences=min_terms, inbound=inbound)
    logger.info("✔ Раздел Threads-аналитики подключён: %s", ", ".join(d.id for d in panel.directions()))
    controller = ThreadsController(panel, state_repository, is_trusted=is_trusted, trusted_ids=tuple(trusted_ids),
                                   demo_available=cfg.admin_panel_demo)
    return controller, repository


def _build_threads_demo(threads_controller, send, edit, is_trusted, send_html=None):
    """Демо-режим раздела (ThreadsDemoUI) или None. Своя БД
    data/threads_operator_demo/demo.db; ошибка — демо просто нет."""
    if threads_controller is None or not threads_controller.panel.cfg.admin_panel_demo:
        return None
    try:
        from reader.inviter_admin_bot import threads_callbacks
        from reader.inviter_admin_bot.threads_demo import ThreadsDemoUI
        from reader.threads_monitor.demo_mode import DIRECTION, DemoMode
        demo = DemoMode(threads_controller.panel.cfg, PROJECT_ROOT / "data" / "threads_operator_demo", send, edit,
                        back_row=[("⬅️ В раздел", threads_callbacks.home(DIRECTION))], send_html=send_html)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Демо-режим раздела Threads не подключён: %s", type(exc).__name__)
        return None
    logger.info("✔ Демо-режим раздела Threads доступен администраторам")
    return ThreadsDemoUI(demo, is_trusted=is_trusted)


def _threads_inbound(pharmbridge_panel):
    """Обращения «ФармМоста», пришедшие по ссылке из Threads (/start threads)."""
    if pharmbridge_panel is None:
        return None

    def inbound(start, end):
        return pharmbridge_panel.store.source_funnel(start, end).get(
            "threads", {"surveys": 0, "contacts": 0, "answered": 0},
        )

    return inbound


def _build_operator_queue_store():
    """(OperatorQueueConfig, OperatorQueueStore, closable) или (None, None, None).

    Только при operator_queue.enabled в config/threads_directions.yaml
    (по умолчанию выключено). Ошибка — режима просто нет, бот работает."""
    if not THREADS_CONFIG_PATH.exists():
        return None, None, None
    try:
        from reader.threads_monitor.config import load_threads_config
        from reader.threads_monitor.operator_queue import OperatorQueueStore
        from reader.threads_monitor.storage import ThreadsRepository
        cfg = load_threads_config(THREADS_CONFIG_PATH, root=PROJECT_ROOT)
        if not cfg.operator_queue.enabled:
            return None, None, None
        repository = ThreadsRepository(cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
        store = OperatorQueueStore(repository.conn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Очередь обсуждений для операторов не подключена: %s", type(exc).__name__)
        return None, None, None
    logger.info("✔ Очередь обсуждений для операторов: %d оператор(ов)", len(cfg.operator_queue.operators))
    return cfg.operator_queue, store, repository


async def _publish_bot_username(client, queue_store, threads_demo) -> None:
    """Username бота — для ссылки «🔗 Открыть карточку»: в базу очереди (её
    читает лента пользовательского аккаунта в процессе reader/main.py) и в
    демо-режим. Ошибка не мешает боту: ссылок просто не будет."""
    if queue_store is None and threads_demo is None:
        return
    try:
        me = await client.get_me()
        username = getattr(me, "username", None)
        if not username:
            return
        if queue_store is not None:
            from reader.threads_monitor.lead_feed import META_BOT_USERNAME
            queue_store.set_meta(META_BOT_USERNAME, username)
        if threads_demo is not None:
            threads_demo.demo.bot_username = username
    except Exception as exc:  # noqa: BLE001
        logger.warning("Username бота для ссылок на карточки не получен: %s", type(exc).__name__)


def _inline_buttons(rows):
    """[(подпись, bytes callback | str https-ссылка)] → кнопки Telethon."""
    from reader.inviter_admin_bot.handlers import inline_buttons
    return inline_buttons(rows)


def _build_pharmbridge_panel(state_repository, is_trusted, trusted_ids):
    """(PharmBridgeController, PharmBridgePanel, closables) или (None, None, []).

    Подключается, только если есть config/pharmbridge.yaml с
    admin_panel.enabled: true. Любая ошибка — раздела просто нет, бот
    запускается как раньше."""
    if not PHARMBRIDGE_CONFIG_PATH.exists():
        return None, None, []
    try:
        from reader.inviter_admin_bot.pharmbridge_controller import PharmBridgeController
        from reader.pharmbridge.config import PharmBridgeConfigError, load_pharmbridge_config
        from reader.pharmbridge.factory import build_panel
    except Exception as exc:
        logger.warning("Раздел «ФармМост» не подключён: %s", type(exc).__name__)
        return None, None, []
    try:
        cfg = load_pharmbridge_config(PHARMBRIDGE_CONFIG_PATH, root=PROJECT_ROOT)
        if not cfg.admin_panel_enabled:
            return None, None, []
        cfg = cfg.with_trusted(frozenset(trusted_ids))
        panel, closables = build_panel(cfg)
    except PharmBridgeConfigError as exc:
        logger.warning("Раздел «ФармМост» не подключён: %s", exc)
        return None, None, []
    except Exception as exc:
        logger.warning("Раздел «ФармМост» не подключён: %s", type(exc).__name__)
        return None, None, []
    logger.info("✔ Раздел «ФармМост» подключён")
    return PharmBridgeController(panel, state_repository, is_trusted=is_trusted), panel, closables


async def run() -> None:
    settings = load_settings(CONFIG_PATH)
    setup_logging(settings.app.log_level)
    token = read_bot_token()

    account_repository = TelegramAccountRepository(settings.app.users_db_file)
    campaign_repository = InviteCampaignRepository(settings.app.users_db_file)
    invite_repository = UserCampaignInviteRepository(settings.app.users_db_file)
    runtime_state_repository = InviterRuntimeStateRepository(settings.app.users_db_file)
    conversation_state_repository = AdminBotConversationStateRepository(settings.app.users_db_file)
    lead_repository = CampaignLeadRepository(settings.app.users_db_file)

    account_client_factory = _build_account_client_factory(settings)

    service = InviterAdminService(
        account_repository, campaign_repository, invite_repository, runtime_state_repository,
        db_path=settings.app.users_db_file,
        trusted_admin_user_ids=frozenset(settings.inviter_admin_bot.trusted_admin_user_ids),
        worker_poll_interval_seconds=settings.inviter.worker.poll_interval_seconds,
        lead_repository=lead_repository,
        # "🔄 Обновить лиды" — та же сессия чтения истории, что и у
        # reader/sync_users.py (не сессия аккаунтов инвайтера, которыми
        # параллельно пользуется worker); только connect(), без
        # интерактивной авторизации.
        lead_scan_client_factory=lambda: account_client_factory(str(settings.telegram.session_path_sync)),
        pool_refresh_interval_seconds=settings.inviter.worker.lead_pool_refresh_interval_seconds,
        lead_scan_lock_path=settings.telegram.session_path_sync,
    )
    auth_coordinator = AccountAuthCoordinator(
        account_client_factory, account_repository, sessions_dir=_ACCOUNT_SESSIONS_DIR,
    )
    # "✉️ ЛС-кампании" — только конфигурация (Phase 1): те же users.db и
    # telegram_accounts, группы — из того же groups.yaml, что и у Reader
    # (перечитывается на каждом открытии экрана, без перезапуска бота).
    dm_campaign_repository = DmCampaignRepository(settings.app.users_db_file)
    # "📨 Черновики" — ручная проверка ЛС-черновиков оператором (✅/✏️/⏭).
    # Phase 3C: реальная отправка ТОЛЬКО по "✅ Да, отправить" trusted-
    # оператора (DmSendService), фонового отправителя нет.
    dm_outreach_repository = DmOutreachRepository(settings.app.users_db_file)
    dm_sender_states = DmSenderStateRepository(settings.app.users_db_file)
    # Feedback learning: пример пишется только после успешной отправки
    # (копится всегда; в prompt — только при dm_outreach.feedback_learning_enabled).
    dm_feedback = DmFeedbackRepository(settings.app.users_db_file)
    # Доступ отправителей к исходным группам (source_message): пишется при
    # отправке, учитывается при выборе отправителя.
    dm_source_access = DmSourceAccessRepository(settings.app.users_db_file)
    dm_send_service = DmSendService(
        dm_outreach_repository, dm_campaign_repository, account_repository, dm_sender_states,
        client_factory=build_sender_client_factory(settings.telegram.api_id, settings.telegram.api_hash, PROJECT_ROOT),
        session_exists=build_session_exists(PROJECT_ROOT),
        recipient_cooldown=timedelta(days=settings.dm_outreach.recipient_cooldown_days),
        sender_daily_cap=settings.dm_outreach.sender_daily_cap,
        sender_daily_cap_overrides=settings.dm_outreach.sender_daily_cap_overrides,
        feedback_repository=dm_feedback,
        source_access=dm_source_access,
    )

    def dm_sender_label(account_id: int) -> str | None:
        account = account_repository.get(account_id)
        if account is None:
            return None
        return account.name if account.name.startswith("@") else f"аккаунт #{account.id}"

    dm_drafts = DmDraftController(
        dm_outreach_repository, dm_campaign_repository, conversation_state_repository,
        is_trusted=service.is_trusted, back_callback=dm_campaign_callbacks.LIST,
        send_service=dm_send_service, sender_label=dm_sender_label,
    )
    dm_campaigns = DmCampaignController(
        dm_campaign_repository, account_repository, conversation_state_repository,
        is_trusted=service.is_trusted,
        groups_provider=lambda: load_groups(settings.app.groups_file),
        drafts=dm_drafts,
    )
    pharmbridge_controller, pharmbridge_panel, pharmbridge_closables = _build_pharmbridge_panel(
        conversation_state_repository, service.is_trusted, settings.inviter_admin_bot.trusted_admin_user_ids,
    )
    threads_controller, threads_repository = _build_threads_panel(
        conversation_state_repository, service.is_trusted, settings.inviter_admin_bot.trusted_admin_user_ids,
        inbound=_threads_inbound(pharmbridge_panel),
    )
    controller = AdminBotController(
        service, auth_coordinator, conversation_state_repository,
        sync_client_factory=lambda account: account_client_factory(account.session_path),
        dm_campaigns=dm_campaigns,
        threads=threads_controller,
        pharmbridge=pharmbridge_controller,
    )

    client = TelegramClient(str(_SESSION_PATH), settings.telegram.api_id, settings.telegram.api_hash)
    queue_cfg, queue_store, queue_repository = _build_operator_queue_store()
    operator_queue = None
    if queue_store is not None:
        from reader.inviter_admin_bot import threads_callbacks
        from reader.threads_monitor.operator_queue import OperatorQueueDispatcher

        async def queue_send(chat_id: int, text: str, rows) -> int:
            message = await client.send_message(chat_id, text, buttons=_inline_buttons(rows), link_preview=False)
            return message.id

        async def queue_edit(chat_id: int, message_id: int, text: str, rows) -> None:
            await client.edit_message(chat_id, message_id, text, buttons=_inline_buttons(rows), link_preview=False)

        operator_queue = OperatorQueueDispatcher(
            queue_store, queue_cfg, queue_send, queue_edit,
            back_row=[("⬅️ В раздел", threads_callbacks.home(queue_cfg.direction))],
        )

    async def demo_send(chat_id: int, text: str, rows) -> int:
        message = await client.send_message(chat_id, text, buttons=_inline_buttons(rows), link_preview=False)
        return message.id

    async def demo_edit(chat_id: int, message_id: int, text: str, rows) -> None:
        await client.edit_message(chat_id, message_id, text, buttons=_inline_buttons(rows), link_preview=False)

    async def demo_send_html(chat_id: int, text: str) -> int:
        message = await client.send_message(chat_id, text, parse_mode="html", link_preview=False)
        return message.id

    threads_demo = _build_threads_demo(threads_controller, demo_send, demo_edit, service.is_trusted,
                                       send_html=demo_send_html)
    register(client, controller, operator_queue=operator_queue, threads_demo=threads_demo)

    async def send_to_operator(operator_id: int, reply) -> None:
        buttons = [[Button.inline(label, data) for label, data in row] for row in reply.inline_rows or []] or None
        await client.send_message(operator_id, reply.text, buttons=buttons)

    notifier = DmDraftNotifier(
        dm_outreach_repository, dm_drafts, send_to_operator,
        settings.inviter_admin_bot.trusted_admin_user_ids,
    )
    pharmbridge_notifier = None
    if pharmbridge_panel is not None and pharmbridge_panel.cfg.notify_new_requests:
        from reader.inviter_admin_bot import pharmbridge_callbacks
        from reader.pharmbridge.notifier import PharmBridgeNotifier
        recipients = [m.id for m in pharmbridge_panel.managers()] or list(
            settings.inviter_admin_bot.trusted_admin_user_ids
        )
        pharmbridge_notifier = PharmBridgeNotifier(
            pharmbridge_panel.store, send_to_operator, recipients, title=pharmbridge_panel.title,
            drug_name=pharmbridge_panel.drug_name, card_callback=pharmbridge_callbacks.card,
            poll_seconds=pharmbridge_panel.cfg.notify_poll_seconds,
        )
    notifier_task = None
    pharmbridge_task = None
    queue_task = None
    demo_task = None
    try:
        await client.start(bot_token=token)
        logger.info("✔ Inviter admin bot подключён")
        await _publish_bot_username(client, queue_store, threads_demo)
        notifier_task = asyncio.create_task(notifier.run_forever())
        if pharmbridge_notifier is not None:
            pharmbridge_task = asyncio.create_task(pharmbridge_notifier.run_forever())
        if operator_queue is not None:
            queue_task = asyncio.create_task(operator_queue.run_forever())
        if threads_demo is not None:
            demo_task = asyncio.create_task(threads_demo.demo.run_forever())
        await client.run_until_disconnected()
    finally:
        if notifier_task is not None:
            notifier_task.cancel()
        if pharmbridge_task is not None:
            pharmbridge_task.cancel()
        if queue_task is not None:
            queue_task.cancel()
        if demo_task is not None:
            demo_task.cancel()
        if threads_demo is not None:
            threads_demo.demo.close()
        if queue_repository is not None:
            queue_repository.close()
        for closable in pharmbridge_closables:
            closable.close()
        dm_outreach_repository.close()
        dm_sender_states.close()
        dm_feedback.close()
        dm_source_access.close()
        account_repository.close()
        campaign_repository.close()
        invite_repository.close()
        runtime_state_repository.close()
        conversation_state_repository.close()
        lead_repository.close()
        dm_campaign_repository.close()
        if threads_repository is not None:
            threads_repository.close()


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
