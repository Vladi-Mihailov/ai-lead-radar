"""Статус источника Threads и полнота наблюдения (coverage.py) без сети:
режимы «демо / нет доступа / только свои посты / публичный поиск
подтверждён / частичные данные», права по факту выдачи, ответ ровно в
limit (дочитывание окна через until), 429, отзыв разрешения, временная
ошибка, перекрывающиеся окна, перезапуск, ежедневный отчёт без удвоения."""

import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
import pytest

from reader.threads_monitor import coverage as cov
from reader.threads_monitor import texts
from reader.threads_monitor.api_client import (
    SearchResult,
    ThreadsApiClient,
    ThreadsPermissionMissing,
    ThreadsRateLimited,
    ThreadsTransientError,
)
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.jobs import STATE_STOP_REASON, ThreadsCollectorJob, ThreadsDailyReportJob
from reader.threads_monitor.main import Runtime
from reader.threads_monitor.notifier import LogNotifier
from reader.threads_monitor.processor import ThreadsPost
from reader.threads_monitor.stats import resolve_period, summarize, today_local
from reader.threads_monitor.storage import ThreadsRepository, format_time
from reader.threads_monitor.token_store import TokenRecord, TokenStore

CONFIG = PROJECT_ROOT / "config" / "threads_directions.yaml"
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)  # 14:00 Тбилиси
TEXT = "Где в Тбилиси купить оземпик?"


@pytest.fixture
def cfg():
    return load_threads_config(CONFIG, root=PROJECT_ROOT)


