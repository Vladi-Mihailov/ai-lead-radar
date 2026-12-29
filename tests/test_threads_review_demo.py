"""Страница проверяющего Meta (/threads/review): вход через Threads, поиск
токеном ВОШЕДШЕГО пользователя (только в памяти процесса), state с привязкой
к cookie, лимиты, истечение и отзыв доступа, экранирование, ничего не
сохраняется на диск; адаптеры обмена кода и поиска; полный цикл на
настоящем HTTP-сервере; публичные страницы."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor import meta_callbacks as mc
from reader.threads_monitor.config import ApiConfig
from reader.threads_monitor.processor import ThreadsPost
from reader.threads_monitor.review_demo import (MAX_QUERY, SCOPES, SESSION_COOKIE, STATE_COOKIE, Connected,
                                                ReviewDemo, TokenExpired)

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
USER_TOKEN = "USER-TOKEN-of-the-reviewer"
USER_ID = "17841400000000077"
SECRET = b"threads-app-secret-for-tests"


class _Exchange:
    def __init__(self, exc=None, user_id=USER_ID):
        self.codes = []
        self.exc = exc
        self.user_id = user_id

    async def __call__(self, code):
        self.codes.append(code)
        if self.exc:
            raise self.exc
        return Connected(USER_TOKEN, self.user_id, "reviewer_test", 3600)


class _Search:
    def __init__(self, posts=None, exc=None):
        self.calls = []
        self.posts = posts or []
        self.exc = exc

    async def __call__(self, token, query):
        self.calls.append((token, query))
        if self.exc:
            raise self.exc
        return self.posts


def _demo(exchange=None, search=None, clock=None, **kw):
    return ReviewDemo(exchange=exchange or _Exchange(), search_with=search or _Search(), app_id="123456",
                      redirect_uri="https://example.invalid/threads/oauth/callback",
                      clock=clock or (lambda: NOW), **kw)


def _jar(reply, jar=None) -> dict:
    jar = dict(jar or {})
    for name, value in reply.headers:
        if name == "Set-Cookie":
            pair, *attrs = value.split("; ")
            key, _, val = pair.partition("=")
            if "Max-Age=0" in attrs:
                jar.pop(key, None)
            else:
                jar[key] = val
    return jar


def _hdr(jar) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def _location(reply) -> str:
    return dict(reply.headers)["Location"]


async def _login(demo, code="REVIEWER-CODE"):
    start = demo.connect()
    jar = _jar(start)
    state = parse_qs(urlparse(_location(start)).query)["state"][0]
    done = await demo.callback(urlencode({"code": code, "state": state}), _hdr(jar))
    return _jar(done, jar), done


def test_page_without_session_offers_connect_and_no_search_form():
    reply = _demo().page()
    assert reply.status == 200 and "Connect Threads account" in reply.body and "reviewer demo" in reply.body
    assert 'href="/threads/review/connect"' in reply.body
    assert 'action="/threads/review"' not in reply.body                # поиска без входа нет
    assert "never posts, replies or sends" in reply.body
    assert ("Cache-Control", "no-store") in reply.headers


def test_connect_redirects_with_two_scopes_and_binds_state_to_cookie():
    demo = _demo()
    reply = demo.connect()
    assert reply.status == 302
    params = parse_qs(urlparse(_location(reply)).query)
    assert _location(reply).startswith("https://threads.net/oauth/authorize?")
    assert params["scope"] == [",".join(SCOPES)] and params["client_id"] == ["123456"]
    assert params["redirect_uri"] == ["https://example.invalid/threads/oauth/callback"]
    assert params["response_type"] == ["code"]
    state = params["state"][0]
    assert demo.is_review_state(state)
    cookie = next(v for k, v in reply.headers if k == "Set-Cookie")
    assert cookie.startswith(f"{STATE_COOKIE}={state.split('.')[1]};")
    for attr in ("Path=/threads", "HttpOnly", "SameSite=Lax", "Secure", "Max-Age=600"):
        assert attr in cookie


async def test_login_exchanges_code_and_search_uses_logged_in_users_token(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    exchange, search = _Exchange(), _Search()
    demo = _demo(exchange, search)
    jar, done = await _login(demo)
    assert exchange.codes == ["REVIEWER-CODE"]
    assert done.status == 303 and _location(done) == "/threads/review"
    assert SESSION_COOKIE in jar and STATE_COOKIE not in jar           # state-cookie погашена
    page = demo.page(_hdr(jar)).body
    assert "Connected as <b>@reviewer_test</b>" in page and 'action="/threads/review"' in page
    assert USER_TOKEN not in page and "REVIEWER-CODE" not in page
    reply = await demo.submit(urlencode({"q": "  Ozempic   Tbilisi "}).encode(), _hdr(jar))
    assert reply.status == 200
    assert search.calls == [(USER_TOKEN, "Ozempic Tbilisi")]           # токен ВОШЕДШЕГО, не бизнес-аккаунта
    assert USER_TOKEN not in reply.body
    assert list(tmp_path.iterdir()) == []                              # на диск ничего не записано


async def test_callback_rejects_missing_cookie_foreign_tampered_or_expired_state():
    clock = {"now": NOW}
    exchange = _Exchange()
    demo = _demo(exchange, clock=lambda: clock["now"])
    start = demo.connect()
    jar = _jar(start)
    state = parse_qs(urlparse(_location(start)).query)["state"][0]
    good = urlencode({"code": "C", "state": state})
    assert (await demo.callback(good, "")).status == 400                       # нет cookie
    assert (await demo.callback(good, f"{STATE_COOKIE}=other")).status == 400  # чужой браузер
    other = _demo()
    foreign = parse_qs(urlparse(_location(other.connect())).query)["state"][0]
    assert (await demo.callback(urlencode({"code": "C", "state": foreign}), _hdr(jar))).status == 400
    tampered = state[:-1] + ("0" if state[-1] != "0" else "1")
    assert (await demo.callback(urlencode({"code": "C", "state": tampered}), _hdr(jar))).status == 400
    assert (await demo.callback(urlencode({"code": "x" * 3000, "state": state}), _hdr(jar))).status == 400
    clock["now"] = NOW + timedelta(minutes=11)
    assert (await demo.callback(good, _hdr(jar))).status == 400                # state старше 10 минут
    assert exchange.codes == []
    cancelled = await demo.callback("error=access_denied&error_reason=user_denied", _hdr(jar))
    assert cancelled.status == 200 and "cancelled" in cancelled.body and demo.active_sessions == 0


async def test_exchange_failure_creates_no_session_and_hides_details():
    demo = _demo(_Exchange(exc=RuntimeError("code=SECRET-CODE")))
    jar, done = await _login(demo)
    assert done.status == 502 and "RuntimeError" in done.body and "SECRET" not in done.body
    assert SESSION_COOKIE not in jar and demo.active_sessions == 0


async def test_search_requires_session_and_is_rate_limited():
    search = _Search()
    clock = {"now": NOW}
    demo = _demo(search=search, clock=lambda: clock["now"], per_hour=2, per_day=3)
    form = urlencode({"q": "Ozempic Tbilisi"}).encode()
    assert (await demo.submit(form, "")).status == 401
    assert (await demo.submit(form, f"{SESSION_COOKIE}=guessed")).status == 401
    assert search.calls == []
    jar, _ = await _login(demo)
    assert (await demo.submit(urlencode({"q": "x" * (MAX_QUERY + 1)}).encode(), _hdr(jar))).status == 400
    assert (await demo.submit(form, _hdr(jar))).status == 200
    assert (await demo.submit(form, _hdr(jar))).status == 200
    assert (await demo.submit(form, _hdr(jar))).status == 429                 # 2 в час на сессию
    clock["now"] = NOW + timedelta(minutes=50)
    assert (await demo.submit(form, _hdr(jar))).status == 429
    jar2, _ = await _login(demo)                                            # новая сессия, но лимит процесса
    assert (await demo.submit(form, _hdr(jar2))).status == 200
    assert (await demo.submit(form, _hdr(jar2))).status == 429                # 3 в сутки на процесс
    assert len(search.calls) == 3


async def test_session_expires_and_expired_token_drops_session():
    clock = {"now": NOW}
    demo = _demo(clock=lambda: clock["now"])
    jar, _ = await _login(demo)
    clock["now"] = NOW + timedelta(minutes=56)
    assert "Connect Threads account" in demo.page(_hdr(jar)).body
    assert (await demo.submit(urlencode({"q": "a"}).encode(), _hdr(jar))).status == 401
    clock["now"] = NOW
    demo2 = _demo(search=_Search(exc=TokenExpired()))
    jar2, _ = await _login(demo2)
    reply = await demo2.submit(urlencode({"q": "a"}).encode(), _hdr(jar2))
    assert reply.status == 401 and "connect again" in reply.body
    assert SESSION_COOKIE not in _jar(reply, jar2) and demo2.active_sessions == 0


async def test_logout_forget_user_and_bounded_store():
    demo = _demo(max_sessions=2)
    jar, _ = await _login(demo)
    out = demo.logout(_hdr(jar))
    assert out.status == 303 and SESSION_COOKIE not in _jar(out, jar) and demo.active_sessions == 0
    jar, _ = await _login(demo)
    assert demo.forget_user(USER_ID) == 1 and demo.active_sessions == 0
    assert demo.forget_user("") == 0
    first, _ = await _login(demo)
    await _login(demo)
    await _login(demo)
    assert demo.active_sessions == 2
    assert "Connect Threads account" in demo.page(_hdr(first)).body           # самая старая вытеснена


async def test_results_escaped_scrubbed_and_links_only_to_threads():
    posts = [
        ThreadsPost(id="1", text="<script>alert(1)</script> Где купить Оземпик? +995 555 12 34 56",
                    timestamp=NOW, permalink="https://www.threads.com/@brand/post/DAbc12345"),
        ThreadsPost(id="2", text="x", timestamp=NOW, permalink="javascript:alert(1)"),
    ]
    demo = _demo(search=_Search(posts))
    jar, _ = await _login(demo)
    reply = await demo.submit(urlencode({"q": "Оземпик"}).encode(), _hdr(jar))
    assert reply.status == 200
    assert "<script>alert(1)</script>" not in reply.body and "&lt;script&gt;" in reply.body
    assert "555 12 34 56" not in reply.body
    assert reply.body.count("Open in Threads") == 1 and "javascript:alert" not in reply.body


async def test_api_error_is_reported_without_details():
    demo = _demo(search=_Search(exc=RuntimeError("token=secret")))
    jar, _ = await _login(demo)
    reply = await demo.submit(urlencode({"q": "a"}).encode(), _hdr(jar))
    assert reply.status == 502 and "RuntimeError" in reply.body and "secret" not in reply.body


async def test_operator_callback_never_stores_reviewer_code_and_revoke_drops_sessions(tmp_path):
    demo = _demo()
    jar, _ = await _login(demo)
    token = tmp_path / "token.json"
    token.write_text("{}", encoding="utf-8")
    (tmp_path / "token_owner").write_text("operator-id", encoding="utf-8")
    handler = mc.MetaCallbackHandler(app_secrets=[SECRET], token_file=token, deletion_log=tmp_path / "d.jsonl",
                                     status_base_url="https://example.invalid",
                                     is_review_state=demo.is_review_state, on_user_forget=demo.forget_user)
    state = parse_qs(urlparse(_location(demo.connect())).query)["state"][0]
    resp = handler.oauth_callback(urlencode({"code": "REVIEWER-CODE", "state": state}))
    assert resp.status == 400 and not (tmp_path / "oauth_code.txt").exists()
    assert handler.oauth_callback(urlencode({"code": "X", "state": "rv.1.2.3"})).status == 400
    signed = mc.sign_request({"algorithm": "HMAC-SHA256", "issued_at": 1798441200, "user_id": USER_ID}, SECRET)
    assert handler.deauthorize(urlencode({"signed_request": signed}).encode()).status == 200
    assert demo.active_sessions == 0
    assert token.exists()                         # токен оператора не тронут отзывом проверяющего


async def test_exchange_adapter_posts_code_and_reads_profile():
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/oauth/access_token":
            return httpx.Response(200, text='{"access_token": "SHORT-TOKEN", "user_id": 17841400000000077}')
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"id": USER_ID, "username": "reviewer_test"})
        return httpx.Response(404)

    exchange = mc.make_review_exchange(ApiConfig(), "123456", "app-secret", "https://h/threads/oauth/callback",
                                       transport=httpx.MockTransport(handle))
    connected = await exchange("THE-CODE")
    assert connected == Connected("SHORT-TOKEN", USER_ID, "reviewer_test", None)   # user_id без потери точности
    form = parse_qs(seen[0].content.decode())
    assert seen[0].method == "POST" and form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["THE-CODE"] and form["redirect_uri"] == ["https://h/threads/oauth/callback"]
    assert seen[1].headers["Authorization"] == "Bearer SHORT-TOKEN"
    assert seen[1].url.params["fields"] == "id,username"

    failing = mc.make_review_exchange(ApiConfig(), "1", "s", "r",
                                      transport=httpx.MockTransport(lambda r: httpx.Response(400, text="bad code")))
    try:
        await failing("X")
    except mc.ReviewAuthError as exc:
        assert "bad code" not in str(exc)
    else:
        raise AssertionError("expected ReviewAuthError")


async def test_search_adapter_uses_given_token_and_maps_expired_token():
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers["Authorization"] != f"Bearer {USER_TOKEN}":
            return httpx.Response(401, json={"error": {"code": 190}})
        return httpx.Response(200, json={"data": [{"id": "1", "text": "hello", "timestamp": "2026-12-29T07:00:00+0000",
                                                   "permalink": "https://www.threads.com/@a/post/X"}]})

    search = mc.make_review_search(ApiConfig(), transport=httpx.MockTransport(handle))
    posts = await search(USER_TOKEN, "Ozempic Tbilisi")
    assert [p.permalink for p in posts] == ["https://www.threads.com/@a/post/X"]
    params = seen[0].url.params
    assert seen[0].url.path == "/v1.0/keyword_search" and params["q"] == "Ozempic Tbilisi"
    assert "permalink" in params["fields"].split(",") and "username" not in params["fields"]
    try:
        await search("someone-else", "x")
    except TokenExpired:
        pass
    else:
        raise AssertionError("expected TokenExpired")


def test_real_server_full_login_search_logout(tmp_path):
    """Настоящий ThreadingHTTPServer: connect → callback → страница → поиск →
    HEAD → logout; cookie ходят через заголовки, как в браузере."""
    import http.client
    import socket
    import threading
    import time

    exchange, search = _Exchange(), _Search([ThreadsPost(id="1", text="hello", timestamp=NOW)])
    demo = ReviewDemo(exchange=exchange, search_with=search, app_id="123456",
                      redirect_uri="https://example.invalid/threads/oauth/callback", secure_cookies=False)
    handler = mc.MetaCallbackHandler(app_secrets=[SECRET], token_file=tmp_path / "token.json",
                                     deletion_log=tmp_path / "d.jsonl", status_base_url="http://127.0.0.1",
                                     is_review_state=demo.is_review_state, on_user_forget=demo.forget_user)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    threading.Thread(target=mc.serve, args=(handler, port), kwargs={"review": demo}, daemon=True).start()
    jar: dict = {}

    def call(method, path, body=None):
        for _ in range(50):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {"Cookie": _hdr(jar)} if jar else {}
                if body is not None:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read().decode()
                for value in resp.headers.get_all("Set-Cookie") or []:
                    key, _, rest = value.partition("=")
                    if "Max-Age=0" in rest:
                        jar.pop(key, None)
                    else:
                        jar[key] = rest.split(";", 1)[0]
                conn.close()
                return resp, data
            except ConnectionRefusedError:
                time.sleep(0.05)
        raise AssertionError("server did not start")

    resp, _ = call("GET", "/threads/review/connect")
    assert resp.status == 302 and STATE_COOKIE in jar
    state = parse_qs(urlparse(resp.getheader("Location")).query)["state"][0]
    resp, _ = call("GET", "/threads/oauth/callback?" + urlencode({"code": "REAL-FLOW-CODE", "state": state}))
    assert resp.status == 303 and resp.getheader("Location") == "/threads/review" and SESSION_COOKIE in jar
    resp, page = call("GET", "/threads/review")
    assert resp.status == 200 and "@reviewer_test" in page
    resp, page = call("POST", "/threads/review", urlencode({"q": "Ozempic"}))
    assert resp.status == 200 and "hello" in page and search.calls == [(USER_TOKEN, "Ozempic")]
    resp, body = call("HEAD", "/threads/review")
    assert resp.status == 200 and body == ""
    resp, _ = call("POST", "/threads/review/logout", "")
    assert resp.status == 303 and SESSION_COOKIE not in jar and demo.active_sessions == 0
    assert exchange.codes == ["REAL-FLOW-CODE"]
    assert not (tmp_path / "oauth_code.txt").exists() and not (tmp_path / "token.json").exists()


def test_landing_and_terms_pages_served(tmp_path):
    handler = mc.MetaCallbackHandler(app_secrets=[b"s"], token_file=tmp_path / "token.json",
                                     deletion_log=tmp_path / "d.jsonl", status_base_url="https://example.invalid")
    home = handler.legal_page("home")
    terms = handler.legal_page("terms")
    privacy = handler.legal_page("privacy")
    assert home.status == 200 and "/threads/privacy" in home.body and "not a pharmacy" in home.body
    assert terms.status == 200 and "prescription medicines" in terms.body
    assert "72 hours" in privacy.body and "never send private messages" in privacy.body
