"""Threads-монитор: конвейер без сети — хранение без персональных данных,
дедупликация, клиент API (httpx.MockTransport), планировщик бюджета,
задачи (сбор, токен, ежедневный отчёт), периоды, Excel, форма заявки."""

import io
import json
import logging
import re
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
import pytest

from reader.threads_monitor import intake
from reader.threads_monitor.anonymize import contains_identifiers
from reader.threads_monitor.api_client import (
    ThreadsApiClient,
    ThreadsApiError,
    ThreadsPermissionMissing,
    ThreadsRateLimited,
    ThreadsTokenInvalid,
    ThreadsTransientError,
    parse_retry_after,
)
from reader.threads_monitor.config import ThreadsConfigError, load_threads_config
from reader.threads_monitor.dedup import hamming, post_fingerprint, simhash
from reader.threads_monitor.evaluation import load_cases
from reader.threads_monitor.excel_export import build_demand_workbook
from reader.threads_monitor.jobs import (
    STATE_STOP_REASON,
    ThreadsCollectorJob,
    ThreadsDailyReportJob,
    ThreadsTokenJob,
)
from reader.threads_monitor.main import Runtime
from reader.threads_monitor.notifier import LogNotifier
from reader.threads_monitor.planner import QuerySpec
from reader.threads_monitor.processor import ThreadsPost
from reader.threads_monitor.stats import parse_custom_period, resolve_period, summarize, trend
from reader.threads_monitor.token_store import TokenRecord, TokenStore

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "threads"
CONFIG = PROJECT_ROOT / "config" / "threads_directions.yaml"
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)  # 14:00 Тбилиси


@pytest.fixture
def cfg():
    return load_threads_config(CONFIG, root=PROJECT_ROOT)