@pytest.fixture
def runtime(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv(cfg.storage.dedup_salt_env_var, "test-salt")
    monkeypatch.delenv(cfg.api.token.env_var, raising=False)
    rt = Runtime(cfg, db_path=tmp_path / "threads.db")
    rt.tokens = TokenStore(tmp_path / "token.json", env_var="THREADS_TEST_TOKEN_UNSET")
    yield rt
    rt.repo.close()


def _post(pid, minutes_ago, text=TEXT, is_own=None):
    return ThreadsPost(id=pid, text=text, timestamp=NOW - timedelta(minutes=minutes_ago), is_own=is_own)


class _Client:
    """Поиск по «ленте» posts (новые сначала): since/until — как у Meta
    (until исключительно), страница не больше limit. own — id своих
    публикаций для /me/threads (None — метода нет)."""

    def __init__(self, posts=(), *, limit=100, own=None, exc=None, ignore_until=False):
        self.feed = sorted(posts, key=lambda p: p.timestamp, reverse=True)
        self.limit = limit
        self.exc = exc
        self.ignore_until = ignore_until
        self.calls: list[tuple[int | None, int | None]] = []
        if own is not None:
            self._own = set(own)
            self.own_post_ids = self._own_post_ids

    async def _own_post_ids(self):
        return set(self._own)

    async def keyword_search(self, query, *, search_type="RECENT", since=None, limit=None, until=None):
        self.calls.append((since, until))
        if self.exc is not None:
            raise self.exc
        items = []
        for p in self.feed:
            ts = int(p.timestamp.timestamp())
            if since is not None and ts < since:
                continue
            if until is not None and not self.ignore_until and ts >= until:
                continue
            items.append(p)
        page = items[: self.limit]
        return SearchResult(posts=list(page), pages=1, http_calls=1, limit=self.limit, at_limit=len(page) >= self.limit)


def _job(runtime, client, now=NOW, notifier=None):
    if runtime.tokens.load(now) is None:
        runtime.tokens.save(TokenRecord("TESTTOKEN-1234567890", now - timedelta(days=1), now + timedelta(days=50)))
    return ThreadsCollectorJob(
        runtime.cfg, runtime.repo, runtime.planner, runtime.specs, runtime.processors, client,
        runtime.tokens, notifier or LogNotifier(), clock=lambda: now,
    )


async def _run(job, spec=None, now=NOW):
    """Один слот сбора: по планировщику или для заданного запроса."""
    if spec is None:
        assert await job.should_run(now)
    else:
        job._next = spec
    await job.run()


def _counters(repo, day="2026-12-20"):
    return repo.counters("", day, day)


def _per_day(runtime):
    return cov.planned_per_day(
        [s.min_interval_minutes for s in runtime.specs],
        runtime.cfg.api.budget.usable, runtime.cfg.api.budget.window_hours,
    )


# ---------------- режим источника ----------------

@pytest.mark.parametrize("kwargs, expected", [
    (dict(demo=True, token="none", stopped_reason=None, access=cov.RIGHTS_UNKNOWN, period=None), cov.MODE_DEMO),
    (dict(demo=False, token="none", stopped_reason=None, access=cov.RIGHTS_PUBLIC, period=None), cov.MODE_NO_ACCESS),
    (dict(demo=False, token="expired", stopped_reason=None, access=cov.RIGHTS_PUBLIC, period=None), cov.MODE_NO_ACCESS),
    (dict(demo=False, token="ok", stopped_reason="permission_missing", access=cov.RIGHTS_PUBLIC, period=None), cov.MODE_NO_ACCESS),
    (dict(demo=False, token="ok", stopped_reason="token_invalid", access=cov.RIGHTS_PUBLIC, period=None), cov.MODE_NO_ACCESS),
    # токен есть, HTTP 200 — но чужих публикаций не видели: права неизвестны
    (dict(demo=False, token="ok", stopped_reason=None, access=cov.RIGHTS_UNKNOWN, period=None), cov.MODE_NO_ACCESS),
    (dict(demo=False, token="ok", stopped_reason=None, access=cov.RIGHTS_OWN, period=None), cov.MODE_OWN_ONLY),
    (dict(demo=False, token="ok", stopped_reason=None, access=cov.RIGHTS_PUBLIC, period=None), cov.MODE_PARTIAL),
])
def test_source_mode_table(kwargs, expected):
    assert cov.source_mode(**kwargs) == expected


def test_public_mode_needs_complete_untruncated_coverage():
    full = cov.Coverage(date(2026, 12, 20), date(2026, 12, 20), planned=100, ok=95)
    gaps = replace(full, ok=60)
    cut = replace(full, truncated=1)
    base = dict(demo=False, token="ok", stopped_reason=None, access=cov.RIGHTS_PUBLIC)
    assert cov.source_mode(**base, period=full) == cov.MODE_PUBLIC
    assert cov.source_mode(**base, period=gaps) == cov.MODE_PARTIAL
    assert cov.source_mode(**base, period=cut) == cov.MODE_PARTIAL
    assert cov.MODE_OWN_ONLY not in cov.MARKET_MODES and cov.MODE_NO_ACCESS not in cov.MARKET_MODES


def test_comparable_only_when_both_periods_complete_and_close():
    a = cov.Coverage(date(2026, 12, 14), date(2026, 12, 20), planned=100, ok=100)
    b = replace(a, ok=95)
    c = replace(a, ok=70)
    assert cov.comparable(a, b)
    assert not cov.comparable(a, c)
    assert not cov.comparable(a, None)
    assert not cov.comparable(a, replace(b, truncated=2))


# ---------------- полнота наблюдения ----------------

def test_planned_checks_prorated_from_observation_start(tmp_path):
    repo = ThreadsRepository(tmp_path / "t.db", timezone_name="Asia/Tbilisi")
    tz = repo.tz
    day = date(2026, 12, 19)
    assert cov.coverage(repo, day, day, per_day=24, now=NOW).planned == 0  # наблюдение не начиналось
    noon = datetime.combine(day, time(12, 0), tzinfo=tz).astimezone(timezone.utc)
    cov.mark_observation_started(repo, noon)
    cov.mark_observation_started(repo, noon + timedelta(days=3))   # второй вызов не сдвигает начало
    c = cov.coverage(repo, day, day, per_day=24, now=NOW)
    assert c.started and c.planned == 12
    # сегодня (20.12) к 14:00 Тбилиси — 14 из 24 плановых проверок
    today = cov.coverage(repo, date(2026, 12, 20), date(2026, 12, 20), per_day=24, now=NOW)
    assert today.planned == 14
    repo.close()


def test_planned_per_day_capped_by_budget():
    assert cov.planned_per_day([60, 60], usable_per_window=1000, window_hours=24) == 48
    assert cov.planned_per_day([1] * 10, usable_per_window=1000, window_hours=24) == 1000


def test_public_rights_expire_without_fresh_evidence(tmp_path):
    repo = ThreadsRepository(tmp_path / "t.db", timezone_name="Asia/Tbilisi")
    repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_PUBLIC)
    repo.set_state(cov.STATE_PUBLIC_SEEN_AT, format_time(NOW - timedelta(days=cov.PUBLIC_EVIDENCE_DAYS + 1)))
    assert cov.rights(repo, NOW) == cov.RIGHTS_UNKNOWN
    repo.set_state(cov.STATE_PUBLIC_SEEN_AT, format_time(NOW - timedelta(days=1)))
    assert cov.rights(repo, NOW) == cov.RIGHTS_PUBLIC
    repo.close()


