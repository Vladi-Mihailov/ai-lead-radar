"""Фоновые задачи Threads-монитора для reader/jobs/scheduler.py::Scheduler.

- ThreadsCollectorJob — один поисковый запрос за раз по планировщику;
  429/Retry-After → пауза в БД + уведомление; недействительный токен или
  нет разрешения → сбор остановлен + уведомление (один раз на состояние);
  возобновление → уведомление. Полнота наблюдения (coverage.py): успешные,
  пустые и неудачные проверки, пропуски по 429/ошибкам, ответы ровно в
  limit (окно дочитывается запросами с until, иначе — «обрезано»); права на
  чужие публикации — по сравнению id выдачи с id своих публикаций.
- ThreadsTokenJob — раз в 6 ч: refresh долгоживущего токена, когда до
  истечения ≤ refresh_when_days_left; предупреждение при ≤ warn_when_days_left.
- ThreadsDailyReportJob — ежедневный отчёт в daily_report.time по
  Asia/Tbilisi (дата отправки хранится в БД — после перезапуска не
  дублируется).
- ThreadsMaintenanceJob — раз в сутки удаляет истёкшие отпечатки,
  журнал API старше 48 ч и заявки после срока хранения.
"""

import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone

from reader.jobs.base import Job
from reader.threads_monitor.api_client import (
    ThreadsApiClient,
    ThreadsApiError,
    ThreadsPermissionMissing,
    ThreadsRateLimited,
    ThreadsTokenInvalid,
    ThreadsTransientError,
)
from reader.threads_monitor import coverage as cov
from reader.threads_monitor.config import DirectionConfig, ThreadsMonitorConfig
from reader.threads_monitor.notifier import Notifier, notify_all
from reader.threads_monitor.planner import QueryPlanner, QuerySpec
from reader.threads_monitor.processor import DirectionProcessor, ProcessStats
from reader.threads_monitor.stats import resolve_period, summarize, today_local
from reader.threads_monitor.storage import ThreadsRepository, format_time, parse_time
from reader.threads_monitor.texts import format_daily_report
from reader.threads_monitor.token_store import TokenRecord, TokenStore

logger = logging.getLogger(__name__)

STATE_STOP_REASON = "collector_stop_reason"
STATE_STOP_TOKEN_MTIME = "collector_stop_token_mtime"
STATE_ALERTED = "collector_alerted_state"
STATE_TOKEN_ALERTED = "token_alerted_state"
# Retry-After больше суток — не ждём вслепую, а пробуем через сутки.
MAX_RATE_LIMIT_PAUSE_SECONDS = 24 * 3600


def direction_enabled(repo: ThreadsRepository, d: DirectionConfig) -> bool:
    """Конфиг задаёт, можно ли включать; ⚙️ в боте может выключить/включить."""
    if not d.enabled:
        return False
    override = repo.direction_override(d.id)
    return d.enabled if override is None else override


class _Alerts:
    """Уведомление один раз на смену состояния сбора."""

    def __init__(self, repo: ThreadsRepository, notifier: Notifier, recipients: tuple[int, ...], *, state_key: str = STATE_ALERTED):
        self._repo = repo
        self._notifier = notifier
        self._recipients = recipients
        self._key = state_key

    def current(self) -> str | None:
        return self._repo.get_state(self._key)

    async def state(self, key: str, text: str) -> None:
        if self._repo.get_state(self._key) == key:
            return
        self._repo.set_state(self._key, key)
        await notify_all(self._notifier, self._recipients, text)


