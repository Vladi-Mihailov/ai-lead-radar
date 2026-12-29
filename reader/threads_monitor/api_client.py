"""Клиент официального Threads API (только чтение: keyword search + refresh).

- GET /{version}/keyword_search: q, search_type (RECENT|TOP), search_mode
  KEYWORD, since (unix), limit ≤ 100, fields. Запрашиваются ТОЛЬКО поля из
  api.fields (по умолчанию id,text,timestamp,media_type) и owner — username
  и permalink не запрашиваются вовсе (permalink — только в режиме очереди).
- owner ({id} автора) нужен только чтобы отличить свою публикацию (и свой
  ответ) от чужой: id сравнивается с id владельца токена (GET /me, лениво,
  один раз на клиент) и сразу отбрасывается — в ThreadsPost только is_own.
- is_reply НЕ запрашивается: без threads_read_replies Meta отвечает на него
  403 (код 10), как только в выдаче есть хоть одна публикация (проверено
  29.12.2026 на настоящем API).
- Токен передаётся заголовком Authorization: Bearer (документировано Meta),
  а не в URL, поэтому не попадает в логи httpx/исключений.
- Ошибки: 429 и коды Graph 4/17/32/613 → ThreadsRateLimited (с Retry-After,
  если он есть); 401/код 190 → ThreadsTokenInvalid; коды 10/200–299 →
  ThreadsPermissionMissing; 5xx/сеть → повторы с экспоненциальной паузой,
  затем ThreadsTransientError; прочие 4xx → ThreadsApiError.
- Пагинация для keyword_search не задокументирована: если в ответе есть
  paging.cursors.after, читаем следующую страницу (не больше
  max_pages_per_query); иначе одна страница.
- Ответ размером ровно limit (at_limit) значит: в окне since…until могли
  остаться более старые публикации. Сборщик тогда дозапрашивает окно с
  until = самая старая полученная публикация (см. jobs.py), а не считает
  окно прочитанным.
- own_post_ids(): GET /me/threads?fields=id (разрешение threads_basic) —
  только id собственных публикаций для проверки прав (coverage.py); в БД
  не пишутся.

Сырые ответы и тексты ошибок не логируются (могут содержать текст
публикаций); в лог — только статус и код.
"""

import asyncio
import email.utils
import json
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from reader.threads_monitor.config import ApiConfig
from reader.threads_monitor.processor import ThreadsPost

logger = logging.getLogger(__name__)

# httpx пишет URL каждого запроса на INFO. В URL нет токена (он в заголовке),
# но есть текст поискового запроса и, для refresh, токен — глушим.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

MIN_SINCE = 1688540400  # нижняя граница since по документации keyword_search
RATE_LIMIT_CODES = frozenset({4, 17, 32, 613})
TOKEN_CODES = frozenset({190})
PERMISSION_CODES = frozenset({10} | set(range(200, 300)))
TRANSIENT_CODES = frozenset({1, 2})


class ThreadsApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class ThreadsRateLimited(ThreadsApiError):
    def __init__(self, message: str, *, retry_after: float | None, status: int | None = None, code: int | None = None):
        super().__init__(message, status=status, code=code)
        self.retry_after = retry_after


class ThreadsTokenInvalid(ThreadsApiError):
    pass


class ThreadsPermissionMissing(ThreadsApiError):
    pass


class ThreadsTransientError(ThreadsApiError):
    pass


@dataclass
class SearchResult:
    posts: list[ThreadsPost]
    pages: int
    http_calls: int
    usage_percent: float | None = None
    raw_items: int = 0
    paging_seen: bool = False
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    limit: int = 0
    at_limit: bool = False


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    now = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - now).total_seconds())


def parse_usage_header(headers: httpx.Headers) -> float | None:
    """X-App-Usage / X-Business-Use-Case-Usage (Graph): максимум процентов."""
    best = None
    for name in ("x-app-usage", "x-business-use-case-usage"):
        raw = headers.get(name)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key in ("call_count", "total_cputime", "total_time") and isinstance(value, (int, float)):
                        best = value if best is None else max(best, value)
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)
    return float(best) if best is not None else None


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return datetime.strptime(value, fmt).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _error_payload(response: httpx.Response) -> tuple[int | None, int | None, str]:
    try:
        data = response.json()
    except ValueError:
        return None, None, ""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return None, None, ""
    code = error.get("code")
    sub = error.get("error_subcode")
    etype = str(error.get("type") or "")
    return (int(code) if isinstance(code, int) else None), (int(sub) if isinstance(sub, int) else None), etype


class ThreadsApiClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        cfg: ApiConfig,
        token_provider: Callable[[], str | None],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        with_permalink: bool = False,
    ):
        self._http = http
        self._cfg = cfg
        self._token = token_provider
        self._sleep = sleep
        # Только режим очереди операторов: поле permalink в keyword_search
        # (в обычном режиме ссылки не запрашиваются вовсе).
        self._with_permalink = with_permalink
        self._own_id: str | None = None
        self._own_id_loaded = False

    @property
    def base(self) -> str:
        return f"{self._cfg.base_url}/{self._cfg.api_version}"

    def _raise_for(self, response: httpx.Response) -> None:
        status = response.status_code
        code, _sub, _etype = _error_payload(response)
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        if status == 429 or (code in RATE_LIMIT_CODES):
            raise ThreadsRateLimited("rate limited", retry_after=retry_after, status=status, code=code)
        if status == 401 or code in TOKEN_CODES:
            raise ThreadsTokenInvalid("token invalid or expired", status=status, code=code)
        if code in PERMISSION_CODES or status == 403:
            raise ThreadsPermissionMissing("permission missing", status=status, code=code)
        if status >= 500 or code in TRANSIENT_CODES:
            raise ThreadsTransientError("transient API error", status=status, code=code)
        raise ThreadsApiError("API error", status=status, code=code)

    async def _get(self, url: str, params: dict, *, auth: bool = True) -> httpx.Response:
        attempt = 0
        while True:
            attempt += 1
            headers = {}
            if auth:
                token = self._token()
                if not token:
                    raise ThreadsTokenInvalid("token not configured")
                headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._http.get(
                    url, params=params, headers=headers, timeout=self._cfg.request_timeout_seconds,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt > self._cfg.max_retries:
                    logger.warning("threads api: сеть недоступна после %d попыток (%s)", attempt, type(exc).__name__)
                    raise ThreadsTransientError("network error") from None
                await self._sleep(self._backoff(attempt))
                continue
            if response.status_code < 400:
                code, _sub, _ = _error_payload(response)
                if code is None:
                    return response
            try:
                self._raise_for(response)
            except ThreadsTransientError:
                if attempt > self._cfg.max_retries:
                    logger.warning("threads api: временная ошибка после %d попыток (status=%s)", attempt, response.status_code)
                    raise
                await self._sleep(self._backoff(attempt))
                continue

    def _backoff(self, attempt: int) -> float:
        base = self._cfg.backoff_base_seconds * (2 ** (attempt - 1))
        return min(self._cfg.backoff_max_seconds, base) * (0.8 + 0.4 * random.random())

    async def own_user_id(self) -> str | None:
        """id владельца токена (GET /me?fields=id, threads_basic); один раз на клиент.
        Ошибка прав — None (тогда is_own неизвестен), токен/сеть — исключение."""
        if not self._own_id_loaded:
            try:
                response = await self._get(f"{self.base}/me", {"fields": "id"})
            except ThreadsPermissionMissing:
                self._own_id_loaded = True
                return None
            try:
                payload = json.loads(response.text, parse_int=str)
            except ValueError:
                payload = {}
            value = payload.get("id") if isinstance(payload, dict) else None
            self._own_id = str(value) if value not in (None, "") else None
            self._own_id_loaded = True
        return self._own_id

    async def _is_own(self, item: dict) -> bool | None:
        owner = item.get("owner")
        owner_id = owner.get("id") if isinstance(owner, dict) else None
        if owner_id in (None, ""):
            return None
        own = await self.own_user_id()
        return None if own is None else str(owner_id) == own

    def _search_fields(self, base: tuple[str, ...]) -> str:
        fields = [f for f in base if f != "is_reply"]
        if "owner" not in fields:
            fields.append("owner")
        return ",".join(fields)

    async def keyword_search(
        self, query: str, *, search_type: str = "RECENT", since: int | None = None, limit: int | None = None,
        until: int | None = None,
    ) -> SearchResult:
        page_limit = min(100, limit or self._cfg.results_per_query)
        params = {
            "q": query,
            "search_type": search_type,
            "search_mode": "KEYWORD",
            "fields": self._search_fields(self._cfg.fields + (("permalink",) if self._with_permalink else ())),
            "limit": str(page_limit),
        }
        if since is not None:
            params["since"] = str(max(MIN_SINCE, int(since)))
        if until is not None:
            params["until"] = str(max(MIN_SINCE, int(until)))
        result = SearchResult(posts=[], pages=0, http_calls=0, limit=page_limit)
        url = f"{self.base}/keyword_search"
        while True:
            response = await self._get(url, params)
            result.http_calls += 1
            result.pages += 1
            usage = parse_usage_header(response.headers)
            if usage is not None:
                result.usage_percent = usage if result.usage_percent is None else max(result.usage_percent, usage)
            try:
                payload = response.json()
            except ValueError:
                raise ThreadsTransientError("invalid JSON", status=response.status_code) from None
            items = payload.get("data") if isinstance(payload, dict) else None
            for item in items or []:
                result.raw_items += 1
                if not isinstance(item, dict):
                    result.skipped += 1
                    continue
                post_id = str(item.get("id") or "")
                text = item.get("text")
                timestamp = parse_timestamp(item.get("timestamp"))
                if not post_id or not isinstance(text, str) or timestamp is None:
                    result.skipped += 1
                    continue
                link = item.get("permalink") if self._with_permalink else None
                result.posts.append(ThreadsPost(
                    id=post_id, text=text, timestamp=timestamp, media_type=item.get("media_type"),
                    is_own=await self._is_own(item),
                    permalink=link if isinstance(link, str) else None,
                ))
            paging = payload.get("paging") if isinstance(payload, dict) else None
            after = None
            if isinstance(paging, dict):
                result.paging_seen = True
                cursors = paging.get("cursors") or {}
                after = cursors.get("after") if isinstance(cursors, dict) else None
            if not after or result.pages >= self._cfg.max_pages_per_query or not items:
                # Последняя прочитанная страница полная — в окне могли остаться
                # публикации старше (курсора нет или страниц больше не читаем).
                result.at_limit = len(items or []) >= page_limit
                return result
            params = dict(params, after=str(after))

    async def own_post_ids(self, *, max_pages: int = 3) -> set[str]:
        """id собственных публикаций владельца токена (только поле id)."""
        ids, _complete = await self.own_posts_scan(max_pages=max_pages)
        return ids

    async def own_posts_scan(self, *, max_pages: int = 20) -> tuple[set[str], bool]:
        """(id своих публикаций верхнего уровня, прочитан ли список до конца).
        Ответы (replies) в /me/threads не входят."""
        url = f"{self.base}/me/threads"
        params = {"fields": "id", "limit": "100"}
        out: set[str] = set()
        for _ in range(max_pages):
            response = await self._get(url, params)
            payload = response.json() if response.content else {}
            for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
                if isinstance(item, dict) and item.get("id"):
                    out.add(str(item["id"]))
            paging = payload.get("paging") if isinstance(payload, dict) else None
            after = ((paging or {}).get("cursors") or {}).get("after") if isinstance(paging, dict) else None
            if not after:
                return out, True
            params = dict(params, after=str(after))
        return out, False

    async def own_posts_since(self, since: int, *, max_pages: int = 3) -> tuple[set[str], bool]:
        """Свои публикации верхнего уровня новее since (unix): 1–3 лёгких
        вызова /me/threads. Нужен, чтобы своя свежая публикация в выдаче не
        была принята за чужую (полный список читается раз в сутки)."""
        url = f"{self.base}/me/threads"
        params = {"fields": "id", "limit": "100", "since": str(int(since))}
        out: set[str] = set()
        for _ in range(max_pages):
            response = await self._get(url, params)
            payload = response.json() if response.content else {}
            for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
                if isinstance(item, dict) and item.get("id"):
                    out.add(str(item["id"]))
            paging = payload.get("paging") if isinstance(payload, dict) else None
            after = ((paging or {}).get("cursors") or {}).get("after") if isinstance(paging, dict) else None
            if not after:
                return out, True
            params = dict(params, after=str(after))
        return out, False

    async def search_ids(self, query: str, *, search_type: str = "RECENT", limit: int = 25
                         ) -> tuple[list[tuple[str, bool | None]], float | None]:
        """Для проверки прав: только (id, is_own) из keyword_search — без
        текста и ссылок; owner.id сравнивается со своим id и отбрасывается.
        Одна страница = один запрос в счёт лимита."""
        params = {"q": query, "search_type": search_type, "search_mode": "KEYWORD",
                  "fields": "id,owner", "limit": str(min(100, limit))}
        response = await self._get(f"{self.base}/keyword_search", params)
        try:
            payload = response.json()
        except ValueError:
            raise ThreadsTransientError("invalid JSON", status=response.status_code) from None
        out: list[tuple[str, bool | None]] = []
        for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
            if isinstance(item, dict) and item.get("id"):
                out.append((str(item["id"]), await self._is_own(item)))
        return out, parse_usage_header(response.headers)

    async def refresh_long_lived_token(self, token: str) -> tuple[str, int]:
        """GET /refresh_access_token?grant_type=th_refresh_token — токену
        должно быть ≥ 24 ч и он не должен истечь (документация Meta)."""
        url = f"{self._cfg.base_url}/refresh_access_token"
        response = await self._get(
            url, {"grant_type": "th_refresh_token", "access_token": token}, auth=False,
        )
        data = response.json()
        new_token = data.get("access_token")
        expires_in = data.get("expires_in")
        if not isinstance(new_token, str) or not isinstance(expires_in, (int, float)):
            raise ThreadsApiError("unexpected refresh response")
        return new_token, int(expires_in)
