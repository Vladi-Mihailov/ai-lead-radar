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
# Поля публикации, которые можно перечислить в api.fields. Свою публикацию от
# чужой клиент отличает сам по owner.id (сравнение со своим id, id автора не
# хранится). is_reply не допускается: без threads_read_replies Meta отвечает
# на него 403 (код 10), как только выдача не пуста.
ALLOWED_FIELDS = ("id", "text", "timestamp", "media_type")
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
    fields: tuple[str, ...] = ("id", "text", "timestamp", "media_type")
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
    # Приоритетные запросы (конкретные препараты, срочный спрос): опрашиваются
    # чаще — вес умножает приоритет в планировщике.
    priority_queries: dict[str, tuple[str, ...]] = field(default_factory=dict)
    priority_weight: float = 3.0
    # Сценарии Telegram-поиска ai-lead-radar (config/scenarios.yaml), лиды
    # которых относятся к этому направлению — только для фильтра «🔵 Telegram»
    # в статистике раздела (telegram_leads.py). Пусто — сценария нет.
    telegram_scenarios: tuple[str, ...] = ()

    def all_priority_queries(self) -> list[tuple[str, str]]:
        return [(lang, q) for lang, items in self.priority_queries.items() for q in items]

    def all_queries(self) -> list[tuple[str, str]]:
        """[(язык, запрос)] из конфигурации (без запросов по препаратам)."""
        out = []
        for lang, items in self.queries.items():
            for q in items:
                out.append((lang, q))
        return out


# Режим «обсуждения для операторов»: только эти категории спроса (никогда —
# объявления продавцов, опыт применения, медицинские обсуждения).
QUEUE_CATEGORIES = ("PURCHASE_REQUEST", "AVAILABILITY_REQUEST", "DELIVERY_REQUEST", "PRICE_REQUEST")
QUEUE_GEO = ("TBILISI_CONFIRMED",)
_OPERATOR_LABEL_RE = re.compile(r"^[\w .\-№#]{1,32}$")
ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
DELIVERY_BOT = "bot"
DELIVERY_USER_ACCOUNT = "user_account"