# ---------------- права по факту выдачи ----------------

async def test_access_public_when_foreign_post_seen(runtime):
    client = _Client([_post("f1", 5)], own={"own9001"})
    await _run(_job(runtime, client))
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_PUBLIC


async def test_own_reply_in_results_does_not_confirm_public_access(runtime):
    # /me/threads не содержит ответов: свой ответ узнаётся по owner.id (is_own True)
    # и не подтверждает публичный поиск; в спрос он тоже не попадает.
    client = _Client([_post("own9001", 5), _post("myreply7", 4, is_own=True)], own={"own9001"})
    await _run(_job(runtime, client))
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_OWN
    # подтверждённо чужая (owner.id другой) — публичный поиск есть
    job = _job(runtime, _Client([_post("x1", 5, is_own=False)], own={"own9001"}), now=NOW + timedelta(hours=1))
    await _run(job, now=NOW + timedelta(hours=1))
    assert cov.rights(runtime.repo, NOW + timedelta(hours=1)) == cov.RIGHTS_PUBLIC


async def test_incomplete_own_list_never_confirms_public_access(runtime):
    class _Big(_Client):
        async def own_posts_scan(self, max_pages=20):
            return {"own9001"}, False          # своих больше, чем прочитано
    await _run(_job(runtime, _Big([_post("f1", 5)], own={"own9001"})))
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_UNKNOWN


async def test_access_own_only_when_search_returns_only_own_posts(runtime):
    client = _Client([_post("own9001", 5)], own={"own9001"})
    await _run(_job(runtime, client))
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_OWN


async def test_access_unknown_without_own_ids_or_with_empty_results(runtime):
    # клиент не умеет /me/threads — сравнить не с чем, права не подтверждаются
    await _run(_job(runtime, _Client([_post("f1", 5)])))
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_UNKNOWN
    # пустая выдача ничего не доказывает
    job = _job(runtime, _Client([], own={"own9001"}), now=NOW + timedelta(hours=1))
    await _run(job, now=NOW + timedelta(hours=1))
    assert cov.rights(runtime.repo, NOW + timedelta(hours=1)) == cov.RIGHTS_UNKNOWN


async def test_own_post_ids_never_written_to_db(runtime):
    client = _Client([_post("f1", 5)], own={"own9001", "own9002"})
    await _run(_job(runtime, client))
    conn = runtime.repo._conn
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for row in conn.execute(f"SELECT * FROM {table}"):
            assert not any(isinstance(v, str) and "own900" in v for v in row), table


class _Fresh(_Client):
    """Своя публикация появилась ПОСЛЕ суточного чтения /me/threads."""

    def __init__(self, posts, *, own, new_own=(), since_fails=False, since_supported=True):
        super().__init__(posts, own=own)
        self.new_own = set(new_own)
        self.since_calls = []
        self.since_fails = since_fails
        if since_supported:
            self.own_posts_since = self._since

    async def _since(self, since):
        self.since_calls.append(since)
        if self.since_fails:
            raise RuntimeError("network")
        return set(self.new_own), True


