"""Обратные вызовы Meta (Deauthorize / Data Deletion Requests) для App Review:
проверка signed_request (HMAC-SHA256, base64url), отказ при неверной
подписи/алгоритме, удаление токена, код подтверждения и страница статуса
без user_id."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor import meta_callbacks as mc

SECRET = b"threads-app-secret-for-tests"
OTHER = b"meta-app-secret-for-tests"
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
PAYLOAD = {"algorithm": "HMAC-SHA256", "expires": 1798444800, "issued_at": 1798441200, "user_id": "1784140000000001"}


def _handler(tmp_path, revoked=None, secrets=(SECRET,)):
    token = tmp_path / "token.json"
    token.write_text('{"access_token": "x", "obtained_at": "2026-12-01T00:00:00+00:00", '
                     '"expires_at": "2027-01-30T00:00:00+00:00"}', encoding="utf-8")
    return mc.MetaCallbackHandler(
        app_secrets=list(secrets), token_file=token, deletion_log=tmp_path / "deletions.jsonl",
        status_base_url="https://example.invalid/", clock=lambda: NOW,
        on_revoke=(lambda now: revoked.append(now)) if revoked is not None else None,
    ), token


def _body(signed: str) -> bytes:
    return urlencode({"signed_request": signed}).encode("ascii")


def test_parse_signed_request_matches_meta_format():
    signed = mc.sign_request(PAYLOAD, SECRET)
    sig, body = signed.split(".")
    assert "=" not in sig and "=" not in body and "+" not in signed and "/" not in signed
    assert mc.parse_signed_request(signed, [SECRET]) == PAYLOAD
    assert mc.parse_signed_request(signed, [OTHER, SECRET]) == PAYLOAD      # любой из заданных секретов
    assert mc.parse_signed_request(signed, [OTHER]) is None
    assert mc.parse_signed_request(signed, []) is None


def test_rejects_tampering_algorithm_and_garbage():
    signed = mc.sign_request(PAYLOAD, SECRET)
    sig, body = signed.split(".")
    tampered = mc.b64url_encode(json.dumps({**PAYLOAD, "user_id": "2"}).encode())
    assert mc.parse_signed_request(f"{sig}.{tampered}", [SECRET]) is None
    assert mc.parse_signed_request(mc.sign_request({**PAYLOAD, "algorithm": "none"}, SECRET), [SECRET]) is None
    for garbage in ("", "abc", ".", "!!!.###", f"{sig}"):
        assert mc.parse_signed_request(garbage, [SECRET]) is None


def test_data_deletion_deletes_token_and_returns_code(tmp_path):
    revoked = []
    handler, token = _handler(tmp_path, revoked)
    resp = handler.data_deletion(_body(mc.sign_request(PAYLOAD, SECRET)))
    assert resp.status == 200 and resp.content_type == "application/json"
    data = json.loads(resp.body)
    code = data["confirmation_code"]
    assert code.isalnum() and len(code) == 12
    assert data["url"] == f"https://example.invalid/threads/deletion-status?code={code}"
    assert not token.exists() and revoked == [NOW]
    log = (tmp_path / "deletions.jsonl").read_text(encoding="utf-8")
    assert PAYLOAD["user_id"] not in log and code in log
    page = handler.status_page(code)
    assert page.status == 200 and "completed" in page.body and code in page.body
    assert handler.status_page("NOPE").status == 404
    assert handler.status_page("<script>").status == 404


def test_invalid_signature_changes_nothing(tmp_path):
    handler, token = _handler(tmp_path)
    for resp in (handler.data_deletion(_body(mc.sign_request(PAYLOAD, OTHER))),
                 handler.deauthorize(_body(mc.sign_request(PAYLOAD, OTHER))),
                 handler.deauthorize(b"signed_request=a&signed_request=b"),
                 handler.deauthorize(b"x" * (mc.MAX_BODY_BYTES + 1))):
        assert resp.status == 400
    assert token.exists() and not (tmp_path / "deletions.jsonl").exists()


def test_deauthorize_deletes_token(tmp_path):
    revoked = []
    handler, token = _handler(tmp_path, revoked)
    resp = handler.deauthorize(_body(mc.sign_request(PAYLOAD, SECRET)))
    assert resp.status == 200 and json.loads(resp.body) == {"ok": True}
    assert not token.exists() and revoked == [NOW]
    # Повтор после удаления — тоже 200 (Meta может повторять вызов).
    assert handler.deauthorize(_body(mc.sign_request(PAYLOAD, SECRET))).status == 200


def test_secrets_only_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("THREADS_APP_SECRET", SECRET.decode())
    monkeypatch.delenv("META_APP_SECRET", raising=False)
    monkeypatch.setenv("THREADS_CALLBACK_BASE_URL", "https://example.invalid")
    handler = mc.handler_from_env(tmp_path)
    resp = handler.data_deletion(_body(mc.sign_request(PAYLOAD, SECRET)))
    assert resp.status == 200 and json.loads(resp.body)["url"].startswith("https://example.invalid/threads/")
    source = (PROJECT_ROOT / "reader" / "threads_monitor" / "meta_callbacks.py").read_text(encoding="utf-8")
    assert "print(" not in source


def test_legal_pages_served_with_base_url(tmp_path):
    handler, _ = _handler(tmp_path)
    privacy = handler.legal_page("privacy")
    assert privacy.status == 200 and privacy.content_type.startswith("text/html")
    assert "Privacy Policy" in privacy.body and "data-deletion-instructions" in privacy.body
    # Честность политики: тексты/авторы не хранятся, внешнего AI нет, продажи нет.
    for phrase in ("Text is never stored", "no external AI service", "do not sell"):
        assert phrase in privacy.body
    deletion = handler.legal_page("data-deletion-instructions")
    assert deletion.status == 200 and "Website permissions" in deletion.body
    assert "https://example.invalid/threads/deletion-status" in deletion.body and "[BASE_URL]" not in deletion.body
    for bad in ("../../.env", "token", "", "privacy.html"):
        assert handler.legal_page(bad).status == 404


_PAGES = ("home", "privacy", "terms", "data-deletion-instructions")


def _legal_handler(tmp_path, details=None):
    return mc.MetaCallbackHandler(
        app_secrets=[SECRET], token_file=tmp_path / "token.json", deletion_log=tmp_path / "d.jsonl",
        status_base_url="https://example.invalid", legal=details,
    )


def test_legal_pages_without_details_show_no_placeholders_and_no_invented_data(tmp_path):
    handler = _legal_handler(tmp_path)
    for name in _PAGES:
        body = handler.legal_page(name).body
        assert "[" not in body and "{{" not in body and "<!--" not in body, name
        assert "DRAFT" not in body and "e.g." not in body, name
        assert "@" not in body and "mailto" not in body, name        # нет вымышленной почты
    for name in ("home", "privacy", "terms"):
        assert "are being finalised" in handler.legal_page(name).body, name
    privacy = handler.legal_page("privacy").body
    assert "Last updated: 29 December 2026" in privacy and "Germany (EU)" in privacy
    assert "operated by" not in privacy and "Option 3" not in handler.legal_page("data-deletion-instructions").body


def test_legal_pages_with_details_render_escaped_values(tmp_path):
    details = mc.LegalDetails(operator="IP <b>Test</b>", address="Street 1, Tbilisi", email="team@example.org")
    handler = _legal_handler(tmp_path, details)
    privacy = handler.legal_page("privacy").body
    assert "operated by <b>IP &lt;b&gt;Test&lt;/b&gt;</b>, Street 1, Tbilisi." in privacy
    assert "Operator: IP &lt;b&gt;Test&lt;/b&gt;" in privacy and "E-mail: team@example.org" in privacy
    assert "or by e-mail to <b>team@example.org</b>" in privacy
    for name in _PAGES:
        body = handler.legal_page(name).body
        assert "are being finalised" not in body and "{{" not in body and "<!--" not in body, name
    assert "Option 3" in handler.legal_page("data-deletion-instructions").body
    assert "Contact: <b>team@example.org</b>" in handler.legal_page("home").body
    partial = _legal_handler(tmp_path, mc.LegalDetails(email="team@example.org")).legal_page("terms").body
    assert "are being finalised" in partial and "Questions: <b>team@example.org</b>" in partial
    # Без адреса (владелец не публикует домашний адрес): название и e-mail есть,
    # примечания нет, адреса и пустых запятых нет.
    no_address = _legal_handler(tmp_path, mc.LegalDetails(operator="IP Test", email="team@example.org"))
    for name in _PAGES:
        body = no_address.legal_page(name).body
        assert "are being finalised" not in body and "Address:" not in body and "{{" not in body, name
    assert "operated by <b>IP Test</b>." in no_address.legal_page("privacy").body
    assert "operated by <b>IP Test</b>. It is used only by" in no_address.legal_page("terms").body.replace("\n", " ")
    # Название на точку («IP Mihailov V.M.») не даёт двойной точки в конце предложения.
    dotted = _legal_handler(tmp_path, mc.LegalDetails(operator="IP Test V.M.", email="team@example.org"))
    for name in _PAGES:
        assert ".</b>." not in dotted.legal_page(name).body, name
    assert "operated by <b>IP Test V.M.</b> It is used only by" in dotted.legal_page("terms").body.replace("\n", " ")
    assert "Operator: IP Test V.M.</li>" in dotted.legal_page("privacy").body


def test_legal_pages_describe_telegram_delivery_and_service_providers(tmp_path):
    """Фактическая механика: задачи операторам идут через Telegram (без текстов,
    имён и препаратов), сервер у Hetzner — это обязано быть на страницах."""
    handler = _legal_handler(tmp_path)
    privacy = handler.legal_page("privacy").body.replace("\n", " ")
    for phrase in ("private internal tool in <b>Telegram</b>", "shown only to the one staff member who takes the task",
                   "Task messages contain no post texts or medicine names",
                   "like every Threads link, contains the author's public username",
                   "The author ID is used only to recognise our own posts", "<b>Hetzner Online GmbH</b>",
                   "<b>Telegram</b> transmits our internal staff notifications"):
        assert phrase in privacy, phrase
    assert "private Telegram tool" in handler.legal_page("home").body.replace("\n", " ")
    assert "private Telegram tool" in handler.legal_page("terms").body.replace("\n", " ")
    # ссылка на пост (в ней username) хранится в режиме оператора — страницы не должны это отрицать
    deletion = handler.legal_page("data-deletion-instructions").body.replace("\n", " ")
    assert "usernames, profiles or links" not in deletion
    assert "kept only while a staff task is open, for at most 72 hours" in deletion
    assert "kept only while a staff task is open" in handler.legal_page("home").body.replace("\n", " ")


def test_static_routes_are_side_effect_free_and_skip_oauth(tmp_path):
    handler = _legal_handler(tmp_path)
    for path in ("/threads", "/threads/", "/", "/threads/privacy", "/threads/terms",
                 "/threads/data-deletion-instructions", "/threads/privacy?x=1"):
        assert mc.static_get(handler, path).status == 200, path
    assert mc.static_get(handler, "/threads/deletion-status?code=NOPE").status == 404
    for path in ("/threads/oauth/callback?code=a&state=b", "/threads/data-deletion", "/threads/x", "/etc/passwd"):
        assert mc.static_get(handler, path) is None, path
    assert not (tmp_path / "oauth_code.txt").exists()


def test_server_answers_head_like_get_without_body(tmp_path):
    """Кабинет Meta проверяет адреса запросом HEAD: 200 и тот же
    Content-Length, что у GET; на redirect OAuth HEAD ничего не пишет."""
    import http.client
    import socket
    import threading

    handler = _legal_handler(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    threading.Thread(target=mc.serve, args=(handler, port), daemon=True).start()

    def call(method, path):
        for _ in range(50):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(method, path)
                resp = conn.getresponse()
                data = resp.read()
                conn.close()
                return resp.status, resp.getheader("Content-Length"), data
            except ConnectionRefusedError:
                import time
                time.sleep(0.05)
        raise AssertionError("server did not start")

    for path in ("/threads/privacy", "/threads/terms", "/threads/data-deletion-instructions", "/threads"):
        get_status, get_len, get_body = call("GET", path)
        head_status, head_len, head_body = call("HEAD", path)
        assert get_status == head_status == 200, path
        assert head_len == get_len == str(len(get_body)) and head_body == b"", path
    assert call("HEAD", "/threads/oauth/callback?code=abc&state=x")[0] == 404
    assert call("HEAD", "/nope")[0] == 404
    assert not (tmp_path / "oauth_code.txt").exists()


def test_legal_details_only_from_environment(monkeypatch):
    for name in ("OPERATOR", "ADDRESS", "EMAIL"):
        monkeypatch.delenv(f"THREADS_LEGAL_{name}", raising=False)
    assert mc.LegalDetails.from_env() == mc.LegalDetails() and not mc.LegalDetails().complete
    monkeypatch.setenv("THREADS_LEGAL_OPERATOR", "  Op  ")
    monkeypatch.setenv("THREADS_LEGAL_ADDRESS", "Addr")
    monkeypatch.setenv("THREADS_LEGAL_EMAIL", "a@example.org")
    assert mc.LegalDetails.from_env() == mc.LegalDetails("Op", "Addr", "a@example.org")
    assert mc.LegalDetails.from_env().complete


def test_oauth_callback_requires_matching_state(tmp_path):
    handler, token = _handler(tmp_path)
    state_file = token.parent / "oauth_state"
    code_file = token.parent / "oauth_code.txt"
    # Без выданного auth-url state код не принимается.
    assert handler.oauth_callback("code=AQB123&state=abc").status == 400 and not code_file.exists()
    state_file.write_text("expected-state", encoding="utf-8")
    assert handler.oauth_callback("code=AQB123&state=wrong").status == 400 and not code_file.exists()
    assert handler.oauth_callback("state=expected-state").status == 400
    resp = handler.oauth_callback("code=AQB123%23_&state=expected-state")
    assert resp.status == 200 and "AQB123" not in resp.body          # код не показывается
    saved = code_file.read_text(encoding="utf-8")
    from reader.threads_monitor.oauth_cli import read_code
    assert read_code(code_file, expected_state="expected-state") == "AQB123" and "AQB123" in saved
    cancelled = handler.oauth_callback("error=access_denied&error_reason=user_denied")
    assert cancelled.status == 200 and "cancelled" in cancelled.body.lower()


def test_access_verdict_never_trusts_http_200():
    from reader.threads_monitor.oauth_cli import AccessRow, access_verdict
    empty = [AccessRow("ru", "лекарства Тбилиси", "RECENT"), AccessRow("en", "pharmacy Tbilisi", "TOP")]
    assert access_verdict(empty, 0).startswith("🟡")
    own_only = [AccessRow("ru", "q", "RECENT", total=2, own=2)]
    assert access_verdict(own_only, 2).startswith("🟡") and "собственные" in access_verdict(own_only, 2)
    replies = own_only + [AccessRow("en", "q2", "RECENT", total=1, unverified=1)]
    assert access_verdict(replies, 2).startswith("🟡") and "нельзя отличить" in access_verdict(replies, 2)
    mixed = own_only + [AccessRow("ka", "წამალი თბილისში", "RECENT", total=5, own=0, foreign=5)]
    assert access_verdict(mixed, 2).startswith("🟢")


def test_classify_hits_own_replies_are_not_foreign():
    from reader.threads_monitor.oauth_cli import classify_hits
    own = {"own1"}
    # is_own: True — своя по owner.id (в т.ч. свой ответ, которого нет в /me/threads),
    # False — чужая; None — неизвестно, решает только полный список своих.
    hits = [("own1", None), ("x_foreign", False), ("my_reply", True), ("x_unknown", None)]
    assert classify_hits(hits, own, True) == (2, 2, 0)
    # Список своих неполный — без owner.id публикацию чужой не считаем.
    assert classify_hits(hits, own, False) == (2, 1, 1)


def test_access_check_requests_only_id_and_owner(monkeypatch):
    import asyncio
    import httpx
    from reader.threads_monitor import oauth_cli
    from reader.threads_monitor.config import load_threads_config
    seen_fields = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me/threads"):
            return httpx.Response(200, json={"data": [{"id": "own1"}, {"id": "own2"}]})
        if request.url.path.endswith("/me"):
            return httpx.Response(200, text='{"id": 17841400000000999}')
        if request.url.path.endswith("/keyword_search"):
            seen_fields.append(request.url.params["fields"])
            data = [{"id": "own1", "owner": {"id": "17841400000000999"}},
                    {"id": "myreply", "owner": {"id": "17841400000000999"}}]
            if request.url.params["q"] == "pharmacy Tbilisi":
                data.append({"id": "foreign9", "owner": {"id": "17841400000000555"}})
            return httpx.Response(200, json={"data": data})
        return httpx.Response(404, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(oauth_cli.httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(respond)))

    class Store:
        def current_token(self):
            return "token-for-tests"

    cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    own, complete, rows = asyncio.run(oauth_cli.access_check(
        cfg, Store(), [("ru", "лекарства Тбилиси"), ("en", "pharmacy Tbilisi")], search_types=("RECENT",)))
    assert own == {"own1", "own2"} and complete
    assert set(seen_fields) == {"id,owner"}               # ни текста, ни ссылок; is_reply не запрашивается
    assert [(r.query, r.total, r.own, r.foreign, r.unverified) for r in rows] == [
        ("лекарства Тбилиси", 2, 2, 0, 0), ("pharmacy Tbilisi", 3, 2, 1, 0)]
    assert oauth_cli.access_verdict(rows[:1], len(own), complete).startswith("🟡")   # свой ответ ≠ доступ
    assert oauth_cli.access_verdict(rows, len(own), complete).startswith("🟢")


def test_direction_queries_cover_three_languages():
    from reader.threads_monitor import oauth_cli
    from reader.threads_monitor.config import load_threads_config
    cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    queries = oauth_cli.direction_queries(cfg, "medicine_tbilisi")
    langs = {lang for lang, _ in queries}
    assert {"ru", "ka", "en"} <= langs
    texts = [t.casefold() for _, t in queries]
    assert len(texts) == len(set(texts))


def test_revoke_by_other_app_user_keeps_operator_token(tmp_path):
    revoked = []
    handler, token = _handler(tmp_path, revoked)
    (tmp_path / "token_owner").write_text("1784140000000999", encoding="utf-8")      # владелец — другой id
    assert handler.deauthorize(_body(mc.sign_request(PAYLOAD, SECRET))).status == 200
    resp = handler.data_deletion(_body(mc.sign_request(PAYLOAD, SECRET)))
    assert resp.status == 200 and json.loads(resp.body)["confirmation_code"]        # запрос всё равно подтверждён
    assert token.exists() and revoked == []
    # Запрос владельца — токен и id владельца удаляются.
    owner_payload = {**PAYLOAD, "user_id": "1784140000000999"}
    assert handler.deauthorize(_body(mc.sign_request(owner_payload, SECRET))).status == 200
    assert not token.exists() and not (tmp_path / "token_owner").exists() and revoked == [NOW]


def test_signature_checked_before_json_and_bad_input_is_safe(tmp_path):
    deep = mc.b64url_encode(("[" * 100000 + "]" * 100000).encode())
    import hashlib
    import hmac as _hmac
    sig = mc.b64url_encode(_hmac.new(SECRET, deep.encode(), hashlib.sha256).digest())
    assert mc.parse_signed_request(f"{sig}.{deep}", [SECRET]) is None          # без RecursionError
    handler, _ = _handler(tmp_path)
    (tmp_path / "deletions.jsonl").write_text('{"code": "AAAA"\nnot json\n{"code": "BBBBBBBBBBBB", '
                                              '"at": "2026-12-28T08:00:00+00:00", "status": "completed"}\n',
                                              encoding="utf-8")
    assert handler.status_page("BBBBBBBBBBBB").status == 200
    assert handler.status_page("AAAA").status == 404


def test_second_oauth_callback_does_not_overwrite_pending_code(tmp_path):
    handler, token = _handler(tmp_path)
    (token.parent / "oauth_state").write_text("st", encoding="utf-8")
    assert handler.oauth_callback("code=FIRST&state=st").status == 200
    assert handler.oauth_callback("code=SECOND&state=st").status == 409
    assert "FIRST" in (token.parent / "oauth_code.txt").read_text(encoding="utf-8")


def test_save_owner_writes_only_own_id(tmp_path):
    from reader.threads_monitor.oauth_cli import save_owner

    class Store:
        path = tmp_path / "token.json"
    save_owner(Store(), "17841400000000012345")
    assert (tmp_path / "token_owner").read_text(encoding="utf-8") == "17841400000000012345"
    save_owner(Store(), "")
    assert not (tmp_path / "token_owner").exists()