class ThreadsCollectorJob(Job):
    name = "threads_collector"

    def __init__(
        self,
        cfg: ThreadsMonitorConfig,
        repo: ThreadsRepository,
        planner: QueryPlanner,
        specs: list[QuerySpec],
        processors: dict[str, DirectionProcessor],
        client: ThreadsApiClient | None,
        token_store: TokenStore,
        notifier: Notifier,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._cfg = cfg
        self._repo = repo
        self._planner = planner
        self._specs = specs
        self._processors = processors
        self._client = client
        self._tokens = token_store
        self._clock = clock
        recipients = sorted({r for d in cfg.enabled_directions() for r in d.alert_recipients})
        self._alerts = _Alerts(repo, notifier, tuple(recipients))
        self._next: QuerySpec | None = None
        self.last_stats = ProcessStats()
        self.access = cov.AccessTracker(repo)

    def _enabled(self) -> set[str]:
        return {d.id for d in self._cfg.directions if direction_enabled(self._repo, d) and d.id in self._processors}

    def _token_mtime(self) -> str:
        try:
            return str(self._tokens.path.stat().st_mtime)
        except OSError:
            return "none"

    def stopped_reason(self) -> str | None:
        reason = self._repo.get_state(STATE_STOP_REASON)
        if reason and self._repo.get_state(STATE_STOP_TOKEN_MTIME) != self._token_mtime():
            # Токен заменили (новый OAuth / refresh) — пробуем снова.
            self._repo.set_state(STATE_STOP_REASON, None)
            return None
        return reason

    async def should_run(self, now: datetime) -> bool:
        if self._client is None or self.stopped_reason():
            return False
        if self._tokens.load(now) is None:
            return False  # токена ещё нет — ждём oauth_cli exchange
        enabled = self._enabled()
        if not enabled:
            return False
        self._next = self._planner.next_query(now, self._specs, enabled)
        return self._next is not None

    async def _stop(self, reason: str, text: str) -> None:
        self._repo.set_state(STATE_STOP_REASON, reason)
        self._repo.set_state(STATE_STOP_TOKEN_MTIME, self._token_mtime())
        await self._alerts.state(f"stopped:{reason}", text)

    async def _search(self, spec: QuerySpec, since: int | None, now: datetime, day: str):
        """Поиск с дочитыванием окна: ответ ровно в limit → запрос с until =
        самая старая полученная публикация (не больше max_window_splits раз).
        Окно, оставшееся полным и после этого, помечается обрезанным."""
        result = await self._client.keyword_search(spec.text, search_type=spec.search_type, since=since)
        if not getattr(result, "at_limit", False):
            return result
        self._repo.incr(day, "", cov.C_AT_LIMIT, 1)
        seen = {p.id for p in result.posts}
        splits = 0
        current = result
        while getattr(current, "at_limit", False) and current.posts and splits < self._cfg.api.max_window_splits:
            oldest = min(int(p.timestamp.timestamp()) for p in current.posts)
            if since is not None and oldest <= since:
                break
            splits += 1
            current = await self._client.keyword_search(
                spec.text, search_type=spec.search_type, since=since, until=oldest,
            )
            fresh = [p for p in current.posts if p.id not in seen]
            seen.update(p.id for p in fresh)
            result.posts.extend(fresh)
            result.http_calls += current.http_calls
            result.pages += current.pages
            if not fresh:
                break   # API не сдвинул окно — дальше не продвинуться
        self._repo.incr(day, "", cov.C_SPLITS, splits)
        if getattr(current, "at_limit", False) and current.posts:
            self._repo.incr(day, "", cov.C_TRUNCATED, 1)
            logger.warning("threads: окно запроса %s обрезано (ответ = limit после %d дозапросов)", spec.key, splits)
        return result

    async def run(self) -> None:
        spec, self._next = self._next, None
        if spec is None or self._client is None:
            return
        now = self._clock()
        day = self._repo.local_day(now)
        cov.mark_observation_started(self._repo, now)
        await self.access.refresh_own(getattr(self._client, "own_post_ids", None), now,
                                      scan=getattr(self._client, "own_posts_scan", None))
        since = self._planner.since_for(spec)
        try:
            result = await self._search(spec, since, now, day)
        except ThreadsRateLimited as exc:
            pause = exc.retry_after if exc.retry_after is not None else self._cfg.api.default_rate_limit_pause_seconds
            until = now + timedelta(seconds=min(MAX_RATE_LIMIT_PAUSE_SECONDS, max(60.0, pause)))
            self._planner.pause(until)
            self._repo.log_api_call(now, spec.key, exc.status or 429, 0)
            self._repo.incr(day, "", "api_requests", 1)
            self._repo.incr(day, "", "api_rate_limited", 1)
            self._repo.incr(day, "", cov.C_MISSED_RATE_LIMIT, 1)
            logger.warning("threads: лимит API (status=%s code=%s), пауза до %s", exc.status, exc.code, format_time(until))
            local = until.astimezone(self._repo.tz)
            await self._alerts.state(
                f"paused:{format_time(until)[:13]}",
                f"⏸ Threads: сбор приостановлен — лимит API. Возобновится около {local:%H:%M} (Тбилиси).",
            )
            return
        except ThreadsTokenInvalid as exc:
            self._repo.incr(day, "", "api_errors", 1)
            self._repo.incr(day, "", cov.C_FAILED, 1)
            self.access.revoke(now)
            logger.error("threads: токен недействителен (status=%s code=%s) — сбор остановлен", exc.status, exc.code)
            await self._stop(
                "token_invalid",
                "⛔ Threads: сбор ОСТАНОВЛЕН — токен недействителен или истёк. "
                "Нужна повторная авторизация (docs/threads/META_APP_SETUP.md, шаг «Токен»).",
            )
            return
        except ThreadsPermissionMissing as exc:
            self._repo.incr(day, "", "api_errors", 1)
            self._repo.incr(day, "", cov.C_FAILED, 1)
            self.access.revoke(now)
            logger.error("threads: нет разрешения (status=%s code=%s) — сбор остановлен", exc.status, exc.code)
            await self._stop(
                "permission_missing",
                "⛔ Threads: сбор ОСТАНОВЛЕН — у приложения нет разрешения threads_keyword_search "
                "(или оно отозвано). Проверьте App Review и выданные разрешения.",
            )
            return
        except ThreadsTransientError as exc:
            self._repo.incr(day, "", "api_errors", 1)
            self._repo.incr(day, "", cov.C_FAILED, 1)
            self._repo.incr(day, "", cov.C_MISSED_ERROR, 1)
            self._repo.log_api_call(now, spec.key, exc.status or 0, 0)
            backoff = now + timedelta(seconds=self._cfg.api.backoff_max_seconds)
            self._planner.pause(backoff)
            logger.warning("threads: временная ошибка API (status=%s) — пауза %ss", exc.status, int(self._cfg.api.backoff_max_seconds))
            return
        except ThreadsApiError as exc:
            self._repo.incr(day, "", "api_errors", 1)
            self._repo.incr(day, "", cov.C_FAILED, 1)
            self._repo.incr(day, "", cov.C_MISSED_ERROR, 1)
            self._repo.log_api_call(now, spec.key, exc.status or 0, 0)
            logger.warning("threads: ошибка API (status=%s code=%s) для запроса %s", exc.status, exc.code, spec.key)
            self._repo.record_query_run(spec.key, at=now, results=0, relevant=0, last_post_ts=None)
            return

        for i in range(result.http_calls):
            self._repo.log_api_call(now, spec.key, 200, len(result.posts) if i == 0 else 0)
        self._repo.incr(day, "", "api_requests", result.http_calls)
        self._repo.incr(day, "", cov.C_OK, 1)
        self._repo.set_state(cov.STATE_LAST_SUCCESS, format_time(now))
        if result.posts:
            self._repo.incr(day, "", "api_nonempty", 1)
        else:
            self._repo.incr(day, "", cov.C_EMPTY, 1)
        # Свои публикации (в т.ч. только что опубликованные) не подтверждают
        # публичный поиск и не входят в статистику спроса.
        unsure = await self.access.sync_recent(result.posts, now, getattr(self._client, "own_posts_since", None))
        self.access.observe([(p.id, getattr(p, "is_own", None)) for p in result.posts], now, unsure=unsure)
        demand_posts = [
            p for p in result.posts
            if getattr(p, "is_own", None) is not True and not self.access.is_own(p.id)
            and (str(p.id) not in unsure or getattr(p, "is_own", None) is False)
        ]
        if len(demand_posts) != len(result.posts):
            self._repo.incr(day, "", cov.C_OWN_EXCLUDED, len(result.posts) - len(demand_posts))
        if self._alerts.current() not in (None, "ok"):
            await self._alerts.state("ok", "▶️ Threads: сбор возобновлён.")

        total = ProcessStats()
        enabled = self._enabled()
        for direction_id in spec.directions:
            if direction_id not in enabled:
                continue
            stats = await self._processors[direction_id].process(demand_posts, query_key=spec.key, now=now)
            total.merge(stats)
        newest = max((int(p.timestamp.timestamp()) for p in result.posts), default=None)
        self._repo.record_query_run(
            spec.key, at=now, results=len(result.posts), relevant=total.counted, last_post_ts=newest,
        )
        self.last_stats = total
        if result.usage_percent is not None and result.usage_percent >= 90:
            until = now + timedelta(minutes=30)
            self._planner.pause(until)
            logger.warning("threads: X-App-Usage %.0f%% — пауза 30 мин", result.usage_percent)


STATE_TOKEN_REFRESH_FAILURES = "token_refresh_failures"
STATE_TOKEN_REFRESHED_AT = "token_refreshed_at"


class ThreadsTokenJob(Job):
    name = "threads_token"

    def __init__(
        self, cfg: ThreadsMonitorConfig, repo: ThreadsRepository, token_store: TokenStore,
        client: ThreadsApiClient | None, notifier: Notifier, *, interval: timedelta = timedelta(hours=6),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._cfg = cfg
        self._repo = repo
        self._tokens = token_store
        self._client = client
        self._interval = interval
        self._clock = clock
        recipients = sorted({r for d in cfg.enabled_directions() for r in d.alert_recipients})
        # Свой ключ: предупреждения о токене не должны «возобновлять» сбор.
        self._alerts = _Alerts(repo, notifier, tuple(recipients), state_key=STATE_TOKEN_ALERTED)

    async def should_run(self, now: datetime) -> bool:
        raw = self._repo.get_state("token_checked_at")
        return raw is None or now - parse_time(raw) >= self._interval

    async def run(self) -> None:
        now = self._clock()
        self._repo.set_state("token_checked_at", format_time(now))
        record = self._tokens.load(now)
        if record is None:
            return
        days_left = record.days_left(now)
        if record.expired(now):
            await self._alerts.state(
                "token_expired",
                "⛔ Threads: токен ИСТЁК, сбор остановлен. Нужна повторная авторизация (META_APP_SETUP.md).",
            )
            return
        if days_left <= self._cfg.api.token.refresh_when_days_left and record.can_refresh(now) and self._client:
            try:
                token, expires_in = await self._client.refresh_long_lived_token(record.access_token)
            except ThreadsApiError as exc:
                failures = int(self._repo.get_state(STATE_TOKEN_REFRESH_FAILURES) or 0) + 1
                self._repo.set_state(STATE_TOKEN_REFRESH_FAILURES, str(failures))
                logger.warning("threads: refresh токена не удался (status=%s code=%s), попытка %d",
                               exc.status, exc.code, failures)
                if isinstance(exc, ThreadsTokenInvalid):
                    await self._alerts.state(
                        "token_refresh_invalid",
                        "⛔ Threads: продлить токен нельзя — Meta считает его недействительным "
                        f"(status={exc.status}, code={exc.code}). Нужна повторная авторизация "
                        "(META_APP_SETUP.md, «OAuth / токен»). Сбор остановится, когда токен истечёт.",
                    )
                else:
                    # одно уведомление в день, пока продление не восстановится
                    await self._alerts.state(
                        f"token_refresh_failed:{self._repo.local_day(now)}",
                        f"⚠️ Threads: не удалось продлить токен (status={exc.status}, code={exc.code}), "
                        f"попытка {failures}. Осталось {days_left:.1f} дн.; следующая попытка — через "
                        f"{self._interval.total_seconds() / 3600:.0f} ч.",
                    )
            else:
                self._tokens.save(TokenRecord(token, now, now + timedelta(seconds=expires_in)))
                self._repo.set_state(STATE_TOKEN_REFRESHED_AT, format_time(now))
                failures = int(self._repo.get_state(STATE_TOKEN_REFRESH_FAILURES) or 0)
                self._repo.set_state(STATE_TOKEN_REFRESH_FAILURES, "0")
                logger.info("threads: токен обновлён, срок %.0f дн.", expires_in / 86400)
                if failures:
                    await self._alerts.state(
                        f"token_refreshed:{format_time(now)[:10]}",
                        f"✅ Threads: токен продлён после {failures} неудачных попыток, "
                        f"новый срок — {expires_in / 86400:.0f} дн.",
                    )
                return
        if days_left <= self._cfg.api.token.warn_when_days_left:
            await self._alerts.state(
                f"token_warn:{int(days_left)}",
                f"⚠️ Threads: токен истекает через {days_left:.1f} дн. и не обновился автоматически.",
            )


class ThreadsDailyReportJob(Job):
    name = "threads_daily_report"

    def __init__(
        self, cfg: ThreadsMonitorConfig, repo: ThreadsRepository, notifier: Notifier, *,
        min_term_occurrences: dict[str, int] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        token_store: TokenStore | None = None, specs: list[QuerySpec] | None = None,
    ):
        self._cfg = cfg
        self._repo = repo
        self._notifier = notifier
        self._min_terms = min_term_occurrences or {}
        self._clock = clock
        self._due: list[DirectionConfig] = []
        # С token_store отчёт показывает режим источника и полноту наблюдения.
        self._tokens = token_store
        self._per_day = cov.planned_per_day(
            [s.min_interval_minutes for s in specs or []], cfg.api.budget.usable, cfg.api.budget.window_hours,
        ) if specs else 0

    def _source(self, now: datetime, period) -> tuple:
        if self._tokens is None:
            return None, None, None
        record = self._tokens.load(now, bootstrap=False)
        token = "none" if record is None else ("expired" if record.expired(now) else "ok")
        demo = cov.is_demo(self._repo)
        current = cov.coverage(self._repo, period.start, period.end, per_day=self._per_day, now=now)
        previous = period.previous()
        prev_cov = cov.coverage(self._repo, previous.start, previous.end, per_day=self._per_day, now=now)
        access = cov.rights(self._repo, now)
        stopped = self._repo.get_state(STATE_STOP_REASON)
        status = cov.SourceStatus(
            mode=cov.source_mode(demo=demo, token="ok" if demo else token, stopped_reason=stopped,
                                 access=access, period=current),
            rights=access, token=token, stopped_reason=stopped, paused_until=None,
            last_success_at=cov.last_success(self._repo), day=current,
        )
        return status, current, prev_cov

    def _report_time(self, d: DirectionConfig) -> time:
        hh, mm = (int(x) for x in d.daily_report_time.split(":"))
        return time(hh, mm)

    async def should_run(self, now: datetime) -> bool:
        local = now.astimezone(self._repo.tz)
        self._due = []
        for d in self._cfg.directions:
            if not (d.daily_report_enabled and d.daily_report_recipients and direction_enabled(self._repo, d)):
                continue
            if local.time() < self._report_time(d):
                continue
            if self._repo.get_state(f"daily_report:{d.id}") == local.date().isoformat():
                continue
            self._due.append(d)
        return bool(self._due)

    async def run(self) -> None:
        now = self._clock()
        local_day = now.astimezone(self._repo.tz).date()
        for d in self._due:
            today = today_local(self._repo, now)
            # «За последние 24 часа» — вчерашние сутки по Тбилиси (отчёт в 09:00).
            period = resolve_period("yesterday", today)
            summary = summarize(self._repo, d.id, period, min_term_occurrences=self._min_terms.get(d.id, 2))
            previous = summarize(self._repo, d.id, period.previous(), min_term_occurrences=self._min_terms.get(d.id, 2))
            status, current_cov, prev_cov = self._source(now, period)
            text = format_daily_report(
                d.title, summary, previous, source=status, cov=current_cov, prev_cov=prev_cov, tz=self._repo.tz,
            )
            await notify_all(self._notifier, d.daily_report_recipients, text)
            self._repo.set_state(f"daily_report:{d.id}", local_day.isoformat())
        self._due = []


class ThreadsMaintenanceJob(Job):
    name = "threads_maintenance"

    def __init__(self, cfg: ThreadsMonitorConfig, repo: ThreadsRepository, *, text_window: timedelta,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._cfg = cfg
        self._repo = repo
        self._text_window = text_window
        self._clock = clock

    async def should_run(self, now: datetime) -> bool:
        raw = self._repo.get_state("maintenance_at")
        return raw is None or now - parse_time(raw) >= timedelta(hours=24)

    async def run(self) -> None:
        now = self._clock()
        removed = self._repo.purge(now, text_hash_window=self._text_window)
        self._repo.set_state("maintenance_at", format_time(now))
        logger.info("threads: обслуживание БД, удалено %s", removed)