@pytest.fixture
def runtime(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv(cfg.storage.dedup_salt_env_var, "test-salt")
    monkeypatch.delenv(cfg.api.token.env_var, raising=False)
    rt = Runtime(cfg, db_path=tmp_path / "threads.db")
    # токен — только во временной папке теста, не data/threads/token.json
    rt.tokens = TokenStore(tmp_path / "token.json", env_var="THREADS_TEST_TOKEN_UNSET")
    yield rt
    rt.repo.close()


def _posts(name="medicine_dev.jsonl"):
    posts = []
    for i, case in enumerate(load_cases(FIXTURES / name)):
        posts.append(ThreadsPost(id=f"1790{i:06d}", text=case.text, timestamp=NOW - timedelta(minutes=i)))
    return posts


_STRUCTURAL = re.compile(r"^(\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2})?|[0-9a-f]{12,64})$")


def _db_text_values(repo):
    """Каждое текстовое значение каждой таблицы, кроме дат и хешей."""
    conn = repo._conn
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        for row in conn.execute(f"SELECT * FROM {table}"):
            for value in row:
                if isinstance(value, str) and not _STRUCTURAL.match(value):
                    yield table, value


async def _ingest(runtime, posts, now=NOW):
    return await runtime.processors["medicine_tbilisi"].process(posts, query_key="q1", now=now)


# ---------------- конфигурация ----------------

@pytest.mark.parametrize("field", ["username", "permalink", "owner", "shortcode"])
def test_config_forbids_author_and_link_fields(tmp_path, field):
    raw = CONFIG.read_text(encoding="utf-8")
    original = "fields: [id, text, timestamp, media_type]"
    assert original in raw
    bad = tmp_path / "threads.yaml"
    bad.write_text(raw.replace(original, f"fields: [id, text, timestamp, media_type, {field}]"), encoding="utf-8")
    with pytest.raises(ThreadsConfigError):
        load_threads_config(bad, root=PROJECT_ROOT)


def test_only_medicine_enabled_by_default(cfg):
    assert [d.id for d in cfg.enabled_directions()] == ["medicine_tbilisi"]
    assert len(cfg.directions) == 7
    assert cfg.ai.enabled is False


# ---------------- приватность хранения и логов ----------------

async def test_storage_keeps_no_texts_authors_links_or_contacts(runtime, caplog):
    posts = _posts() + _posts("medicine_holdout2.jsonl")
    posts.append(ThreadsPost(
        id="999", timestamp=NOW,
        text="Меня зовут Анна, ищу оземпик в Тбилиси, пишите @anna_tbs +995 555 12 34 56 anna@example.com https://threads.net/@anna",
    ))
    with caplog.at_level(logging.DEBUG):
        stats = await _ingest(runtime, posts)
    assert stats.processed > 100

    for table, value in _db_text_values(runtime.repo):
        assert not contains_identifiers(value), (table, value)
    dump = runtime.repo.dump_all_text()
    for forbidden in ("anna", "Анна", "@", "https://", "threads.net", "555 12"):
        assert forbidden not in dump
    # ни одного фрагмента текста публикаций длиннее 25 символов
    for post in posts:
        text = post.text.strip()
        for start in range(0, max(1, len(text) - 25), 25):
            fragment = text[start:start + 25]
            if len(fragment) == 25:
                assert fragment not in dump
    # и исходные id публикаций не хранятся (только HMAC)
    assert "1790000001" not in dump

    for table, cols in runtime.repo.table_columns().items():
        for col in cols:
            assert col not in {"username", "author", "permalink", "url", "user_id", "owner", "post_id"}
            if col == "text":  # текст поискового запроса из конфига, не публикации
                assert table == "thr_query_state"

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "оземпик в Тбилиси, пишите" not in log_text
    assert "@anna_tbs" not in log_text
    for post in posts[:50]:
        assert post.text[:30] not in log_text


async def test_dedup_exact_and_near_duplicates(runtime):
    base = ThreadsPost(id="1", text="Где в Тбилиси купить оземпик? Все аптеки обзвонила, нигде нет", timestamp=NOW)
    repost = ThreadsPost(id="2", text="Где в Тбилиси купить оземпик?? Все аптеки обзвонила, нигде нет!", timestamp=NOW)
    stats = await _ingest(runtime, [base, base, repost])
    assert stats.received == 3
    assert stats.duplicates == 2
    assert stats.processed == 1


def test_fingerprint_and_simhash():
    assert post_fingerprint(b"a", "123") != post_fingerprint(b"b", "123")
    assert len(post_fingerprint(b"a", "123")) == 32
    a = simhash("Где в Тбилиси купить оземпик? Все аптеки обзвонила")
    b = simhash("Где в Тбилиси купить оземпик?? Все аптеки обзвонила 🙏")
    c = simhash("Продаю диван, самовывоз, Ваке")
    assert hamming(a, b) <= 3 < hamming(a, c)


async def test_stats_one_request_many_mentions(runtime):
    await _ingest(runtime, [ThreadsPost(id="m1", text="Ищу в Тбилиси Оземпик или Мунджаро, где есть?", timestamp=NOW)])
    period = resolve_period("today", NOW.astimezone(runtime.repo.tz).date())
    s = summarize(runtime.repo, "medicine_tbilisi", period)
    assert s.demand_total == 1
    assert s.products["Оземпик"] == 1 and s.products["Мунджаро"] == 1
    assert s.product_share("Оземпик") == 1.0


async def test_only_confirmed_tbilisi_in_main_stats(runtime):
    await _ingest(runtime, [
        ThreadsPost(id="g1", text="Где в Тбилиси купить оземпик?", timestamp=NOW),
        ThreadsPost(id="g2", text="Где в Грузии купить оземпик?", timestamp=NOW),
        ThreadsPost(id="g3", text="Где в Батуми купить оземпик?", timestamp=NOW),
        ThreadsPost(id="g4", text="Где купить мунджаро?", timestamp=NOW),
    ])
    period = resolve_period("today", NOW.astimezone(runtime.repo.tz).date())
    s = summarize(runtime.repo, "medicine_tbilisi", period)
    assert s.demand_total == 1
    assert s.demand_possible_geo == 1
    assert s.demand_other_city == 1
    assert s.demand_unknown_geo == 1


# ---------------- клиент API ----------------

def _client(handler, cfg, token="TESTTOKEN-abcdef123456"):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ThreadsApiClient(http, cfg.api, lambda: token, sleep=fake_sleep), http, sleeps


async def test_api_client_uses_bearer_and_minimal_fields(cfg):
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers.get("authorization")
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"data": [
            {"id": "1", "text": "где купить оземпик", "timestamp": "2026-12-20T09:00:00+0000", "media_type": "TEXT_POST"},
        ]})

    client, http, _ = _client(handler, cfg)
    result = await client.keyword_search("оземпик", search_type="RECENT", since=1)
    await http.aclose()
    assert seen["auth"] == "Bearer TESTTOKEN-abcdef123456"
    assert "access_token" not in seen["params"]
    assert seen["params"]["search_type"] == "RECENT"
    assert seen["params"]["fields"] == "id,text,timestamp,media_type"
    assert int(seen["params"]["since"]) >= 1688540400
    assert len(result.posts) == 1