async def test_fresh_own_post_after_daily_refresh_is_not_foreign_and_not_counted(runtime):
    spec = runtime.specs[0]
    client = _Fresh([], own={"own9001"})
    job = _job(runtime, client)
    await _run(job, spec)                      # суточное чтение своих: own9001
    later = NOW + timedelta(hours=2)
    client.feed = [_post("own9002", -119)]     # опубликована нами минуту назад (относительно later)
    client.new_own = {"own9002"}
    job._clock = lambda: later
    await _run(job, spec, now=later)
    assert client.since_calls, "свежая публикация должна запустить дочитывание своих"
    assert cov.rights(runtime.repo, later) != cov.RIGHTS_PUBLIC
    assert job.last_stats.counted == 0
    day = runtime.repo.local_day(later)
    assert runtime.repo.counters("", day, day).get(cov.C_OWN_EXCLUDED) == 1


async def test_fresh_foreign_post_confirms_public_after_own_sync(runtime):
    spec = runtime.specs[0]
    client = _Fresh([], own={"own9001"})
    job = _job(runtime, client)
    await _run(job, spec)
    later = NOW + timedelta(hours=2)
    client.feed = [_post("f77", -119)]
    job._clock = lambda: later
    await _run(job, spec, now=later)
    assert cov.rights(runtime.repo, later) == cov.RIGHTS_PUBLIC
    assert job.last_stats.counted == 1


@pytest.mark.parametrize("kwargs", [dict(since_fails=True), dict(since_supported=False)])
async def test_unverifiable_fresh_post_is_neither_foreign_nor_counted(runtime, kwargs):
    spec = runtime.specs[0]
    client = _Fresh([], own={"own9001"}, **kwargs)
    job = _job(runtime, client)
    await _run(job, spec)
    later = NOW + timedelta(hours=2)
    client.feed = [_post("x55", -119)]         # своя или чужая — проверить не удалось
    job._clock = lambda: later
    await _run(job, spec, now=later)
    assert cov.rights(runtime.repo, later) != cov.RIGHTS_PUBLIC
    assert job.last_stats.counted == 0


async def test_own_list_failure_is_retried_soon_not_next_day(runtime):
    calls = []

    class _Flaky(_Client):
        async def own_posts_scan(self, max_pages=20):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("temporary")
            return {"own9001"}, True

    spec = runtime.specs[0]
    client = _Flaky([], own={"own9001"})
    job = _job(runtime, client)
    await _run(job, spec)
    soon = NOW + timedelta(minutes=11)
    job._clock = lambda: soon
    await _run(job, spec, now=soon)
    assert len(calls) == 2


async def test_own_ids_fetched_at_most_daily(runtime):
    calls = []

    class _C(_Client):
        async def _own_post_ids(self):
            calls.append(1)
            return {"own9001"}

    client = _C([_post("f1", 5)], own={"own9001"})
    job = _job(runtime, client)
    spec = runtime.specs[0]
    await _run(job, spec)
    await _run(job, spec)
    assert len(calls) == 1


# ---------------- ответ ровно в limit ----------------

async def test_limit_sized_response_reads_rest_of_window_with_until(runtime):
    posts = [_post(f"p{i}", 10 + i) for i in range(5)]
    client = _Client(posts, limit=2, own={"own9001"})
    job = _job(runtime, client)
    spec = runtime.specs[0]
    await _run(job, spec)
    assert len(client.calls) == 3
    _, until1 = client.calls[1]
    assert until1 == int(posts[1].timestamp.timestamp())    # until = самая старая из первой страницы
    c = _counters(runtime.repo)
    assert c[cov.C_AT_LIMIT] == 1 and c[cov.C_SPLITS] == 2 and cov.C_TRUNCATED not in c
    assert c[cov.C_OK] == 1
    state = runtime.repo.query_states()[spec.key]
    assert state.results == 5


