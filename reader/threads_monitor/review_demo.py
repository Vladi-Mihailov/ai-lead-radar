"""Страница для проверяющего Meta (App Review): /threads/review.

Что показывает (UI на английском — требование App Review):
1. «Connect Threads account» → /threads/review/connect → окно авторизации
   Threads с разрешениями threads_basic и threads_keyword_search. Колбэк
   обменивает код на краткосрочный токен ВОШЕДШЕГО пользователя и держит его
   только в памяти процесса (не дольше SESSION_TTL): ни на диск, ни в журнал,
   ни в БД токен не попадает;
2. «Connected as @username» — профиль вошедшего (threads_basic);
3. поиск по ключевому слову токеном вошедшего пользователя
   (threads_keyword_search) и список найденных публичных публикаций: время,
   фрагмент текста и «Open in Threads» — только отображение, НИЧЕГО не
   сохраняется и не логируется (ни запрос, ни результаты);
4. как это используется: агрегированная обезличенная статистика и ручная
   работа операторов.

Безопасность:
- state подписан ключом процесса, содержит время выдачи (STATE_TTL) и
  привязан к браузеру cookie (защита от подмены кода, CSRF);
- сессия — случайный id в cookie HttpOnly, SameSite=Lax, Path=/threads,
  Secure на HTTPS; не более MAX_SESSIONS сессий одновременно;
- лимиты: PER_HOUR поисков в час на сессию, PER_DAY в сутки на процесс,
  запрос ≤ MAX_QUERY символов;
- «Disconnect», истечение токена и отзыв доступа пользователем (Deauthorize /
  Data Deletion → forget_user) удаляют сессию.
"""

import hmac
import secrets
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlencode

from reader.threads_monitor.anonymize import scrub_identifiers

AUTHORIZE_URL = "https://threads.net/oauth/authorize"
SCOPES = ("threads_basic", "threads_keyword_search")
MAX_QUERY = 60
PER_HOUR = 20
PER_DAY = 100
SNIPPET = 280
STATE_TTL = timedelta(minutes=10)
SESSION_TTL = timedelta(minutes=55)      # краткосрочный токен Threads живёт 1 час
MAX_SESSIONS = 50
MAX_CODE = 2048
STATE_COOKIE = "lr_rv_state"
SESSION_COOKIE = "lr_rv"
PAGE = "/threads/review"


@dataclass(frozen=True)
class Connected:
    """Результат обмена кода: токен вошедшего пользователя (только в памяти)."""
    token: str
    user_id: str
    username: str
    expires_in: int | None = None


@dataclass
class _Session:
    token: str
    user_id: str
    username: str
    expires_at: datetime
    calls: deque = field(default_factory=deque)


@dataclass(frozen=True)
class Reply:
    status: int
    body: str
    headers: tuple[tuple[str, str], ...] = ()


Exchange = Callable[[str], Awaitable[Connected]]
SearchWith = Callable[[str, str], Awaitable[list]]      # (token, query) -> posts


class TokenExpired(Exception):
    """Поиск отклонён: токен вошедшего пользователя истёк или отозван."""


_STYLE = (
    "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:820px;margin:2rem auto;"
    "padding:0 1rem;line-height:1.5;color:#1c1c1c}h1{font-size:1.5rem}h2{font-size:1.1rem;margin-top:1.6rem}"
    ".card{border:1px solid #ddd;border-radius:8px;padding:.6rem .8rem;margin:.5rem 0}"
    ".muted{color:#666;font-size:.9rem}.note{background:#fff6d6;border:1px solid #e8d48a;padding:.6rem .8rem}"
    ".ok{background:#e9f7ec;border:1px solid #9fd3ab;padding:.6rem .8rem}"
    "input[type=text]{padding:.4rem;width:16rem}button,.btn{padding:.45rem .9rem}form.inline{display:inline}"
)