async def test_api_client_follows_paging_cursor_up_to_limit(cfg):
    from dataclasses import replace
    cfg2 = replace(cfg, api=replace(cfg.api, max_pages_per_query=2))
    calls = []

    def handler(request: httpx.Request):
        calls.append(dict(request.url.params))
        page = {"data": [{"id": str(len(calls)), "text": "x", "timestamp": "2026-12-20T09:00:00+0000"}],
                "paging": {"cursors": {"after": f"c{len(calls)}"}}}
        return httpx.Response(200, json=page)

    client, http, _ = _client(handler, cfg2)
    result = await client.keyword_search("оземпик")
    await http.aclose()
    assert result.pages == 2 and len(calls) == 2
    assert calls[1]["after"] == "c1"


async def test_api_client_429_with_retry_after(cfg):
    client, http, _ = _client(lambda r: httpx.Response(429, headers={"Retry-After": "120"}), cfg)
    with pytest.raises(ThreadsRateLimited) as info:
        await client.keyword_search("оземпик")
    await http.aclose()
    assert info.value.retry_after == 120


@pytest.mark.parametrize(
    ("status", "code", "exc"),
    [
        (400, 4, ThreadsRateLimited),
        (400, 613, ThreadsRateLimited),
        (400, 190, ThreadsTokenInvalid),
        (401, None, ThreadsTokenInvalid),
        (403, 10, ThreadsPermissionMissing),
        (400, 100, ThreadsApiError),
    ],
)
async def test_api_client_error_mapping(cfg, status, code, exc):
    body = {"error": {"message": "secret post text here", "code": code}} if code else {}
    client, http, _ = _client(lambda r: httpx.Response(status, json=body), cfg)
    with pytest.raises(exc) as info:
        await client.keyword_search("оземпик")
    await http.aclose()
    assert "secret post text" not in str(info.value)
    assert "TESTTOKEN" not in str(info.value)


async def test_api_client_retries_5xx_then_succeeds(cfg):
    responses = [httpx.Response(503), httpx.Response(502), httpx.Response(200, json={"data": []})]
    client, http, sleeps = _client(lambda r: responses.pop(0), cfg)
    result = await client.keyword_search("оземпик")
    await http.aclose()
    assert result.posts == [] and len(sleeps) == 2


async def test_api_client_gives_up_after_retries(cfg):
    client, http, sleeps = _client(lambda r: httpx.Response(500), cfg)
    with pytest.raises(ThreadsTransientError):
        await client.keyword_search("оземпик")
    await http.aclose()
    assert len(sleeps) == cfg.api.max_retries


def test_parse_retry_after_http_date():
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Sun, 20 Dec 2026 10:05:00 GMT", now=now) == 300
    assert parse_retry_after("garbage") is None


# ---------------- планировщик ----------------

