"""Автосбор пула лидов кампаний с источником (InviteCampaign.source_chats,
см. reader/inviter/lead_pool.py) — постоянное пополнение пула новыми
авторами без ручного "build-lead-pool --import".

Каждые lead_pool_refresh_interval_seconds (settings.inviter.worker) worker
дочитывает сообщения источников ПОСЛЕ checkpoint'а для каждой ВКЛЮЧЁННОЙ
кампании с пулом — та же функция scan_campaign_sources/import_scan, что и у
CLI и кнопки "🔄 Обновить лиды" админ-бота. Ничего не отправляет в Telegram
(только чтение истории/участников), не создаёт и не меняет
user_campaign_invites, не включает кампании и не трогает лимиты
приглашений. Кампании без пула (Грузия) не затрагиваются вовсе.

Первичный импорт истории отсюда НЕ выполняется (как и из админ-бота): его
сначала проверяют DRY RUN превью (manage.py build-lead-pool) и импортируют
явно (--import). Пока его нет, автосбор только записывает причину.

Время последней попытки хранится в БД (campaign_lead_refresh_state), поэтому
перезапуск worker'а не вызывает повторный проход раньше интервала, а
checkpoint не даёт перечитывать всю историю.
"""

import asyncio
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reader.inviter.lead_pool import (
    CampaignLeadRepository,
    import_scan,
    inviter_account_user_ids,
    load_checkpoints,
    scan_campaign_sources,
)
from reader.inviter.models import InviteCampaign
from reader.inviter.repository import InviteCampaignRepository
from reader.users.repository import UserRepository

logger = logging.getLogger(__name__)

PRIMARY_IMPORT_MISSING = "первичный импорт пула не выполнен (manage.py build-lead-pool --import)"
SESSION_NOT_AUTHORIZED = "сессия чтения истории не авторизована"
SESSION_BUSY = "сессия чтения истории занята другим процессом (CLI/админ-бот) — повтор в следующем цикле"
REFRESH_TIMEOUT_SECONDS = 240


@contextmanager
def history_session_lock(session_path) -> Iterator[bool]:
    """Неблокирующая межпроцессная блокировка сессии чтения истории
    (<session>.lock): одним .session-файлом Telethon нельзя пользоваться из
    двух процессов одновременно. True — блокировка взята, False — занята
    (вызывающий пропускает/отказывает, а не ждёт). Снимается и при падении
    процесса (flock/msvcrt держит ОС, а не файл). None — без блокировки."""
    if session_path is None:
        yield True
        return
    handle = open(f"{session_path}.lock", "a+")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def has_primary_import(lead_repository: CampaignLeadRepository, campaign: InviteCampaign) -> bool:
    """Для каждого источника есть checkpoint, пригодный для правила
    кампании (см. load_checkpoints: MATCH_ALL — только свой)."""
    checkpoints = load_checkpoints(lead_repository, campaign)
    return all(ref in checkpoints for ref in campaign.source_chats)


@dataclass(frozen=True)
class PoolRefreshResult:
    messages_scanned: int
    matching_messages: int
    new_leads: int
    source_message_at: datetime | None


async def refresh_campaign_pool(
    client, campaign: InviteCampaign, lead_repository: CampaignLeadRepository, *,
    db_path: Path, now: datetime,
) -> PoolRefreshResult:
    """Один инкрементальный проход по уже подключённому и авторизованному
    client: scan после checkpoint -> import_scan -> состояние автосбора.
    Вызывающий сам проверяет has_primary_import(). Исключения Telegram
    пробрасываются (вызывающий пишет record_refresh_failure)."""
    checkpoints = load_checkpoints(lead_repository, campaign)
    result = await scan_campaign_sources(client, campaign, checkpoints)
    user_repository = UserRepository(db_path)
    try:
        outcome = import_scan(
            result, lead_repository, user_repository, now=now,
            excluded_user_ids=inviter_account_user_ids(db_path),
        )
    finally:
        user_repository.close()
    lead_repository.record_refresh_success(
        campaign.id, at=now, messages_scanned=result.messages_scanned,
        new_leads=outcome.new_leads, source_message_at=result.max_message_at,
    )
    return PoolRefreshResult(
        messages_scanned=result.messages_scanned, matching_messages=result.matching_messages,
        new_leads=outcome.new_leads, source_message_at=result.max_message_at,
    )