async def test_window_still_full_after_max_splits_is_marked_truncated(runtime):
    posts = [_post(f"p{i}", 10 + i) for i in range(40)]
    client = _Client(posts, limit=2, own={"own9001"})
    await _run(_job(runtime, client), runtime.specs[0])
    splits = runtime.cfg.api.max_window_splits
    assert len(client.calls) == 1 + splits
    c = _counters(runtime.repo)
    assert c[cov.C_TRUNCATED] == 1 and c[cov.C_SPLITS] == splits
    period = cov.coverage(runtime.repo, date(2026, 12, 20), date(2026, 12, 20), per_day=1, now=NOW)
    assert not period.complete   # обрезанное окно — не «полное наблюдение»


async def test_api_ignoring_until_does_not_loop(runtime):
    client = _Client([_post("p1", 10), _post("p2", 11)], limit=2, own={"own9001"}, ignore_until=True)
    await _run(_job(runtime, client), runtime.specs[0])
    assert len(client.calls) == 2      # один дозапрос, новых публикаций нет — стоп
    assert _counters(runtime.repo)[cov.C_TRUNCATED] == 1


# ---------------- ошибки и пропуски ----------------

async def test_429_counts_missed_slot_not_success(runtime):
    notifier = LogNotifier()
    job = _job(runtime, _Client(exc=ThreadsRateLimited("x", retry_after=600, status=429)), notifier=notifier)
    await _run(job)
    c = _counters(runtime.repo)
    assert c[cov.C_MISSED_RATE_LIMIT] == 1 and cov.C_OK not in c
    assert cov.last_success(runtime.repo) is None
    assert runtime.planner.paused_until() >= NOW + timedelta(seconds=600)


async def test_revoked_permission_resets_rights_and_blocks_market(runtime):
    client = _Client([_post("f1", 5)], own={"own9001"})
    job = _job(runtime, client)
    await _run(job, runtime.specs[0])
    assert cov.rights(runtime.repo, NOW) == cov.RIGHTS_PUBLIC
    client.exc = ThreadsPermissionMissing("x", status=403)
    later = NOW + timedelta(minutes=30)
    job2 = _job(runtime, client, now=later)
    await _run(job2, runtime.specs[1], now=later)
    assert runtime.repo.get_state(STATE_STOP_REASON) == "permission_missing"
    assert cov.rights(runtime.repo, later) == cov.RIGHTS_UNKNOWN
    mode = cov.source_mode(demo=False, token="ok", stopped_reason="permission_missing",
                           access=cov.rights(runtime.repo, later), period=None)
    assert mode == cov.MODE_NO_ACCESS
    assert _counters(runtime.repo)[cov.C_FAILED] == 1


async def test_transient_error_does_not_advance_since(runtime):
    client = _Client([_post("f1", 5)], own={"own9001"})
    spec = runtime.specs[0]
    await _run(_job(runtime, client), spec)
    since_before = runtime.planner.since_for(spec)
    assert since_before is not None
    client.exc = ThreadsTransientError("x", status=503)
    later = NOW + timedelta(minutes=30)
    await _run(_job(runtime, client, now=later), spec, now=later)
    assert runtime.planner.since_for(spec) == since_before
    c = _counters(runtime.repo)
    assert c[cov.C_FAILED] == 1 and c[cov.C_MISSED_ERROR] == 1 and c[cov.C_OK] == 1


async def test_overlapping_windows_count_post_once(runtime):
    post = _post("f1", 5)
    client = _Client([post], own={"own9001"})
    await _run(_job(runtime, client), runtime.specs[0])
    later = NOW + timedelta(minutes=30)
    # тот же пост в следующем окне (since с перекрытием) и в другом запросе
    await _run(_job(runtime, client, now=later), runtime.specs[0], now=later)
    await _run(_job(runtime, client, now=later), runtime.specs[1], now=later)
    period = resolve_period("today", today_local(runtime.repo, later))
    assert summarize(runtime.repo, "medicine_tbilisi", period).demand_total == 1


async def test_two_posts_with_same_text_are_two_requests(runtime):
    """Дедупликация — по id публикации (HMAC), не по тексту."""
    client = _Client([_post("f1", 5), _post("f2", 6)], own={"own9001"})
    await _run(_job(runtime, client), runtime.specs[0])
    period = resolve_period("today", today_local(runtime.repo, NOW))
    assert summarize(runtime.repo, "medicine_tbilisi", period).demand_total == 2