def test_planner_since_overlap_and_pause(runtime):
    spec = runtime.specs[0]
    planner = runtime.planner
    assert planner.since_for(spec) is None
    runtime.repo.record_query_run(spec.key, at=NOW, results=3, relevant=1, last_post_ts=1_766_000_000)
    assert planner.since_for(spec) == 1_766_000_000 - 60
    planner.pause(NOW + timedelta(minutes=10))
    assert planner.next_query(NOW, runtime.specs, {"medicine_tbilisi"}) is None
    assert planner.next_query(NOW + timedelta(minutes=11), runtime.specs, {"medicine_tbilisi"}) is not None


def test_planner_respects_min_gap_and_budget(runtime):
    planner = runtime.planner
    runtime.repo.log_api_call(NOW, "k", 200, 5)
    assert planner.next_query(NOW + timedelta(seconds=10), runtime.specs, {"medicine_tbilisi"}) is None
    gap = planner.min_gap_seconds()
    assert 40 <= gap <= 50  # 24 ч / (2200 × 0,85)
    usable = runtime.cfg.api.budget.usable
    for i in range(usable):
        runtime.repo.log_api_call(NOW - timedelta(hours=1, seconds=i), "k", 200, 1)
    assert planner.status(NOW).exhausted
    assert planner.next_query(NOW + timedelta(hours=1), runtime.specs, {"medicine_tbilisi"}) is None


def test_planner_skips_disabled_directions(runtime):
    assert runtime.planner.next_query(NOW, runtime.specs, set()) is None


def test_query_specs_cover_three_languages(runtime):
    langs = {s.language for s in runtime.specs}
    assert {"ru", "ka", "en"} <= langs
    assert all(s.search_type == "RECENT" for s in runtime.specs)


# ---------------- задачи ----------------

class _FakeClient:
    def __init__(self, exc=None, posts=None):
        self.exc = exc
        self.posts = posts or []
        self.calls = 0

    async def keyword_search(self, query, *, search_type="RECENT", since=None, limit=None):
        from reader.threads_monitor.api_client import SearchResult
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return SearchResult(posts=list(self.posts), pages=1, http_calls=1)


def _collector(runtime, client, notifier, now=NOW):
    return ThreadsCollectorJob(
        runtime.cfg, runtime.repo, runtime.planner, runtime.specs, runtime.processors, client,
        runtime.tokens, notifier, clock=lambda: now,
    )


async def test_collector_processes_posts_and_logs_api_usage(runtime):
    posts = [ThreadsPost(id="p1", text="Где в Тбилиси купить оземпик?", timestamp=NOW - timedelta(minutes=5))]
    job = _collector(runtime, _FakeClient(posts=posts), LogNotifier())
    assert await job.should_run(NOW)
    await job.run()
    assert job.last_stats.counted == 1
    assert runtime.repo.api_calls_since(NOW - timedelta(hours=1), nonempty_only=True) == 1


async def test_collector_429_pauses_and_alerts_once(runtime):
    notifier = LogNotifier()
    job = _collector(runtime, _FakeClient(exc=ThreadsRateLimited("x", retry_after=600, status=429)), notifier)
    assert await job.should_run(NOW)
    await job.run()
    paused = runtime.planner.paused_until()
    assert paused is not None and paused >= NOW + timedelta(seconds=600)
    assert not await job.should_run(NOW + timedelta(minutes=5))
    assert len(notifier.sent) == 1 and "лимит API" in notifier.sent[0][1]


