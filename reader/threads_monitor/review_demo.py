"""Страница для проверяющего Meta (App Review): /threads/review.

Что показывает (UI на английском — требование App Review):
1. «Connect Threads account» — ссылка на окно авторизации Threads с теми же
   разрешениями (threads_basic, threads_keyword_search): ревьюер видит, какие
   права запрашиваются;
2. поиск по ключевому слову от имени бизнес-аккаунта (токен владельца на
   сервере) и список найденных ПУБЛИЧНЫХ публикаций: время, фрагмент текста
   и «Open in Threads» — только отображение, НИЧЕГО не сохраняется и не
   логируется (ни запрос, ни результаты);
3. как это используется: агрегированная обезличенная статистика и ручная
   работа операторов.

Защита квоты и от посторонних: страница поиска работает только при
заданном коде доступа (env THREADS_REVIEW_ACCESS_CODE, передаётся
ревьюеру в инструкции App Review), запрос — POST, код сверяется
compare_digest; лимиты — 20 поисков в час и 100 в сутки на процесс; длина
запроса ≤ 60 символов. Без кода страница показывает описание, поиск выключен.
"""

import hmac
import secrets
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, urlencode

from reader.threads_monitor.anonymize import scrub_identifiers

AUTHORIZE_URL = "https://threads.net/oauth/authorize"
SCOPES = ("threads_basic", "threads_keyword_search")
MAX_QUERY = 60
PER_HOUR = 20
PER_DAY = 100
SNIPPET = 280

Search = Callable[[str], Awaitable[list]]

_STYLE = (
    "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:820px;margin:2rem auto;"
    "padding:0 1rem;line-height:1.5;color:#1c1c1c}h1{font-size:1.5rem}h2{font-size:1.1rem;margin-top:1.6rem}"
    ".card{border:1px solid #ddd;border-radius:8px;padding:.6rem .8rem;margin:.5rem 0}"
    ".muted{color:#666;font-size:.9rem}.note{background:#fff6d6;border:1px solid #e8d48a;padding:.6rem .8rem}"
    "input[type=text],input[type=password]{padding:.4rem;width:16rem}button,.btn{padding:.45rem .9rem}"
)


class ReviewDemo:
    def __init__(self, *, search: Search | None, access_code: str, app_id: str, redirect_uri: str,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 per_hour: int = PER_HOUR, per_day: int = PER_DAY):
        self._search = search
        self._code = access_code or ""
        self._app_id = app_id or ""
        self._redirect = redirect_uri or ""
        self._clock = clock
        self._per_hour = per_hour
        self._per_day = per_day
        self._calls: deque[datetime] = deque()
        # state окна авторизации со страницы ревьюера подписан ключом процесса:
        # колбэк узнаёт его и НЕ сохраняет код (токен проверяющего не нужен).
        self._state_key = secrets.token_bytes(32)

    @property
    def search_enabled(self) -> bool:
        return bool(self._code) and self._search is not None

    def review_state(self) -> str:
        nonce = secrets.token_hex(8)
        sig = hmac.new(self._state_key, nonce.encode(), "sha256").hexdigest()[:24]
        return f"rv.{nonce}.{sig}"

    def is_review_state(self, state: str) -> bool:
        parts = (state or "").split(".")
        if len(parts) != 3 or parts[0] != "rv":
            return False
        expected = hmac.new(self._state_key, parts[1].encode(), "sha256").hexdigest()[:24]
        return hmac.compare_digest(parts[2].encode(), expected.encode())

    def authorize_link(self) -> str | None:
        if not self._app_id or not self._redirect:
            return None
        return AUTHORIZE_URL + "?" + urlencode({
            "client_id": self._app_id, "redirect_uri": self._redirect, "scope": ",".join(SCOPES),
            "response_type": "code", "state": self.review_state(),
        })

    def _allow(self) -> bool:
        now = self._clock()
        while self._calls and now - self._calls[0] > timedelta(days=1):
            self._calls.popleft()
        last_hour = sum(1 for t in self._calls if now - t <= timedelta(hours=1))
        if last_hour >= self._per_hour or len(self._calls) >= self._per_day:
            return False
        self._calls.append(now)
        return True

    def page(self) -> tuple[int, str]:
        return 200, self._render()

    async def submit(self, body: bytes) -> tuple[int, str]:
        params = parse_qs(body.decode("utf-8", "replace"), max_num_fields=4)
        code = (params.get("code") or [""])[0]
        query = " ".join((params.get("q") or [""])[0].split())
        if not self.search_enabled:
            return 403, self._render(error="Search is disabled on this server.")
        if not hmac.compare_digest(code.encode(), self._code.encode()):
            return 403, self._render(error="Invalid access code.")
        if not query or len(query) > MAX_QUERY:
            return 400, self._render(error=f"Enter a keyword of 1–{MAX_QUERY} characters.", code=code)
        if not self._allow():
            return 429, self._render(error="Search limit reached for now. Please try again later.", code=code)
        try:
            posts = await self._search(query)
        except Exception as exc:  # noqa: BLE001 — показываем тип ошибки, не детали
            return 502, self._render(error=f"Threads API request failed ({type(exc).__name__}).", code=code,
                                     query=query)
        return 200, self._render(code=code, query=query, posts=posts)

    def _render(self, *, error: str | None = None, code: str = "", query: str | None = None,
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
        link = self.authorize_link()
        if link:
            parts.append(f"<p><a class=\"btn\" href=\"{escape(link)}\">Connect Threads account</a> "
                         f"<span class=\"muted\">requests: {escape(', '.join(SCOPES))}</span></p>")
        else:
            parts.append("<p class=\"muted\">Authorization link is not configured on this server.</p>")
        parts.append("<h2>Step 2 — search public posts by keyword</h2>")
        if error:
            parts.append(f"<p class=\"note\">{escape(error)}</p>")
        if self.search_enabled:
            parts.append(
                "<form method=\"post\" action=\"/threads/review\">"
                f"<p><label>Access code <input type=\"password\" name=\"code\" value=\"{escape(code)}\" "
                "autocomplete=\"off\"></label></p>"
                f"<p><label>Keyword <input type=\"text\" name=\"q\" maxlength=\"{MAX_QUERY}\" "
                f"value=\"{escape(query or '')}\" placeholder=\"Ozempic Tbilisi\"></label> "
                "<button type=\"submit\">Search</button></p></form>"
                "<p class=\"muted\">Results are displayed only and are not stored or logged.</p>"
            )
        else:
            parts.append("<p class=\"muted\">Search is available to reviewers with the access code provided in "
                         "the App Review instructions.</p>")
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
            "<li>Optional operator mode: a link to a matching public post is kept for at most 72 hours so that a "
            "staff member can open it and reply manually from our brand account; the link is deleted when the "
            "task is closed.</li>"
            "<li>No automated posting, replying, liking, following or messaging.</li></ul>",
            "<p class=\"muted\"><a href=\"/threads/privacy\">Privacy policy</a> · "
            "<a href=\"/threads/terms\">Terms</a> · "
            "<a href=\"/threads/data-deletion-instructions\">Data deletion</a></p>",
            "</body></html>",
        ]
        return "".join(parts)