class LeadPoolAutoRefresher:
    """Вызывается worker'ом перед каждым тиком (см. InviterWorker); сам
    решает, пора ли (интервал по campaign_lead_refresh_state). Клиент
    чтения истории подключается только на время прохода."""

    def __init__(
        self,
        campaign_repository: InviteCampaignRepository,
        *,
        db_path: Path,
        client_factory: Callable[[], object],
        interval_seconds: int,
        lead_repository: CampaignLeadRepository | None = None,
        clock: Callable[[], datetime] = _now,
        session_lock_path=None,
        timeout_seconds: float = REFRESH_TIMEOUT_SECONDS,
    ) -> None:
        self._campaigns = campaign_repository
        self._db_path = db_path
        self._client_factory = client_factory
        self._interval = timedelta(seconds=interval_seconds)
        self._owns_leads = lead_repository is None
        self._leads = lead_repository or CampaignLeadRepository(db_path)
        self._clock = clock
        # Путь .session чтения истории — для history_session_lock (None —
        # без блокировки, тесты). timeout — на проход ОДНОЙ кампании, чтобы
        # автосбор не задерживал тик приглашений/остановку сервиса.
        self._session_lock_path = session_lock_path
        self._timeout = timeout_seconds

    def close(self) -> None:
        if self._owns_leads:
            self._leads.close()

    def due_campaigns(self, now: datetime) -> list[InviteCampaign]:
        due = []
        for campaign in self._campaigns.list():
            if not (campaign.enabled and campaign.source_chats):
                continue
            state = self._leads.get_refresh_state(campaign.id)
            if state is not None and state.last_attempt_at is not None:
                if now - _as_utc(state.last_attempt_at) < self._interval:
                    continue
            due.append(campaign)
        return due

    async def maybe_refresh(self) -> list[int]:
        """Возвращает id кампаний, для которых была попытка (для тестов/лога)."""
        now = self._clock()
        due = self.due_campaigns(now)
        ready = []
        for campaign in due:
            if has_primary_import(self._leads, campaign):
                ready.append(campaign)
            else:
                self._leads.record_refresh_failure(campaign.id, at=now, error=PRIMARY_IMPORT_MISSING)
                logger.info("[LEAD POOL] %s: автосбор пропущен — %s.", campaign.label, PRIMARY_IMPORT_MISSING)
        if not ready:
            return [c.id for c in due]

        with history_session_lock(self._session_lock_path) as acquired:
            if not acquired:
                for campaign in ready:
                    self._leads.record_refresh_failure(campaign.id, at=now, error=SESSION_BUSY)
                logger.info("[LEAD POOL] Автосбор пропущен: %s.", SESSION_BUSY)
                return [c.id for c in due]
            await self._refresh(ready, now)
        return [c.id for c in due]

    async def _refresh(self, ready: list[InviteCampaign], now: datetime) -> None:
        client = None
        try:
            client = self._client_factory()
            await client.connect()
            if not await client.is_user_authorized():
                for campaign in ready:
                    self._leads.record_refresh_failure(campaign.id, at=now, error=SESSION_NOT_AUTHORIZED)
                logger.warning("[LEAD POOL] Автосбор не выполнен: %s.", SESSION_NOT_AUTHORIZED)
                return
            for campaign in ready:
                try:
                    # Отмена по таймауту возможна только во время чтения
                    # Telegram — запись в БД (import_scan) синхронная и идёт
                    # после него, поэтому частичного импорта не бывает.
                    outcome = await asyncio.wait_for(
                        refresh_campaign_pool(client, campaign, self._leads, db_path=self._db_path, now=now),
                        timeout=self._timeout,
                    )
                except Exception as exc:
                    error = (
                        f"таймаут {self._timeout:.0f} сек." if isinstance(exc, TimeoutError)
                        else f"{type(exc).__name__}: {exc}"
                    )
                    self._leads.record_refresh_failure(campaign.id, at=now, error=error)
                    logger.warning("[LEAD POOL] %s: автосбор не удался — %s", campaign.label, error)
                    continue
                logger.info(
                    "[LEAD POOL] %s: новых сообщений %d, новых авторов %d.",
                    campaign.label, outcome.messages_scanned, outcome.new_leads,
                )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            for campaign in ready:
                self._leads.record_refresh_failure(campaign.id, at=now, error=error)
            logger.warning("[LEAD POOL] Автосбор не выполнен: %s", error)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    logger.warning("[LEAD POOL] disconnect() клиента чтения истории не удался.")