async def test_collector_stops_on_invalid_token_and_resumes_after_new_token(runtime):
    notifier = LogNotifier()
    runtime.tokens.save(TokenRecord("OLDTOKEN-1234567890", NOW - timedelta(days=1), NOW + timedelta(days=50)))
    client = _FakeClient(exc=ThreadsTokenInvalid("x", status=401))
    job = _collector(runtime, client, notifier)
    assert await job.should_run(NOW)
    await job.run()
    assert runtime.repo.get_state(STATE_STOP_REASON) == "token_invalid"
    assert not await job.should_run(NOW + timedelta(minutes=5))
    assert any("ОСТАНОВЛЕН" in text for _, text in notifier.sent)
    # новый токен (повторная авторизация) — сбор снова пробует
    import os
    import time
    runtime.tokens.save(TokenRecord("NEWTOKEN-1234567890", NOW, NOW + timedelta(days=60)))
    future = time.time() + 5
    os.utime(runtime.tokens.path, (future, future))
    client.exc = None
    assert await job.should_run(NOW + timedelta(minutes=10))
    await job.run()
    assert any("возобновлён" in text for _, text in notifier.sent)


async def test_token_job_warns_before_expiry_without_secret(runtime):
    notifier = LogNotifier()
    runtime.tokens.save(TokenRecord("SECRETTOKEN-1234567890", NOW - timedelta(hours=2), NOW + timedelta(days=5)))
    job = ThreadsTokenJob(runtime.cfg, runtime.repo, runtime.tokens, None, notifier, clock=lambda: NOW)
    assert await job.should_run(NOW)
    await job.run()
    assert len(notifier.sent) == 1
    assert "SECRETTOKEN" not in notifier.sent[0][1]
    assert not await job.should_run(NOW + timedelta(hours=1))


async def test_daily_report_at_0900_tbilisi_once(runtime):
    tz = runtime.repo.tz
    yesterday = datetime(2026, 12, 19, 12, 0, tzinfo=tz).astimezone(timezone.utc)
    await _ingest(runtime, [ThreadsPost(id="r1", text="Где в Тбилиси купить оземпик?", timestamp=yesterday)], now=yesterday)
    notifier = LogNotifier()
    before = datetime(2026, 12, 20, 8, 59, tzinfo=tz).astimezone(timezone.utc)
    at = datetime(2026, 12, 20, 9, 0, tzinfo=tz).astimezone(timezone.utc)
    job = ThreadsDailyReportJob(runtime.cfg, runtime.repo, notifier, clock=lambda: at)
    assert not await job.should_run(before)
    assert await job.should_run(at)
    await job.run()
    assert len(notifier.sent) == 1
    recipient, text = notifier.sent[0]
    assert recipient in runtime.cfg.direction("medicine_tbilisi").daily_report_recipients
    assert "Всего запросов — 1" in text and "Оземпик — 1" in text
    assert not await job.should_run(at + timedelta(hours=3))


async def test_daily_report_skipped_when_direction_switched_off(runtime):
    runtime.repo.set_direction_override("medicine_tbilisi", False, by=1, at=NOW)
    job = ThreadsDailyReportJob(runtime.cfg, runtime.repo, LogNotifier(), clock=lambda: NOW)
    assert not await job.should_run(NOW)


# ---------------- токен ----------------

def test_token_store_bootstrap_from_env_and_describe(tmp_path, monkeypatch):
    monkeypatch.setenv("THREADS_TEST_TOKEN", "ENVTOKEN-1234567890abcd")
    monkeypatch.setenv("THREADS_TEST_EXPIRES", "2027-02-01T00:00:00+00:00")
    store = TokenStore(tmp_path / "t.json", env_var="THREADS_TEST_TOKEN", expires_env_var="THREADS_TEST_EXPIRES")
    record = store.load(NOW)
    assert record is not None and not record.expired(NOW)
    assert "ENVTOKEN" not in record.describe(NOW) and record.describe(NOW).startswith("…abcd")
    store.save(record)
    assert json.loads((tmp_path / "t.json").read_text(encoding="utf-8"))["access_token"].startswith("ENVTOKEN")


# ---------------- периоды и Excel ----------------