async def test_empty_response_is_successful_check(runtime):
    await _run(_job(runtime, _Client([], own={"own9001"})), runtime.specs[0])
    c = _counters(runtime.repo)
    assert c[cov.C_OK] == 1 and c[cov.C_EMPTY] == 1
    assert cov.last_success(runtime.repo) == NOW


async def test_state_survives_restart(runtime, cfg, tmp_path):
    client = _Client([_post("f1", 5)], own={"own9001"})
    job = _job(runtime, client)
    await _run(job, runtime.specs[0])
    assert job.access.has_own_ids
    runtime.repo.close()
    rt2 = Runtime(cfg, db_path=tmp_path / "threads.db")
    try:
        assert cov.rights(rt2.repo, NOW) == cov.RIGHTS_PUBLIC
        assert cov.last_success(rt2.repo) == NOW
        assert _counters(rt2.repo)[cov.C_OK] == 1
        rt2.tokens = runtime.tokens
        job2 = ThreadsCollectorJob(rt2.cfg, rt2.repo, rt2.planner, rt2.specs, rt2.processors, client,
                                   rt2.tokens, LogNotifier(), clock=lambda: NOW)
        assert not job2.access.has_own_ids     # свои id — только в памяти процесса
    finally:
        rt2.repo.close()
        runtime.repo = ThreadsRepository(tmp_path / "threads.db", timezone_name=cfg.timezone)


async def test_budget_exhausted_stops_queries(runtime):
    budget = runtime.cfg.api.budget
    for i in range(budget.usable):
        runtime.repo.log_api_call(NOW - timedelta(minutes=30) + timedelta(seconds=i % 60), "q", 200, 1)
    job = _job(runtime, _Client([_post("f1", 5)], own={"own9001"}))
    assert not await job.should_run(NOW + timedelta(minutes=10))


# ---------------- API-клиент ----------------

def _api(handler, cfg):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def no_sleep(_):
        return None

    return ThreadsApiClient(http, cfg.api, lambda: "TESTTOKEN-abcdef123456", sleep=no_sleep), http


async def test_api_client_passes_until_and_flags_full_page(cfg):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        data = [{"id": str(i), "text": "t", "timestamp": "2026-12-20T09:00:00+0000"} for i in range(5)]
        return httpx.Response(200, json={"data": data})

    client, http = _api(handler, cfg)
    result = await client.keyword_search("оземпик", since=1_700_000_000, until=1_766_000_000, limit=5)
    await http.aclose()
    assert seen[0]["until"] == "1766000000" and seen[0]["limit"] == "5"
    assert result.at_limit and result.limit == 5


async def test_api_client_own_post_ids_requests_only_id(cfg):
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"data": [{"id": "111"}, {"id": "222"}]})

    client, http = _api(handler, cfg)
    ids = await client.own_post_ids()
    await http.aclose()
    assert ids == {"111", "222"}
    path, params = seen[0]
    assert path.endswith("/me/threads") and params["fields"] == "id"


# ---------------- ежедневный отчёт ----------------

def _one_text(sent):
    """Отчёт уходит каждому получателю daily_report один раз, текст одинаковый."""
    recipients = [r for r, _ in sent]
    assert recipients and len(recipients) == len(set(recipients)), recipients
    assert len({t for _, t in sent}) == 1
    return sent[0][1]


def _report_job(runtime, at):
    return ThreadsDailyReportJob(runtime.cfg, runtime.repo, LogNotifier(), clock=lambda: at,
                                 token_store=runtime.tokens, specs=runtime.specs)


def _at_0900():
    tz = ZoneTbilisi()
    return datetime(2026, 12, 20, 9, 0, tzinfo=tz).astimezone(timezone.utc)


def ZoneTbilisi():
    from zoneinfo import ZoneInfo
    return ZoneInfo("Asia/Tbilisi")