@dataclass(frozen=True)
class OperatorQueueConfig:
    """Карточки публичных обсуждений для авторизованных операторов
    (reader/threads_monitor/operator_queue.py). Выключено по умолчанию:
    нужны одобренный публичный поиск и отдельное решение владельца."""
    enabled: bool = False
    direction: str = ""
    operators: tuple[tuple[int, str], ...] = ()
    categories: tuple[str, ...] = QUEUE_CATEGORIES
    geo: tuple[str, ...] = QUEUE_GEO
    max_post_age_hours: int = 48
    take_timeout_minutes: int = 120
    link_ttl_hours: int = 72
    poll_seconds: int = 20
    stats_retention_days: int = 180
    reply_account: str = ""
    # Роли раздела: администраторы (полный доступ к разделу: статистика,
    # Excel, словарь, сбор, состав операторов) — подмножество operators;
    # остальные из operators — операторы (очередь, история, уведомления).
    admins: tuple[int, ...] = ()
    # За сколько минут до автовозврата взятой карточки предупредить взявшего
    # (кнопка «⏳ Продлить»); 0 — без предупреждения.
    warn_before_minutes: int = 15
    # Порог «зависшей» очереди: свободная карточка ждёт дольше — сообщение
    # администраторам (0 — выключено).
    backlog_alert_minutes: int = 30
    # Заголовок карточки: «💊 Медицина | Новое обсуждение №…».
    card_title: str = "💊 Медицина"
    # Демонстрационный режим админ-бота: карточки помечены «🧪 ТЕСТ», кнопки —
    # в отдельном пространстве thd_ (не пересекаются с рабочими thq_).
    test_mode: bool = False
    # Первичное уведомление о новом обсуждении:
    # DELIVERY_BOT — админ-бот сам присылает карточку каждому сотруднику;
    # DELIVERY_USER_ACCOUNT — пользовательский аккаунт ai-lead-radar пишет в те
    # же личные диалоги, куда приходят Telegram-лиды, со ссылкой на карточку
    # в админ-боте (reader/threads_monitor/lead_feed.py); бот карточки сам не
    # рассылает, кнопки, права и статистика — в боте.
    delivery: str = "bot"
    # DELIVERY_USER_ACCOUNT: сообщить ещё раз, когда карточка вернулась в очередь.
    notify_on_return: bool = True
    # @username админ-бота для ссылки на карточку. Пусто — берётся из базы
    # очереди: админ-бот записывает свой username при запуске.
    deep_link_bot: str = ""

    def operator_ids(self) -> tuple[int, ...]:
        return tuple(uid for uid, _ in self.operators)

    def operator_label(self, uid: int) -> str | None:
        for oid, label in self.operators:
            if oid == uid:
                return label
        return None

    def role(self, uid: int) -> str | None:
        """ROLE_ADMIN | ROLE_OPERATOR | None (не участник раздела)."""
        if uid in self.admins:
            return ROLE_ADMIN
        if uid in self.operator_ids():
            return ROLE_OPERATOR
        return None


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
    operator_queue: OperatorQueueConfig = field(default_factory=OperatorQueueConfig)
    # Демо-режим раздела в админ-боте (только администраторам, карточки «🧪 ТЕСТ»).
    admin_panel_demo: bool = False
    # Файл лидов основного Telegram-поиска (app.leads_output_file в config.yaml).
    telegram_leads_file: Path = Path("data/output/leads.jsonl")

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
    priority_queries = {
        str(lang): tuple(str(q).strip() for q in (items or []) if str(q).strip())
        for lang, items in (raw.get("priority_queries") or {}).items()
    }
    try:
        priority_weight = float(raw.get("priority_weight", 3.0))
    except (TypeError, ValueError) as exc:
        raise ThreadsConfigError(f"{did}: priority_weight должен быть числом") from exc
    if not 1.0 <= priority_weight <= 20.0:
        raise ThreadsConfigError(f"{did}: priority_weight — от 1 до 20")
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
        telegram_scenarios=tuple(str(x).strip() for x in raw.get("telegram_scenarios") or [] if str(x).strip()),
        queries=queries,
        daily_report_enabled=bool(daily.get("enabled", False)),
        daily_report_time=time_str,
        daily_report_recipients=daily_recipients,
        alert_recipients=alert_recipients,
        priority_queries=priority_queries,
        priority_weight=priority_weight,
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

    operator_queue = _operator_queue(raw.get("operator_queue") or {}, directions)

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
        admin_panel_demo=bool((raw.get("admin_panel") or {}).get("demo_mode", False)),
        telegram_leads_file=Path((raw.get("admin_panel") or {}).get("telegram_leads_file")
                                 or "data/output/leads.jsonl"),
        directions=directions,
        root=root,
        operator_queue=operator_queue,
    )