def test_periods():
    today = date(2026, 12, 20)
    assert resolve_period("today", today).start == today
    assert resolve_period("7d", today).days == 7
    assert resolve_period("90d", today).previous().end == today - timedelta(days=90)
    assert parse_custom_period("01.12.2026-15.12.2026") == (date(2026, 12, 1), date(2026, 12, 15))
    assert parse_custom_period("15.12.2026 01.12.2026") == (date(2026, 12, 1), date(2026, 12, 15))
    assert parse_custom_period("31.02.2026") is None
    assert parse_custom_period("вчера") is None


async def test_excel_workbook_is_valid_xlsx(runtime):
    await _ingest(runtime, _posts())
    today = NOW.astimezone(runtime.repo.tz).date()
    period = resolve_period("30d", today)
    s = summarize(runtime.repo, "medicine_tbilisi", period)
    p = summarize(runtime.repo, "medicine_tbilisi", period.previous())
    data = build_demand_workbook("💊 Медицина | Тбилиси", s, p, trend(runtime.repo, "medicine_tbilisi", period))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"} <= names
        workbook = z.read("xl/workbook.xml").decode("utf-8")
        for sheet in ("Сводка", "По дням", "Препараты", "Методика"):
            assert sheet in workbook
        products = z.read("xl/worksheets/sheet3.xml").decode("utf-8")
        assert "Оземпик" in products
        for name in z.namelist():
            if name.startswith("xl/worksheets/"):
                for cell in re.findall(r"<t[^>]*>([^<]*)</t>", z.read(name).decode("utf-8")):
                    if not re.fullmatch(r"[\d\s\-—:.]+", cell):  # даты и числа
                        assert not contains_identifiers(cell), cell


# ---------------- добровольная заявка ----------------

def test_intake_requires_consent_and_saves_minimal_data(runtime):
    flow = intake.IntakeFlow(runtime.repo, direction="medicine_tbilisi", retention_days=90)
    session, reply = flow.start()
    assert intake.CONSENT_YES in reply.buttons
    assert "согласие" in flow.handle(session, "привет", now=NOW).text.lower()
    flow.handle(session, intake.CONSENT_YES, now=NOW)
    flow.handle(session, "Оземпик 1 мг, у меня диабет", now=NOW)
    assert "Тбилиси" in flow.handle(session, "Батуми", now=NOW).text
    flow.handle(session, "Тбилиси", now=NOW)
    flow.handle(session, "@client_contact", now=NOW)
    done = flow.handle(session, intake.CONFIRM_YES, now=NOW)
    assert done.finished and done.saved_id
    saved = runtime.repo.list_intake("medicine_tbilisi")[0]
    assert "диабет" not in saved.request_text.lower()
    assert saved.consent_version == intake.CONSENT_VERSION


def test_intake_refusal_saves_nothing(runtime):
    flow = intake.IntakeFlow(runtime.repo, direction="medicine_tbilisi")
    session, _ = flow.start()
    reply = flow.handle(session, intake.CONSENT_NO, now=NOW)
    assert reply.finished
    assert runtime.repo.count_intake("medicine_tbilisi") == 0


# ---------------- OAuth-помощник ----------------

def test_oauth_auth_url_requests_only_needed_scopes():
    from urllib.parse import parse_qs, urlparse
    from reader.threads_monitor.oauth_cli import build_auth_url
    url = build_auth_url("123", "https://example.org/cb", "st")
    query = parse_qs(urlparse(url).query)
    assert query["scope"] == ["threads_basic,threads_keyword_search"]
    assert query["response_type"] == ["code"] and query["state"] == ["st"]


def test_oauth_read_code_from_redirect_url_and_state_check(tmp_path):
    from reader.threads_monitor.oauth_cli import read_code
    f = tmp_path / "code.txt"
    f.write_text("https://example.org/cb?code=AQB123abc&state=good#_", encoding="utf-8")
    assert read_code(f, expected_state="good") == "AQB123abc"
    with pytest.raises(SystemExit):
        read_code(f, expected_state="other")
    f.write_text("AQB999#_\n", encoding="utf-8")
    assert read_code(f, expected_state="good") == "AQB999"