def _grant(runtime, at, *, ok_yesterday):
    runtime.tokens.save(TokenRecord("TESTTOKEN-1234567890", at - timedelta(days=1), at + timedelta(days=50)))
    runtime.repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_PUBLIC)
    runtime.repo.set_state(cov.STATE_PUBLIC_SEEN_AT, format_time(at - timedelta(hours=2)))
    runtime.repo.set_state(cov.STATE_OBSERVATION_START, format_time(at - timedelta(days=5)))
    runtime.repo.set_state(cov.STATE_LAST_SUCCESS, format_time(at - timedelta(minutes=5)))
    for d in ("2026-12-18", "2026-12-19"):
        if ok_yesterday or d == "2026-12-18":
            runtime.repo.incr(d, "", cov.C_OK, _per_day(runtime))


async def test_daily_report_blocked_without_confirmed_access(runtime):
    at = _at_0900()
    job = _report_job(runtime, at)
    assert await job.should_run(at)
    await job.run()
    text = _one_text(job._notifier.sent)
    assert "⛔ нет доступа" in text and "Всего запросов" not in text
    assert texts.NOTHING_FOUND not in text


async def test_daily_report_nothing_found_only_after_successful_checks(runtime):
    at = _at_0900()
    _grant(runtime, at, ok_yesterday=True)
    job = _report_job(runtime, at)
    assert await job.should_run(at)
    await job.run()
    text = _one_text(job._notifier.sent)
    assert "🟢 публичный поиск подтверждён" in text
    assert "Всего запросов — 0" in text and texts.NOTHING_FOUND in text


async def test_daily_report_gap_is_not_zero_demand(runtime):
    at = _at_0900()
    _grant(runtime, at, ok_yesterday=False)     # вчера ни одной успешной проверки
    job = _report_job(runtime, at)
    assert await job.should_run(at)
    await job.run()
    text = _one_text(job._notifier.sent)
    assert texts.NO_CHECKS in text and texts.NOTHING_FOUND not in text
    assert "Всего запросов" not in text


async def test_daily_report_once_per_day_across_restart(runtime):
    at = _at_0900()
    _grant(runtime, at, ok_yesterday=True)
    job = _report_job(runtime, at)
    assert await job.should_run(at)
    await job.run()
    again = _report_job(runtime, at + timedelta(hours=2))   # «перезапуск» — новый объект задачи
    assert not await again.should_run(at + timedelta(hours=2))
    _one_text(job._notifier.sent)  # по одному сообщению каждому получателю


def test_blocked_text_has_no_market_numbers():
    status = cov.SourceStatus(mode=cov.MODE_OWN_ONLY, rights=cov.RIGHTS_OWN, token="ok", stopped_reason=None,
                              paused_until=None, last_success_at=NOW)
    text = texts.market_blocked_text("T", status, ZoneTbilisi(), heading="📋 Статистика — 7 дней")
    assert text.splitlines()[:3] == ["T", "📋 Статистика — 7 дней", "📡 Источник: 🟡 только свои посты"]
    assert "20.12.2026 14:00" in text


# ---------------- сопоставимость и пометки по дням ----------------

def test_partial_day_not_compared_with_full_day():
    today = cov.Coverage(date(2026, 12, 20), date(2026, 12, 20), planned=50, ok=50)
    yesterday = cov.Coverage(date(2026, 12, 19), date(2026, 12, 19), planned=100, ok=100)
    assert today.complete and yesterday.complete
    assert not cov.comparable(today, yesterday)
    assert "период ещё идёт" in cov.not_comparable_reason(today, yesterday)
    assert "не было" in cov.not_comparable_reason(today, replace(yesterday, planned=0, ok=0))


def test_trend_marks_gaps_instead_of_zero():
    rows = [{"day": "2026-12-18", "total": 5}, {"day": "2026-12-19", "total": 0}, {"day": "2026-12-20", "total": 2}]
    by_day = {"2026-12-18": (100, 100), "2026-12-19": (0, 100), "2026-12-20": (40, 100)}
    text = texts.format_trend("T", rows, "3 дня", coverage=by_day)
    lines = text.splitlines()
    assert any(l.startswith("19.12") and "проверок не было" in l and " 0 " not in l for l in lines)
    assert any(l.startswith("20.12") and "⚠️ 40% проверок" in l for l in lines)
    assert any(l.startswith("18.12") and "⚠️" not in l for l in lines)
    assert texts.TREND_GAPS_NOTE in text


