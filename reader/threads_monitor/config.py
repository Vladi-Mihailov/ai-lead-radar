"""Загрузка config/threads_directions.yaml.

Отдельно от reader/settings.py намеренно: Threads — самостоятельный
процесс, его конфигурация не должна ломать загрузку настроек существующих
ботов (и наоборот).
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reader.threads_monitor.geo import GEO_CLASSES

VALID_MODES = ("demand_analytics",)
VALID_SEARCH_TYPES = ("RECENT", "TOP")
# is_reply — булев признак ответа (не данные автора): нужен, чтобы свой ответ
# в выдаче не «подтверждал» доступ к чужим публикациям.
ALLOWED_FIELDS = ("id", "text", "timestamp", "media_type", "is_reply")
# id попадает в callback_data кнопок админки (≤ 64 байт) — только [a-z0-9_].
DIRECTION_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class ThreadsConfigError(Exception):
    """Ошибка конфигурации Threads-монитора."""


@dataclass(frozen=True)
class BudgetConfig:
    max_queries: int = 2200
    window_hours: int = 24
    reserve_fraction: float = 0.15

    @property
    def usable(self) -> int:
        return max(1, int(self.max_queries * (1.0 - self.reserve_fraction)))


@dataclass(frozen=True)
class TokenConfig:
    file: Path = Path("data/threads/token.json")
    env_var: str = "THREADS_ACCESS_TOKEN"
    expires_at_env_var: str = "THREADS_TOKEN_EXPIRES_AT"
    refresh_when_days_left: int = 10
    warn_when_days_left: int = 7


@dataclass(frozen=True)
class ApiConfig:
    base_url: str = "https://graph.threads.com"
    api_version: str = "v1.0"
    request_timeout_seconds: float = 20.0
    max_retries: int = 3
    backoff_base_seconds: float = 5.0
    backoff_max_seconds: float = 300.0
    default_rate_limit_pause_seconds: int = 900
    results_per_query: int = 50
    max_pages_per_query: int = 1
    # Ответ ровно в limit публикаций — окно дочитывается запросами с until
    # (каждый — запрос в счёт лимита); если и после стольких дозапросов ответ
    # полный, окно помечается обрезанным (coverage: query_truncated).
    max_window_splits: int = 3
    fields: tuple[str, ...] = ("id", "text", "timestamp", "media_type", "is_reply")
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    token: TokenConfig = field(default_factory=TokenConfig)


@dataclass(frozen=True)
class StorageConfig:
    db_file: Path = Path("data/threads_monitor.db")
    dedup_retention_days: int = 30
    dedup_salt_env_var: str = "THREADS_DEDUP_SALT"
    dedup_salt_file: Path = Path("data/threads/dedup_salt")
    near_duplicate_max_distance: int = 3
    intake_retention_days: int = 90


@dataclass(frozen=True)
class AiConfig:
    enabled: bool = False
    provider: str = "openai"
    model: str = "gpt-5-mini"
    api_key_env_var: str = "OPENAI_API_KEY"
    max_calls_per_day: int = 300
    max_input_chars: int = 400
    timeout_seconds: float = 15.0
    price_per_1m_input_usd: float = 0.25
    price_per_1m_output_usd: float = 2.0
    confidence_cutoff: int = 70
    # gpt-5*: рассуждения тарифицируются как выходные токены; для короткой
    # классификации достаточно minimal. Пусто — параметр не передаётся.
    reasoning_effort: str = "minimal"


@dataclass(frozen=True)
class NotificationsConfig:
    transport: str = "log"
    bot_token_env_var: str = "THREADS_NOTIFY_BOT_TOKEN"
    allowed_recipient_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class DirectionConfig:
    id: str
    title: str
    enabled: bool
    mode: str
    lexicon_file: Path | None
    languages: tuple[str, ...]
    target_place: str | None
    target_country: str | None
    count_in_main_stats: tuple[str, ...]
    relevance_threshold: int
    poll_interval_minutes: int
    budget_share: float
    search_type: str
    include_product_queries: bool
    queries: dict[str, tuple[str, ...]]
    daily_report_enabled: bool
    daily_report_time: str
    daily_report_recipients: tuple[int, ...]
    alert_recipients: tuple[int, ...]

    def all_queries(self) -> list[tuple[str, str]]:
        """[(язык, запрос)] из конфигурации (без запросов по препаратам)."""
        out = []
        for lang, items in self.queries.items():
            for q in items:
                out.append((lang, q))
        return out


@dataclass(frozen=True)
class ThreadsMonitorConfig:
    api: ApiConfig
    storage: StorageConfig
    ai: AiConfig
    notifications: NotificationsConfig
    timezone: str
    tick_seconds: float
    geo_file: Path
    admin_panel_enabled: bool
    directions: tuple[DirectionConfig, ...]
    root: Path

    def direction(self, direction_id: str) -> DirectionConfig | None:
        for d in self.directions:
            if d.id == direction_id:
                return d
        return None

    def enabled_directions(self) -> list[DirectionConfig]:
        return [d for d in self.directions if d.enabled]

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else self.root / path


def _ids(values) -> tuple[int, ...]:
    out = []
    for v in values or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError) as exc:
            raise ThreadsConfigError(f"Получатель должен быть numeric user_id: {v!r}") from exc
    return tuple(out)


def _direction(raw: dict, allowed: tuple[int, ...]) -> DirectionConfig:
    did = str(raw.get("id") or "").strip()
    if not DIRECTION_ID_RE.match(did):
        raise ThreadsConfigError(f"Некорректный id направления (нужно [a-z0-9_], до 40): {raw.get('id')!r}")
    mode = str(raw.get("mode") or "demand_analytics")
    if mode not in VALID_MODES:
        raise ThreadsConfigError(f"{did}: неизвестный mode {mode!r}")
    enabled = bool(raw.get("enabled", False))
    lexicon = raw.get("lexicon_file")
    if enabled and not lexicon:
        raise ThreadsConfigError(f"{did}: включённому направлению нужен lexicon_file")
    geo = raw.get("geo") or {}
    count = tuple(geo.get("count_in_main_stats") or ())
    for g in count:
        if g not in GEO_CLASSES:
            raise ThreadsConfigError(f"{did}: неизвестный класс географии {g!r}")
    search_type = str(raw.get("search_type") or "RECENT").upper()
    if search_type not in VALID_SEARCH_TYPES:
        raise ThreadsConfigError(f"{did}: search_type должен быть RECENT или TOP")
    threshold = int(raw.get("relevance_threshold", 60))
    if not 0 <= threshold <= 100:
        raise ThreadsConfigError(f"{did}: relevance_threshold вне 0..100")
    share = float(raw.get("budget_share", 0.0))
    if not 0.0 <= share <= 1.0:
        raise ThreadsConfigError(f"{did}: budget_share вне 0..1")
    notifications = raw.get("notifications") or {}
    daily = notifications.get("daily_report") or {}
    alerts = notifications.get("collector_alerts") or {}
    daily_recipients = _ids(daily.get("recipients"))
    alert_recipients = _ids(alerts.get("recipients"))
    for rid in daily_recipients + alert_recipients:
        if rid not in allowed:
            raise ThreadsConfigError(
                f"{did}: получатель {rid} не входит в notifications.allowed_recipient_ids"
            )
    time_str = str(daily.get("time") or "09:00")
    try:
        hh, mm = (int(x) for x in time_str.split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except Exception as exc:
        raise ThreadsConfigError(f"{did}: daily_report.time должен быть ЧЧ:ММ") from exc
    queries = {
        str(lang): tuple(str(q).strip() for q in (items or []) if str(q).strip())
        for lang, items in (raw.get("queries") or {}).items()
    }
    return DirectionConfig(
        id=did,
        title=str(raw.get("title") or did),
        enabled=enabled,
        mode=mode,
        lexicon_file=Path(lexicon) if lexicon else None,
        languages=tuple(raw.get("languages") or ()),
        target_place=geo.get("target_place"),
        target_country=geo.get("target_country"),
        count_in_main_stats=count,
        relevance_threshold=threshold,
        poll_interval_minutes=max(1, int(raw.get("poll_interval_minutes", 10))),
        budget_share=share,
        search_type=search_type,
        include_product_queries=bool(raw.get("include_product_queries", False)),
        queries=queries,
        daily_report_enabled=bool(daily.get("enabled", False)),
        daily_report_time=time_str,
        daily_report_recipients=daily_recipients,
        alert_recipients=alert_recipients,
    )


def load_threads_config(path: Path | str, *, root: Path | None = None) -> ThreadsMonitorConfig:
    path = Path(path)
    if not path.exists():
        raise ThreadsConfigError(f"Файл конфигурации Threads не найден: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    root = root or path.resolve().parent.parent

    api_raw = raw.get("api") or {}
    budget_raw = api_raw.get("keyword_search_budget") or {}
    token_raw = api_raw.get("token") or {}
    budget = BudgetConfig(
        max_queries=int(budget_raw.get("max_queries", 2200)),
        window_hours=int(budget_raw.get("window_hours", 24)),
        reserve_fraction=float(budget_raw.get("reserve_fraction", 0.15)),
    )
    if budget.max_queries <= 0 or budget.window_hours <= 0 or not 0 <= budget.reserve_fraction < 1:
        raise ThreadsConfigError("api.keyword_search_budget: некорректные значения")
    fields = tuple(str(f) for f in (api_raw.get("fields") or ALLOWED_FIELDS))
    extra = sorted(set(fields) - set(ALLOWED_FIELDS))
    if extra:
        # Белый список: автор, ссылки, цитаты и репосты не запрашиваются вовсе.
        raise ThreadsConfigError(
            f"api.fields: допустимы только {list(ALLOWED_FIELDS)}, лишние: {extra}"
        )
    if "id" not in fields or "text" not in fields:
        raise ThreadsConfigError("api.fields должен содержать id и text")
    limit = int(api_raw.get("results_per_query", 50))
    if not 1 <= limit <= 100:
        raise ThreadsConfigError("api.results_per_query: 1..100 (максимум API — 100)")
    api = ApiConfig(
        base_url=str(api_raw.get("base_url") or "https://graph.threads.com").rstrip("/"),
        api_version=str(api_raw.get("api_version") or "v1.0"),
        request_timeout_seconds=float(api_raw.get("request_timeout_seconds", 20)),
        max_retries=int(api_raw.get("max_retries", 3)),
        backoff_base_seconds=float(api_raw.get("backoff_base_seconds", 5)),
        backoff_max_seconds=float(api_raw.get("backoff_max_seconds", 300)),
        default_rate_limit_pause_seconds=int(api_raw.get("default_rate_limit_pause_seconds", 900)),
        results_per_query=limit,
        max_pages_per_query=max(1, int(api_raw.get("max_pages_per_query", 1))),
        max_window_splits=max(0, int(api_raw.get("max_window_splits", 3))),
        fields=fields,
        budget=budget,
        token=TokenConfig(
            file=Path(token_raw.get("file") or "data/threads/token.json"),
            env_var=str(token_raw.get("env_var") or "THREADS_ACCESS_TOKEN"),
            expires_at_env_var=str(token_raw.get("expires_at_env_var") or "THREADS_TOKEN_EXPIRES_AT"),
            refresh_when_days_left=int(token_raw.get("refresh_when_days_left", 10)),
            warn_when_days_left=int(token_raw.get("warn_when_days_left", 7)),
        ),
    )

    storage_raw = raw.get("storage") or {}
    storage = StorageConfig(
        db_file=Path(storage_raw.get("db_file") or "data/threads_monitor.db"),
        dedup_retention_days=int(storage_raw.get("dedup_retention_days", 30)),
        dedup_salt_env_var=str(storage_raw.get("dedup_salt_env_var") or "THREADS_DEDUP_SALT"),
        dedup_salt_file=Path(storage_raw.get("dedup_salt_file") or "data/threads/dedup_salt"),
        near_duplicate_max_distance=int(storage_raw.get("near_duplicate_max_distance", 3)),
        intake_retention_days=int(storage_raw.get("intake_retention_days", 90)),
    )

    ai_raw = raw.get("ai") or {}
    ai = AiConfig(
        enabled=bool(ai_raw.get("enabled", False)),
        provider=str(ai_raw.get("provider") or "openai"),
        model=str(ai_raw.get("model") or "gpt-5-mini"),
        api_key_env_var=str(ai_raw.get("api_key_env_var") or "OPENAI_API_KEY"),
        max_calls_per_day=int(ai_raw.get("max_calls_per_day", 300)),
        max_input_chars=int(ai_raw.get("max_input_chars", 400)),
        timeout_seconds=float(ai_raw.get("timeout_seconds", 15)),
        price_per_1m_input_usd=float(ai_raw.get("price_per_1m_input_usd", 0.25)),
        price_per_1m_output_usd=float(ai_raw.get("price_per_1m_output_usd", 2.0)),
        confidence_cutoff=int(ai_raw.get("confidence_cutoff", 70)),
        reasoning_effort=str(ai_raw.get("reasoning_effort", "minimal") or ""),
    )
    if ai.provider != "openai":
        raise ThreadsConfigError("ai.provider: поддерживается только openai (как в lead_ai)")

    notif_raw = raw.get("notifications") or {}
    notifications = NotificationsConfig(
        transport=str(notif_raw.get("transport") or "log"),
        bot_token_env_var=str(notif_raw.get("bot_token_env_var") or "THREADS_NOTIFY_BOT_TOKEN"),
        allowed_recipient_ids=_ids(notif_raw.get("allowed_recipient_ids")),
    )
    if notifications.transport not in ("log", "bot_api"):
        raise ThreadsConfigError("notifications.transport: log или bot_api")

    directions = tuple(_direction(d, notifications.allowed_recipient_ids) for d in raw.get("directions") or [])
    ids = [d.id for d in directions]
    if len(ids) != len(set(ids)):
        raise ThreadsConfigError("Повторяющиеся id направлений")
    share = sum(d.budget_share for d in directions if d.enabled)
    if share > 1.0 + 1e-9:
        raise ThreadsConfigError(f"Сумма budget_share включённых направлений {share:.2f} > 1")

    scheduler = raw.get("scheduler") or {}
    return ThreadsMonitorConfig(
        api=api,
        storage=storage,
        ai=ai,
        notifications=notifications,
        timezone=str(scheduler.get("timezone") or "Asia/Tbilisi"),
        tick_seconds=float(scheduler.get("tick_seconds", 30)),
        geo_file=Path(raw.get("geo_file") or "config/threads/geo.yaml"),
        admin_panel_enabled=bool((raw.get("admin_panel") or {}).get("enabled", False)),
        directions=directions,
        root=root,
    )
