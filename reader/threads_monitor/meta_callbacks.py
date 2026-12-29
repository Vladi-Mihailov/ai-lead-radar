"""Обратные вызовы Meta для приложения Threads (нужны для App Review):
«Deauthorize callback URL» и «Data Deletion Requests URL».

Формат — по общей документации Meta «Data Deletion Request Callback»
(developers.facebook.com/documentation/development/create-an-app/app-dashboard/
data-deletion-callback): POST с полем формы signed_request =
base64url(подпись).base64url(JSON), подпись — HMAC-SHA256 от второй части
секретом приложения; в JSON — algorithm, issued_at, user_id (app-scoped).
Ответ на удаление — JSON {"url": ..., "confirmation_code": ...}, по ссылке —
понятная человеку страница статуса.

Не подтверждено первоисточником (28.12.2026): каким секретом подписаны
вызовы приложения Threads — Threads App Secret или секретом приложения
Meta — и формат запроса Deauthorize. Поэтому подпись проверяется любым из
заданных секретов, а Deauthorize принимается в том же формате.

Что мы храним о пользователе приложения: только токен доступа своего
бизнес-аккаунта (data/threads/token.json). Авторов публикаций в БД нет
(только обезличенные счётчики и HMAC id публикаций на 30 дней, которые
нельзя связать ни с пользователем приложения, ни с автором). Поэтому оба
вызова удаляют токен и сбрасывают признак прав; в журнал удалений пишется
только код подтверждения, время и статус — без user_id.

Пути (GET, кроме POST-вызовов Meta и формы поиска ревьюера):
    /, /threads                          — описание приложения (docs/threads/legal/index.html)
    /threads/terms                       — условия использования
    /threads/review                      — страница для проверяющего Meta (review_demo.py; поиск — POST)
    /threads/review/connect, POST /threads/review/logout — вход через Threads и выход (только память процесса)
    /threads/privacy                     — политика конфиденциальности (docs/threads/legal)
    /threads/data-deletion-instructions  — инструкция по удалению данных
    /threads/oauth/callback              — redirect URI окна авторизации (код оператора → data/threads/oauth_code.txt;
                                           state страницы ревьюера → обмен на токен вошедшего, только в памяти)
    POST /threads/deauthorize, POST /threads/data-deletion, /threads/deletion-status

Локальная проверка (НЕ боевой сервер, без HTTPS):
    python -m reader.threads_monitor.meta_callbacks --serve --port 8099
Боевое размещение — за HTTPS-прокси на домене владельца (решение владельца).
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import string
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

CODE_ALPHABET = string.ascii_uppercase + string.digits
MAX_BODY_BYTES = 16 * 1024


def _b64url_decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def sign_request(payload: dict, secret: bytes) -> str:
    """Для тестов и локальной проверки: собрать signed_request как Meta."""
    body = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()
    return f"{b64url_encode(sig)}.{body}"


def parse_signed_request(signed_request: str, app_secrets: list[bytes]) -> dict | None:
    """Проверенный payload или None (неверная подпись, формат или алгоритм)."""
    if not signed_request or "." not in signed_request or not app_secrets:
        return None
    encoded_sig, body = signed_request.split(".", 1)
    try:
        sig = _b64url_decode(encoded_sig)
        body_ascii = body.encode("ascii")
    except (ValueError, UnicodeError):
        return None
    # Сначала подпись, потом разбор JSON: неподписанный ввод не парсится.
    if not any(hmac.compare_digest(sig, hmac.new(secret, body_ascii, hashlib.sha256).digest())
               for secret in app_secrets):
        return None
    try:
        data = json.loads(_b64url_decode(body))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(data, dict) or str(data.get("algorithm", "")).upper() != "HMAC-SHA256":
        return None
    return data


@dataclass(frozen=True)
class LegalDetails:
    """Реквизиты оператора для публичных страниц. Берутся только из настроек
    сервера (THREADS_LEGAL_OPERATOR / _ADDRESS / _EMAIL), никогда не
    придумываются: пустое значение — фрагмент со значением не выводится, вместо
    него страница честно говорит, что реквизиты ещё не опубликованы."""
    operator: str = ""
    address: str = ""
    email: str = ""

    @classmethod
    def from_env(cls) -> "LegalDetails":
        return cls(*(os.environ.get(f"THREADS_LEGAL_{name}", "").strip() for name in ("OPERATOR", "ADDRESS", "EMAIL")))

    @property
    def complete(self) -> bool:
        """Название и e-mail заданы. Адрес необязателен: владелец не публикует
        домашний адрес ИП (решение 29.12), страница тогда просто без адреса."""
        return bool(self.operator and self.email)


# <!--if email-->…<!--end--> выводится только при заданном значении,
# <!--unless details-->…<!--end--> — пока реквизиты неполные. Без вложенности.
_LEGAL_BLOCK = re.compile(r"<!--(if|unless) (operator|address|email|details)-->(.*?)<!--end-->", re.DOTALL)
_LEGAL_COMMENT = re.compile(r"<!--(?!if |unless |end-->).*?-->\n?", re.DOTALL)
_DOUBLE_DOT = re.compile(r"\.(</b>)\.")


def render_legal(html: str, details: LegalDetails, base_url: str) -> str:
    values = {"operator": details.operator, "address": details.address, "email": details.email}

    def _block(match: re.Match) -> str:
        kind, key, inner = match.groups()
        present = details.complete if key == "details" else bool(values[key])
        return inner if present == (kind == "if") else ""

    html = _LEGAL_BLOCK.sub(_block, html)
    html = _LEGAL_COMMENT.sub("", html)
    for key, value in values.items():
        html = html.replace("{{" + key + "}}", escape(value))
    # название на точку («IP Mihailov V.M.») + точка конца предложения → одна точка
    html = _DOUBLE_DOT.sub(r".\1", html)
    return html.replace("[BASE_URL]", escape(base_url))


@dataclass(frozen=True)
class Response:
    status: int
    content_type: str
    body: str
    headers: tuple[tuple[str, str], ...] = ()


LEGAL_DIR = Path(__file__).resolve().parent.parent.parent / "docs" / "threads" / "legal"
LEGAL_PAGES = {
    "privacy": "privacy.html", "data-deletion-instructions": "data-deletion.html", "terms": "terms.html",
    "home": "index.html",
}


class MetaCallbackHandler:
    def __init__(self, *, app_secrets: list[bytes], token_file: Path, deletion_log: Path, status_base_url: str,
                 on_revoke=None, clock=lambda: datetime.now(timezone.utc), legal_dir: Path = LEGAL_DIR,
                 is_review_state=None, legal: LegalDetails | None = None, on_user_forget=None):
        self._secrets = [s for s in app_secrets if s]
        self._token_file = Path(token_file)
        self._log = Path(deletion_log)
        self._base = status_base_url.rstrip("/")
        self._on_revoke = on_revoke          # (now) -> None: сброс прав в БД мониторинга
        self._clock = clock
        self._legal = Path(legal_dir)
        self._details = legal or LegalDetails()
        # Ожидаемый state выдаёт `oauth_cli auth-url` (data/threads/oauth_state);
        # принятый код пишется рядом для `oauth_cli exchange --code-file`.
        self._state_file = self._token_file.parent / "oauth_state"
        self._code_file = self._token_file.parent / "oauth_code.txt"
        # app-scoped id владельца токена (пишет `oauth_cli exchange`): отзыв
        # доступа ДРУГИМ пользователем приложения (тестировщик, проверяющий
        # Meta) не должен стирать токен оператора.
        self._owner_file = self._token_file.parent / "token_owner"
        # Авторизация со страницы ревьюера (review_demo.ReviewDemo.is_review_state)
        # обрабатывает сама страница (serve → review.callback); сюда такой код
        # попадает, только если страница не подключена, — он не сохраняется.
        self._is_review_state = is_review_state
        # (user_id) -> None: отзыв доступа удаляет сессии страницы ревьюера в памяти.
        self._on_user_forget = on_user_forget

    def legal_page(self, name: str) -> Response:
        """Публичные страницы для App Review: политика и инструкция по удалению."""
        filename = LEGAL_PAGES.get(name)
        path = self._legal / filename if filename else None
        if path is None or not path.exists():
            return Response(404, "text/plain; charset=utf-8", "not found")
        html = render_legal(path.read_text(encoding="utf-8"), self._details, self._base)
        return Response(200, "text/html; charset=utf-8", html)

    def oauth_callback(self, query: str) -> Response:
        """Redirect URI окна авторизации Threads. Код принимается, только если
        state совпал с выданным `auth-url`; код не логируется и не показывается."""
        params = parse_qs(query or "")
        if params.get("error"):
            return Response(200, "text/html; charset=utf-8", _page(
                "Authorization cancelled", "No access was granted to Lead Radar. You can close this page."))
        code = (params.get("code") or [""])[0].split("#", 1)[0].strip()
        state = (params.get("state") or [""])[0].split("#", 1)[0].strip()
        if code and self._is_review_state is not None and self._is_review_state(state):
            return Response(400, "text/html; charset=utf-8", _page(
                "Authorization not accepted",
                "This authorization was not completed. Please start again from /threads/review."))
        expected = self._state_file.read_text(encoding="utf-8").strip() if self._state_file.exists() else ""
        if not code or not expected or not hmac.compare_digest(state.encode(), expected.encode()) \
                or len(code) > 2048:
            return Response(400, "text/html; charset=utf-8", _page(
                "Authorization not accepted",
                "This authorization link is invalid or has expired. Please start again from the operator console."))
        if self._code_file.exists():
            return Response(409, "text/html; charset=utf-8", _page(
                "Authorization already received",
                "An authorization is already waiting to be processed. Please finish it in the operator console."))
        self._code_file.parent.mkdir(parents=True, exist_ok=True)
        self._code_file.write_text(f"code={code}&state={state}", encoding="utf-8")
        try:
            os.chmod(self._code_file, 0o600)
        except OSError:
            pass
        return Response(200, "text/html; charset=utf-8", _page(
            "Authorization received",
            "Lead Radar received the authorization. You can close this page and return to the operator console."))

    def _verified(self, body: bytes) -> dict | None:
        if len(body) > MAX_BODY_BYTES:
            return None
        form = parse_qs(body.decode("utf-8", "replace"))
        values = form.get("signed_request") or []
        return parse_signed_request(values[0], self._secrets) if len(values) == 1 else None

    def _is_token_owner(self, payload: dict) -> bool:
        """Владелец неизвестен (старый токен) — считаем, что запрос о нём:
        лучше удалить свой токен лишний раз, чем оставить чужой запрос без ответа."""
        if not self._owner_file.exists():
            return True
        owner = self._owner_file.read_text(encoding="utf-8").strip()
        return not owner or str(payload.get("user_id", "")) == owner

    def _forget_token(self, payload: dict) -> None:
        if self._on_user_forget is not None:
            self._on_user_forget(str(payload.get("user_id", "")))
        if not self._is_token_owner(payload):
            return          # о пользователе, кроме владельца токена, мы ничего не храним
        self._token_file.unlink(missing_ok=True)
        self._owner_file.unlink(missing_ok=True)
        if self._on_revoke is not None:
            self._on_revoke(self._clock())

    def deauthorize(self, body: bytes) -> Response:
        payload = self._verified(body)
        if payload is None:
            return Response(400, "application/json", json.dumps({"error": "invalid signed_request"}))
        self._forget_token(payload)
        return Response(200, "application/json", json.dumps({"ok": True}))

    def data_deletion(self, body: bytes) -> Response:
        payload = self._verified(body)
        if payload is None:
            return Response(400, "application/json", json.dumps({"error": "invalid signed_request"}))
        self._forget_token(payload)
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
        self._log.parent.mkdir(parents=True, exist_ok=True)
        with self._log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"code": code, "at": self._clock().isoformat(timespec="seconds"),
                                "status": "completed"}) + "\n")
        return Response(200, "application/json", json.dumps({
            "url": f"{self._base}/threads/deletion-status?code={code}", "confirmation_code": code,
        }))

    def status_page(self, code: str) -> Response:
        record = None
        if code and all(ch in CODE_ALPHABET for ch in code) and self._log.exists():
            for line in self._log.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("code") == code:
                    record = item
        if record is None:
            return Response(404, "text/html; charset=utf-8", _page(
                "Deletion request not found",
                "We could not find a deletion request with this confirmation code. "
                "Please check the code or contact us at the e-mail address in our privacy policy."))
        return Response(200, "text/html; charset=utf-8", _page(
            f"Deletion request {escape(code)}: completed",
            f"Received and completed on {escape(record['at'])} (UTC). Lead Radar stored only the access token that "
            "connected your Threads account; it has been deleted. We do not store your posts, profile, username "
            "or any personal data. Aggregated, de-identified daily counts cannot be linked to you and are not "
            "affected."))


def _page(title: str, text: str) -> str:
    return (f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{escape(title)}</title></head>"
            f"<body><h1>{escape(title)}</h1><p>{escape(text)}</p></body></html>")


def handler_from_env(root: Path, *, on_revoke=None, is_review_state=None,
                     on_user_forget=None) -> MetaCallbackHandler:
    """Секреты — только из окружения (THREADS_APP_SECRET и, на случай если
    вызовы подписаны секретом приложения Meta, META_APP_SECRET)."""
    secrets_list = [os.environ.get(name, "").encode("utf-8") for name in ("THREADS_APP_SECRET", "META_APP_SECRET")]
    return MetaCallbackHandler(
        app_secrets=secrets_list, token_file=root / "data" / "threads" / "token.json",
        deletion_log=root / "data" / "threads" / "deletion_requests.jsonl",
        status_base_url=os.environ.get("THREADS_CALLBACK_BASE_URL", "http://127.0.0.1:8099"), on_revoke=on_revoke,
        is_review_state=is_review_state, legal=LegalDetails.from_env(), on_user_forget=on_user_forget,
    )


def review_response(reply) -> Response:
    return Response(reply.status, "text/html; charset=utf-8", reply.body, tuple(reply.headers))


def static_get(handler: MetaCallbackHandler, raw_path: str, review=None, cookies: str = "") -> Response | None:
    """Страницы без побочных эффектов (GET и HEAD): описание, юридические
    страницы, статус удаления, страница ревьюера. None — маршрут не из них
    (redirect OAuth пишет код или обменивает его, поэтому на HEAD не отвечает)."""
    from urllib.parse import urlparse
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/")
    if path == "/threads/deletion-status":
        return handler.status_page((parse_qs(parsed.query).get("code") or [""])[0])
    if path == "/threads/review" and review is not None:
        return review_response(review.page(cookies))
    if path in ("", "/threads"):
        return handler.legal_page("home")
    if path.startswith("/threads/") and path.removeprefix("/threads/") in LEGAL_PAGES:
        return handler.legal_page(path.removeprefix("/threads/"))
    return None


def serve(handler: MetaCallbackHandler, port: int, review=None) -> None:  # pragma: no cover — ручная проверка
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse

    class _Http(BaseHTTPRequestHandler):
        def _reply(self, resp: Response, *, body: bool = True) -> None:
            data = resp.body.encode("utf-8")
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(data)))
            for name, value in resp.headers:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(data)

        def do_HEAD(self):
            # Проверка адресов кабинетом Meta и краулерами: те же статус и
            # заголовки, что у GET, без тела; только страницы без побочных эффектов.
            resp = static_get(handler, self.path, review)
            self._reply(resp or Response(404, "text/plain", "not found"), body=False)

        def do_POST(self):
            try:
                length = max(0, min(int(self.headers.get("Content-Length") or 0), MAX_BODY_BYTES + 1))
            except ValueError:
                length = 0
            body = self.rfile.read(length)
            path = urlparse(self.path).path
            if path == "/threads/deauthorize":
                self._reply(handler.deauthorize(body))
            elif path == "/threads/data-deletion":
                self._reply(handler.data_deletion(body))
            elif path == "/threads/review" and review is not None:
                import asyncio
                self._reply(review_response(asyncio.run(review.submit(body, self.headers.get("Cookie", "")))))
            elif path == "/threads/review/logout" and review is not None:
                self._reply(review_response(review.logout(self.headers.get("Cookie", ""))))
            else:
                self._reply(Response(404, "text/plain", "not found"))

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/")
            cookies = self.headers.get("Cookie", "")
            if path == "/threads/oauth/callback":
                state = (parse_qs(parsed.query).get("state") or [""])[0].split("#", 1)[0].strip()
                if review is not None and review.is_review_state(state):
                    import asyncio
                    self._reply(review_response(asyncio.run(review.callback(parsed.query, cookies))))
                else:
                    self._reply(handler.oauth_callback(parsed.query))
                return
            if path == "/threads/review/connect" and review is not None:
                self._reply(review_response(review.connect()))
                return
            self._reply(static_get(handler, self.path, review, cookies) or Response(404, "text/plain", "not found"))

        def log_message(self, *args):   # без IP и параметров в логе
            return

    ThreadingHTTPServer(("127.0.0.1", port), _Http).serve_forever()


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Локальная проверка обратных вызовов Meta (не боевой сервер)")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent.parent
    if args.serve:
        from dotenv import load_dotenv
        load_dotenv(root / ".env")          # THREADS_APP_SECRET и др. — как у остальных процессов
        review = review_from_env(root)
        handler = handler_from_env(root, on_revoke=_revoke_rights(root),
                                   is_review_state=review.is_review_state, on_user_forget=review.forget_user)
        serve(handler, args.port, review=review)


class ReviewAuthError(Exception):
    """Threads не выдал токен по коду со страницы ревьюера (деталей не показываем)."""


def make_review_exchange(api, app_id: str, secret: str, redirect_uri: str, *, transport=None):
    """Код со страницы ревьюера → краткосрочный токен ВОШЕДШЕГО пользователя и
    его username (GET /me, threads_basic). Токен возвращается вызывающему и
    живёт только в памяти; здесь ничего не пишется и не логируется."""
    from reader.threads_monitor.review_demo import Connected

    async def exchange(code: str) -> Connected:
        import httpx
        async with httpx.AsyncClient(timeout=30, transport=transport) as http:
            r = await http.post(f"{api.base_url}/oauth/access_token", data={
                "client_id": app_id, "client_secret": secret, "code": code,
                "grant_type": "authorization_code", "redirect_uri": redirect_uri,
            })
            if r.status_code != 200:
                raise ReviewAuthError(f"HTTP {r.status_code}")
            data = json.loads(r.text, parse_int=str)      # user_id — длинное число
            token = str(data.get("access_token") or "") if isinstance(data, dict) else ""
            if not token:
                raise ReviewAuthError("no access token")
            user_id = str(data.get("user_id") or "")
            username = ""
            me = await http.get(f"{api.base_url}/{api.api_version}/me", params={"fields": "id,username"},
                                headers={"Authorization": f"Bearer {token}"})
            if me.status_code == 200:
                profile = json.loads(me.text, parse_int=str)
                if isinstance(profile, dict):
                    username = str(profile.get("username") or "")
                    user_id = user_id or str(profile.get("id") or "")
            expires = str(data.get("expires_in") or "")
        return Connected(token, user_id, username, int(expires) if expires.isdigit() else None)

    return exchange


def make_review_search(api, *, transport=None):
    """Поиск страницы ревьюера токеном вошедшего пользователя: одна страница
    до 25 публикаций, ссылка «Open in Threads»; результаты не сохраняются."""
    from reader.threads_monitor.review_demo import TokenExpired

    async def search(token: str, query: str) -> list:
        import httpx
        from reader.threads_monitor.api_client import ThreadsApiClient, ThreadsTokenInvalid
        async with httpx.AsyncClient(transport=transport) as http:
            client = ThreadsApiClient(http, replace(api, max_pages_per_query=1), lambda: token, with_permalink=True)
            try:
                return (await client.keyword_search(query, search_type="TOP", limit=25)).posts
            except ThreadsTokenInvalid:
                raise TokenExpired() from None

    return search


def review_from_env(root: Path):  # pragma: no cover — обвязка процесса
    """Страница ревьюера: вход через Threads, поиск — краткосрочным токеном
    ВОШЕДШЕГО пользователя (только память процесса). Токен бизнес-аккаунта
    странице не нужен. THREADS_REVIEW_PAGE=off выключает вход и поиск
    (например, после одобрения)."""
    from reader.threads_monitor.config import load_threads_config
    from reader.threads_monitor.review_demo import ReviewDemo

    cfg = load_threads_config(root / "config" / "threads_directions.yaml", root=root)
    app_id = os.environ.get("THREADS_APP_ID", "")
    secret = os.environ.get("THREADS_APP_SECRET", "")
    redirect = os.environ.get("THREADS_REDIRECT_URI", "")
    enabled = os.environ.get("THREADS_REVIEW_PAGE", "on").strip().lower() not in ("off", "0", "false", "no")
    return ReviewDemo(
        exchange=make_review_exchange(cfg.api, app_id, secret, redirect) if enabled and secret else None,
        search_with=make_review_search(cfg.api) if enabled else None,
        app_id=app_id if enabled else "", redirect_uri=redirect,
        secure_cookies=os.environ.get("THREADS_CALLBACK_BASE_URL", "").startswith("https://"),
    )


def _revoke_rights(root: Path):  # pragma: no cover — обвязка процесса
    def _revoke(now) -> None:
        from reader.threads_monitor.config import load_threads_config
        from reader.threads_monitor.coverage import AccessTracker
        from reader.threads_monitor.storage import ThreadsRepository
        cfg = load_threads_config(root / "config" / "threads_directions.yaml", root=root)
        repo = ThreadsRepository(cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
        try:
            AccessTracker(repo).revoke(now)
        finally:
            repo.close()
    return _revoke


if __name__ == "__main__":  # pragma: no cover
    main()