def test_coverage_by_day_matches_counters(tmp_path):
    repo = ThreadsRepository(tmp_path / "t.db", timezone_name="Asia/Tbilisi")
    cov.mark_observation_started(repo, datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc))  # 00:00 Тбилиси 19.12
    repo.incr("2026-12-19", "", cov.C_OK, 20)
    by_day = cov.coverage_by_day(repo, date(2026, 12, 18), date(2026, 12, 20), per_day=24, now=NOW)
    assert by_day == {"2026-12-18": (0, 0), "2026-12-19": (20, 24), "2026-12-20": (0, 14)}
    repo.close()


# ---------------- демо-режим ----------------

def _demo_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("threads_demo", PROJECT_ROOT / "scripts" / "threads_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_demo_seed_is_idempotent_and_isolated(tmp_path):
    demo = _demo_module()
    db = tmp_path / "demo" / "demo.db"
    cfg = demo.demo_config(db)
    assert cfg.ai.enabled is False
    assert all(d.daily_report_recipients == (demo.DEMO_RECIPIENT,) for d in cfg.directions)
    assert cfg.api.token.file == db.parent / "no_token.json"
    repo = demo.open_demo_repo(cfg, db, reset=True)
    try:
        days, posts = await demo.seed(cfg, repo, demo.DEFAULT_NOW)
        assert days == demo.DAYS and posts > 100
        period = resolve_period("30d", today_local(repo, demo.DEFAULT_NOW))
        first = summarize(repo, demo.DIRECTION, period)
        counters = repo.counters("", period.start.isoformat(), period.end.isoformat())
        again = await demo.seed(cfg, repo, demo.DEFAULT_NOW)
        assert again == (0, 0)
        second = summarize(repo, demo.DIRECTION, period)
        assert second.demand_total == first.demand_total and second.processed == first.processed
        assert repo.counters("", period.start.isoformat(), period.end.isoformat()) == counters
        assert cov.is_demo(repo)
        status = cov.source_mode(demo=True, token="none", stopped_reason=None, access=cov.rights(repo, demo.DEFAULT_NOW),
                                 period=None)
        assert status == cov.MODE_DEMO
    finally:
        repo.close()


def test_demo_refuses_production_or_foreign_db(tmp_path):
    demo = _demo_module()
    cfg = demo.demo_config(tmp_path / "x" / "demo.db")
    prod = cfg.resolve(cfg.storage.db_file)
    with pytest.raises(SystemExit):
        demo.open_demo_repo(cfg, prod, reset=False)
    foreign = tmp_path / "real.db"
    ThreadsRepository(foreign, timezone_name=cfg.timezone).close()   # существующая БД без demo_mode
    with pytest.raises(SystemExit):
        demo.open_demo_repo(cfg, foreign, reset=False)


# ---------------- OAuth ----------------

def test_oauth_denied_redirect_gives_clear_error(tmp_path):
    from reader.threads_monitor.oauth_cli import SCOPES, build_auth_url, read_code
    f = tmp_path / "redirect.txt"
    f.write_text("https://example.org/cb?error=access_denied&error_reason=user_denied"
                 "&error_description=The+user+denied+your+request&state=abc#_", encoding="utf-8")
    with pytest.raises(SystemExit, match="access_denied"):
        read_code(f, expected_state="abc")
    f.write_text("https://example.org/cb?code=AQB123&state=abc#_", encoding="utf-8")
    assert read_code(f, expected_state="abc") == "AQB123"
    assert SCOPES == ("threads_basic", "threads_keyword_search")       # минимальный набор
    url = build_auth_url("THREADS_APP_ID_X", "https://example.org/cb", "abc")
    assert url.startswith("https://threads.com/oauth/authorize?") and "scope=threads_basic%2Cthreads_keyword_search" in url


def test_api_host_matches_current_docs(cfg):
    assert cfg.api.base_url == "https://graph.threads.com"