def _int_in(raw: dict, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(raw.get(key, default))
    except (TypeError, ValueError) as exc:
        raise ThreadsConfigError(f"operator_queue.{key} должен быть целым числом") from exc
    if not low <= value <= high:
        raise ThreadsConfigError(f"operator_queue.{key}: от {low} до {high}")
    return value


def _operator_queue(raw: dict, directions: tuple[DirectionConfig, ...]) -> OperatorQueueConfig:
    enabled = bool(raw.get("enabled", False))
    operators: list[tuple[int, str]] = []
    admins: list[int] = []
    ops_raw = raw.get("operators") or {}
    if not isinstance(ops_raw, dict):
        raise ThreadsConfigError(
            "operator_queue.operators: словарь {numeric user_id: подпись} или {user_id: {name, role}}"
        )
    for key, value in ops_raw.items():
        try:
            uid = int(key)
        except (TypeError, ValueError) as exc:
            raise ThreadsConfigError(f"operator_queue.operators: id должен быть числом: {key!r}") from exc
        if uid <= 0:
            raise ThreadsConfigError(f"operator_queue.operators: id пользователя Telegram — положительное число: {uid}")
        role = ROLE_OPERATOR
        if isinstance(value, dict):
            label = value.get("name")
            role = str(value.get("role") or ROLE_OPERATOR).strip().lower()
            if role not in (ROLE_ADMIN, ROLE_OPERATOR):
                raise ThreadsConfigError(f"operator_queue.operators[{uid}].role: admin или operator")
        else:
            label = value
        text = str(label or "").strip() or f"Оператор {len(operators) + 1}"
        if not _OPERATOR_LABEL_RE.match(text):
            raise ThreadsConfigError(f"operator_queue.operators[{uid}]: подпись — до 32 букв/цифр")
        operators.append((uid, text))
        if role == ROLE_ADMIN:
            admins.append(uid)
    categories = tuple(str(c) for c in (raw.get("categories") or QUEUE_CATEGORIES))
    bad = sorted(set(categories) - set(QUEUE_CATEGORIES))
    if bad:
        raise ThreadsConfigError(f"operator_queue.categories: только категории спроса {list(QUEUE_CATEGORIES)}, лишние: {bad}")
    geo = tuple(str(g) for g in (raw.get("geo") or QUEUE_GEO))
    if set(geo) - set(QUEUE_GEO):
        raise ThreadsConfigError("operator_queue.geo: только TBILISI_CONFIRMED (география — только Тбилиси)")
    direction = str(raw.get("direction") or "")
    reply_account = str(raw.get("reply_account") or "").strip()
    if reply_account and not re.fullmatch(r"@[A-Za-z0-9._]{1,30}", reply_account):
        raise ThreadsConfigError("operator_queue.reply_account: @username аккаунта бренда")
    delivery = str(raw.get("delivery") or DELIVERY_BOT).strip().lower()
    if delivery not in (DELIVERY_BOT, DELIVERY_USER_ACCOUNT):
        raise ThreadsConfigError(f"operator_queue.delivery: {DELIVERY_BOT} или {DELIVERY_USER_ACCOUNT}")
    deep_link_bot = str(raw.get("deep_link_bot") or "").strip()
    if deep_link_bot and not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", deep_link_bot):
        raise ThreadsConfigError("operator_queue.deep_link_bot: @username админ-бота")
    notify_on_return = raw.get("notify_on_return", True)
    if not isinstance(notify_on_return, bool):
        # строка "false" в YAML — истина для bool(); требуем настоящий true/false
        raise ThreadsConfigError("operator_queue.notify_on_return: true или false")
    cfg = OperatorQueueConfig(
        enabled=enabled,
        direction=direction,
        operators=tuple(operators),
        categories=categories,
        geo=geo,
        max_post_age_hours=_int_in(raw, "max_post_age_hours", 48, 1, 168),
        take_timeout_minutes=_int_in(raw, "take_timeout_minutes", 120, 10, 24 * 60),
        link_ttl_hours=_int_in(raw, "link_ttl_hours", 72, 1, 168),
        poll_seconds=_int_in(raw, "poll_seconds", 20, 5, 600),
        stats_retention_days=_int_in(raw, "stats_retention_days", 180, 7, 730),
        reply_account=reply_account,
        admins=tuple(admins),
        warn_before_minutes=_int_in(raw, "warn_before_minutes", 15, 0, 120),
        backlog_alert_minutes=_int_in(raw, "backlog_alert_minutes", 30, 0, 24 * 60),
        card_title=str(raw.get("card_title", "💊 Медицина") or "").strip()[:40],
        delivery=delivery,
        notify_on_return=notify_on_return,
        deep_link_bot=deep_link_bot.lstrip("@"),
    )
    if cfg.warn_before_minutes and cfg.warn_before_minutes >= cfg.take_timeout_minutes:
        raise ThreadsConfigError("operator_queue.warn_before_minutes: меньше take_timeout_minutes")
    if cfg.link_ttl_hours * 60 < 2 * cfg.take_timeout_minutes:
        # Иначе карточка истекала бы раньше обещанного автовозврата.
        raise ThreadsConfigError("operator_queue.link_ttl_hours: не меньше двух take_timeout_minutes")
    if enabled:
        if not operators:
            raise ThreadsConfigError("operator_queue.enabled: нужен хотя бы один оператор")
        d = next((x for x in directions if x.id == direction), None)
        if d is None or not d.enabled:
            raise ThreadsConfigError("operator_queue.direction: включённое направление из directions")
    return cfg