class ReviewDemo:
    def __init__(self, *, exchange: Exchange | None, search_with: SearchWith | None, app_id: str,
                 redirect_uri: str, secure_cookies: bool = True,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 per_hour: int = PER_HOUR, per_day: int = PER_DAY, max_sessions: int = MAX_SESSIONS):
        self._exchange = exchange
        self._search_with = search_with
        self._app_id = app_id or ""
        self._redirect = redirect_uri or ""
        self._secure = secure_cookies
        self._clock = clock
        self._per_hour = per_hour
        self._per_day = per_day
        self._max_sessions = max_sessions
        self._calls: deque[datetime] = deque()
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()             # ThreadingHTTPServer: запросы в разных потоках
        self._state_key = secrets.token_bytes(32)

    # --- state окна авторизации -------------------------------------------

    def _sign(self, payload: str) -> str:
        return hmac.new(self._state_key, payload.encode(), "sha256").hexdigest()[:32]

    def _new_state(self) -> tuple[str, str]:
        nonce = secrets.token_hex(12)
        payload = f"{nonce}.{int(self._clock().timestamp())}"
        return nonce, f"rv.{payload}.{self._sign(payload)}"

    def is_review_state(self, state: str) -> bool:
        """Подпись своя (без проверки срока и cookie): по ней колбэк узнаёт
        авторизацию со страницы ревьюера и не пишет такой код в файл оператора."""
        parts = (state or "").split(".")
        if len(parts) != 4 or parts[0] != "rv":
            return False
        return hmac.compare_digest(parts[3].encode(), self._sign(f"{parts[1]}.{parts[2]}").encode())

    def _state_ok(self, state: str, cookie_nonce: str) -> bool:
        if not self.is_review_state(state) or not cookie_nonce:
            return False
        _, nonce, issued, _ = state.split(".")
        try:
            age = self._clock() - datetime.fromtimestamp(int(issued), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return False
        return timedelta(0) <= age <= STATE_TTL and hmac.compare_digest(nonce.encode(), cookie_nonce.encode())

    @property
    def configured(self) -> bool:
        return bool(self._app_id and self._redirect and self._exchange and self._search_with)

    # --- cookie и сессии ----------------------------------------------------

    def _cookie(self, name: str, value: str, max_age: int) -> tuple[str, str]:
        attrs = f"{name}={value}; Path=/threads; HttpOnly; SameSite=Lax; Max-Age={max_age}"
        return "Set-Cookie", attrs + ("; Secure" if self._secure else "")

    @staticmethod
    def _cookies(header: str) -> dict[str, str]:
        jar = SimpleCookie()
        try:
            jar.load(header or "")
        except CookieError:
            return {}
        return {key: morsel.value for key, morsel in jar.items()}

    def _purge(self, now: datetime) -> None:
        for sid in [sid for sid, s in self._sessions.items() if s.expires_at <= now]:
            del self._sessions[sid]

    def _session(self, cookie_header: str) -> tuple[str, _Session] | None:
        sid = self._cookies(cookie_header).get(SESSION_COOKIE, "")
        with self._lock:
            self._purge(self._clock())
            session = self._sessions.get(sid) if sid else None
        return (sid, session) if session is not None else None

    def _create_session(self, connected: Connected) -> str:
        now = self._clock()
        ttl = SESSION_TTL
        if connected.expires_in:
            ttl = min(ttl, timedelta(seconds=max(60, int(connected.expires_in) - 300)))
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._purge(now)
            while len(self._sessions) >= self._max_sessions:
                oldest = min(self._sessions, key=lambda key: self._sessions[key].expires_at)
                del self._sessions[oldest]
            self._sessions[sid] = _Session(connected.token, connected.user_id, connected.username, now + ttl)
        return sid

    def forget_user(self, user_id: str) -> int:
        """Отзыв доступа (Deauthorize / Data Deletion): удалить сессии пользователя."""
        user_id = str(user_id or "")
        if not user_id:
            return 0
        with self._lock:
            gone = [sid for sid, s in self._sessions.items() if s.user_id == user_id]
            for sid in gone:
                del self._sessions[sid]
        return len(gone)

    @property
    def active_sessions(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._sessions)

    def _allow(self, session: _Session) -> bool:
        now = self._clock()
        with self._lock:
            while self._calls and now - self._calls[0] > timedelta(days=1):
                self._calls.popleft()
            while session.calls and now - session.calls[0] > timedelta(hours=1):
                session.calls.popleft()
            if len(session.calls) >= self._per_hour or len(self._calls) >= self._per_day:
                return False
            self._calls.append(now)
            session.calls.append(now)
        return True

    # --- маршруты -------------------------------------------------------------

    def page(self, cookie_header: str = "") -> Reply:
        found = self._session(cookie_header)
        return self._html(200, self._render(session=found[1] if found else None))

    def connect(self) -> Reply:
        """GET /threads/review/connect: cookie с nonce → окно авторизации Threads."""
        if not self.configured:
            return self._html(503, self._render(error="Authorization is not configured on this server."))
        nonce, state = self._new_state()
        location = AUTHORIZE_URL + "?" + urlencode({
            "client_id": self._app_id, "redirect_uri": self._redirect, "scope": ",".join(SCOPES),
            "response_type": "code", "state": state,
        })
        return Reply(302, "", (("Location", location), self._cookie(STATE_COOKIE, nonce, int(STATE_TTL.total_seconds())),
                               ("Cache-Control", "no-store")))

    async def callback(self, query: str, cookie_header: str) -> Reply:
        """Redirect URI с state страницы ревьюера: код → токен вошедшего (в памяти)."""
        params = parse_qs(query or "")
        clear = self._cookie(STATE_COOKIE, "", 0)
        if params.get("error"):
            return self._html(200, self._render(error="Authorization was cancelled. No access was granted."), clear)
        code = (params.get("code") or [""])[0].split("#", 1)[0].strip()
        state = (params.get("state") or [""])[0].split("#", 1)[0].strip()
        nonce = self._cookies(cookie_header).get(STATE_COOKIE, "")
        if not code or len(code) > MAX_CODE or not self._state_ok(state, nonce):
            return self._html(400, self._render(
                error="This authorization link is invalid or has expired. Please click “Connect Threads account” "
                      "again."), clear)
        if not self.configured:
            return self._html(503, self._render(error="Authorization is not configured on this server."), clear)
        try:
            connected = await self._exchange(code)
        except Exception as exc:  # noqa: BLE001 — показываем тип ошибки, не детали (в них может быть код)
            return self._html(502, self._render(
                error=f"Threads did not accept the authorization ({type(exc).__name__}). Please try again."), clear)
        sid = self._create_session(connected)
        return Reply(303, "", (("Location", PAGE), self._cookie(SESSION_COOKIE, sid, int(SESSION_TTL.total_seconds())),
                               clear, ("Cache-Control", "no-store")))

    def logout(self, cookie_header: str) -> Reply:
        found = self._session(cookie_header)
        if found:
            with self._lock:
                self._sessions.pop(found[0], None)
        return Reply(303, "", (("Location", PAGE), self._cookie(SESSION_COOKIE, "", 0), ("Cache-Control", "no-store")))

    async def submit(self, body: bytes, cookie_header: str = "") -> Reply:
        params = parse_qs(body.decode("utf-8", "replace"), max_num_fields=4)
        query = " ".join((params.get("q") or [""])[0].split())
        found = self._session(cookie_header)
        if found is None:
            return self._html(401, self._render(
                error="Please connect a Threads account first (Step 1). The search runs with that account's "
                      "authorization."))
        sid, session = found
        if not self.configured:
            return self._html(503, self._render(session=session, error="Search is not configured on this server."))
        if not query or len(query) > MAX_QUERY:
            return self._html(400, self._render(session=session,
                                                error=f"Enter a keyword of 1–{MAX_QUERY} characters."))
        if not self._allow(session):
            return self._html(429, self._render(session=session,
                                                error="Search limit reached for now. Please try again later.",
                                                query=query))
        try:
            posts = await self._search_with(session.token, query)
        except TokenExpired:
            with self._lock:
                self._sessions.pop(sid, None)
            return self._html(401, self._render(
                error="The Threads authorization has expired or was revoked. Please connect again."),
                self._cookie(SESSION_COOKIE, "", 0))
        except Exception as exc:  # noqa: BLE001 — показываем тип ошибки, не детали
            return self._html(502, self._render(session=session, query=query,
                                                error=f"Threads API request failed ({type(exc).__name__})."))
        return self._html(200, self._render(session=session, query=query, posts=posts))

    # --- HTML -----------------------------------------------------------------

    @staticmethod
    def _html(status: int, body: str, *extra: tuple[str, str]) -> Reply:
        return Reply(status, body, (("Cache-Control", "no-store"),) + extra)

    def _render(self, *, session: _Session | None = None, error: str | None = None, query: str | None = None,
                posts: list | None = None) -> str:
        parts = [
            "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>Lead Radar — reviewer demo</title><style>{_STYLE}</style></head><body>",
            "<h1>Lead Radar — reviewer demo</h1>",
            "<p>Lead Radar helps our business account (<b>ФармМост | Тбилиси</b>) manage its presence on Threads: "
            "it finds public posts in which people in Tbilisi ask where a medicine is available, how much it costs "
            "or how to get it delivered, and shows our team aggregated, de-identified daily counts. When the "
            "optional operator mode is enabled, a staff member may open a matching public post and reply to it "
            "<b>manually in the Threads app</b> from our brand account. Lead Radar never posts, replies or sends "
            "messages by itself and does not build profiles of people.</p>",
            "<h2>Step 1 — connect a Threads account</h2>",
        ]
        if error:
            parts.append(f"<p class=\"note\">{escape(error)}</p>")
        if session is not None:
            minutes = max(1, int((session.expires_at - self._clock()).total_seconds() // 60))
            name = f"@{session.username}" if session.username else "your Threads account"
            parts.append(
                f"<p class=\"ok\">Connected as <b>{escape(name)}</b> (threads_basic). The authorization is kept "
                f"only in this server's memory for at most {minutes} more minutes and is never written to disk. "
                f"<form class=\"inline\" method=\"post\" action=\"{PAGE}/logout\">"
                "<button type=\"submit\">Disconnect</button></form></p>")
        elif self.configured:
            parts.append(f"<p><a class=\"btn\" href=\"{PAGE}/connect\">Connect Threads account</a> "
                         f"<span class=\"muted\">requests: {escape(', '.join(SCOPES))}</span></p>")
        else:
            parts.append("<p class=\"muted\">Authorization is not configured on this server.</p>")
        parts.append("<h2>Step 2 — search public posts by keyword</h2>")
        if session is not None:
            parts.append(
                f"<form method=\"post\" action=\"{PAGE}\">"
                f"<p><label>Keyword <input type=\"text\" name=\"q\" maxlength=\"{MAX_QUERY}\" "
                f"value=\"{escape(query or '')}\" placeholder=\"Ozempic Tbilisi\"></label> "
                "<button type=\"submit\">Search</button></p></form>"
                "<p class=\"muted\">The search uses the connected account's authorization "
                "(threads_keyword_search). Results are displayed only and are not stored or logged.</p>"
            )
        else:
            parts.append("<p class=\"muted\">Connect a Threads account first (Step 1). The search then runs with "
                         "that account's own authorization.</p>")
        if posts is not None:
            parts.append(f"<h2>Results for “{escape(query or '')}”: {len(posts)}</h2>")
            if not posts:
                parts.append("<p class=\"muted\">No public posts found. Before approval of threads_keyword_search, "
                             "Threads returns only posts of the connected account.</p>")
            for post in posts[:25]:
                text = scrub_identifiers(str(getattr(post, "text", "") or ""))
                snippet = text[:SNIPPET] + ("…" if len(text) > SNIPPET else "")
                ts = getattr(post, "timestamp", None)
                when = ts.strftime("%Y-%m-%d %H:%M UTC") if isinstance(ts, datetime) else ""
                url = getattr(post, "permalink", None)
                open_link = (f" · <a href=\"{escape(url)}\" target=\"_blank\" rel=\"noopener noreferrer\">"
                             "Open in Threads</a>") if isinstance(url, str) and url.startswith("https://www.threads.") \
                    else ""
                parts.append(f"<div class=\"card\"><div class=\"muted\">{escape(when)}{open_link}</div>"
                             f"<div>{escape(snippet)}</div></div>")
        parts += [
            "<h2>Step 3 — how results are used</h2>",
            "<ul><li>Daily de-identified counts by medicine and request type (availability, price, delivery, "
            "purchase) for Tbilisi; no texts, usernames or post links are stored.</li>"
            "<li>Optional operator mode: a link to a matching public post is delivered as a task to one staff "
            "member in our private Telegram tool and kept for at most 72 hours, so that the staff member can open "
            "the post and reply manually from our brand account; the link is deleted when the task is closed. "
            "Task messages in Telegram contain no post text or medicine name; the post link (a Threads address, "
            "which includes the author's public username) is shown only to the staff member who takes the task.</li>"
            "<li>No automated posting, replying, liking, following or messaging.</li></ul>",
            "<p class=\"muted\"><a href=\"/threads/privacy\">Privacy policy</a> · "
            "<a href=\"/threads/terms\">Terms</a> · "
            "<a href=\"/threads/data-deletion-instructions\">Data deletion</a></p>",
            "</body></html>",
        ]
        return "".join(parts)
