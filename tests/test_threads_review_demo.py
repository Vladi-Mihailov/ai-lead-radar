"""Страница проверяющего Meta (/threads/review) и публичные страницы для
App Review: код доступа, лимиты, экранирование, ничего не сохраняется,
авторизация со страницы ревьюера не сохраняет код, landing и terms."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor import meta_callbacks as mc
from reader.threads_monitor.processor import ThreadsPost
from reader.threads_monitor.review_demo import MAX_QUERY, SCOPES, ReviewDemo

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
CODE = "review-code-for-tests"


class _Search:
    def __init__(self, posts=None, exc=None):
        self.queries = []
        self.posts = posts or []
        self.exc = exc

    async def __call__(self, query):
        self.queries.append(query)
        if self.exc:
            raise self.exc
        return self.posts


def _demo(search=None, clock=None, **kw):
    return ReviewDemo(search=search or _Search(), access_code=kw.pop("code", CODE), app_id="123456",
                      redirect_uri="https://example.invalid/threads/oauth/callback",
                      clock=clock or (lambda: NOW), **kw)


def _form(code=CODE, q="Ozempic Tbilisi") -> bytes:
    return urlencode({"code": code, "q": q}).encode()


def test_page_explains_and_requests_only_two_scopes():
    status, html = _demo().page()
    assert status == 200 and "Connect Threads account" in html and "reviewer demo" in html
    link = next(part for part in html.split('"') if part.startswith("https://threads.net/oauth/authorize"))
    params = parse_qs(urlparse(link.replace("&amp;", "&")).query)
    assert params["scope"] == [",".join(SCOPES)] and params["client_id"] == ["123456"]
    assert "never posts, replies or sends" in html


async def test_search_requires_access_code_and_is_rate_limited():
    search = _Search()
    clock = {"now": NOW}
    demo = _demo(search, clock=lambda: clock["now"], per_hour=2, per_day=3)
    assert (await demo.submit(_form(code="wrong")))[0] == 403
    assert search.queries == []
    assert (await demo.submit(_form(q="x" * (MAX_QUERY + 1))))[0] == 400
    assert (await demo.submit(_form()))[0] == 200
    assert (await demo.submit(_form()))[0] == 200
    assert (await demo.submit(_form()))[0] == 429           # 2 в час
    clock["now"] = NOW + timedelta(hours=2)
    assert (await demo.submit(_form()))[0] == 200
    clock["now"] = NOW + timedelta(hours=4)
    assert (await demo.submit(_form()))[0] == 429           # 3 в сутки
    assert len(search.queries) == 3


async def test_search_disabled_without_access_code():
    search = _Search()
    demo = _demo(search, code="")
    assert not demo.search_enabled
    assert "Search is available to reviewers" in demo.page()[1]
    assert (await demo.submit(_form(code="")))[0] == 403 and search.queries == []


async def test_results_escaped_scrubbed_and_links_only_to_threads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    posts = [
        ThreadsPost(id="1", text="<script>alert(1)</script> Где купить Оземпик? +995 555 12 34 56",
                    timestamp=NOW, permalink="https://www.threads.com/@brand/post/DAbc12345"),
        ThreadsPost(id="2", text="x", timestamp=NOW, permalink="javascript:alert(1)"),
    ]
    status, html = await _demo(_Search(posts)).submit(_form())
    assert status == 200
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "555 12 34 56" not in html
    assert html.count("Open in Threads") == 1 and "javascript:alert" not in html
    assert list(tmp_path.iterdir()) == []                   # ничего не записано на диск


async def test_api_error_is_reported_without_details():
    status, html = await _demo(_Search(exc=RuntimeError("token=secret"))).submit(_form())
    assert status == 502 and "RuntimeError" in html and "secret" not in html


def test_review_state_signed_and_callback_does_not_store_reviewer_code(tmp_path):
    demo = _demo()
    state = demo.review_state()
    assert demo.is_review_state(state)
    assert not demo.is_review_state(state[:-1] + ("0" if state[-1] != "0" else "1"))
    assert not demo.is_review_state("rv.abc") and not demo.is_review_state("")
    token = tmp_path / "token.json"
    handler = mc.MetaCallbackHandler(app_secrets=[b"s"], token_file=token, deletion_log=tmp_path / "d.jsonl",
                                     status_base_url="https://example.invalid", is_review_state=demo.is_review_state)
    resp = handler.oauth_callback(urlencode({"code": "REVIEWER-CODE", "state": state}))
    assert resp.status == 200 and "connected (review)" in resp.body
    assert not (tmp_path / "oauth_code.txt").exists()
    # чужой state по-прежнему отклоняется
    assert handler.oauth_callback(urlencode({"code": "X", "state": "rv.1.2"})).status == 400


def test_landing_and_terms_pages_served(tmp_path):
    handler = mc.MetaCallbackHandler(app_secrets=[b"s"], token_file=tmp_path / "token.json",
                                     deletion_log=tmp_path / "d.jsonl", status_base_url="https://example.invalid")
    home = handler.legal_page("home")
    terms = handler.legal_page("terms")
    privacy = handler.legal_page("privacy")
    assert home.status == 200 and "/threads/privacy" in home.body and "not a pharmacy" in home.body
    assert terms.status == 200 and "prescription medicines" in terms.body
    assert "72 hours" in privacy.body and "never send private messages" in privacy.body
