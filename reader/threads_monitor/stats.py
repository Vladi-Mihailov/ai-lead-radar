"""Аналитика обезличенного спроса за период.

«Всего запросов» = публикации класса спроса (покупка/наличие/доставка/цена)
с географией из count_in_main_stats направления (TBILISI_CONFIRMED) и
relevance ≥ порога — флаг counted в thr_events.

Одна публикация с несколькими препаратами = один запрос спроса и по одному
упоминанию каждого препарата (thr_event_products), поэтому сумма по
препаратам может быть больше «Всего запросов»; доля препарата = его
упоминания / число запросов спроса.

Методика: это ОБНАРУЖЕННЫЙ через поиск Threads спрос, а не оценка всего
рынка (поиск видит только публичные публикации и только то, что вернул
API на наши запросы).
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from reader.threads_monitor.storage import ThreadsRepository, day_range

PERIODS = {
    "today": "Сегодня",
    "yesterday": "Вчера",
    "7d": "7 дней",
    "30d": "30 дней",
    "90d": "90 дней",
}
DEMAND_TYPES = ("availability", "purchase", "delivery", "price")
DEMAND_TYPE_LABELS = {
    "availability": "Поиск наличия",
    "purchase": "Покупка",
    "delivery": "Доставка",
    "price": "Цена",
}


@dataclass(frozen=True)
class Period:
    key: str
    label: str
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def previous(self) -> "Period":
        length = timedelta(days=self.days)
        return Period(f"prev_{self.key}", f"пред. {self.label}", self.start - length, self.start - timedelta(days=1))


def resolve_period(key: str, today: date, *, custom: tuple[date, date] | None = None) -> Period:
    if key == "today":
        return Period(key, PERIODS[key], today, today)
    if key == "yesterday":
        y = today - timedelta(days=1)
        return Period(key, PERIODS[key], y, y)
    if key in ("7d", "30d", "90d"):
        n = int(key[:-1])
        return Period(key, PERIODS[key], today - timedelta(days=n - 1), today)
    if key == "custom" and custom is not None:
        start, end = custom
        if end < start:
            start, end = end, start
        return Period(key, f"{start:%d.%m.%Y}–{end:%d.%m.%Y}", start, end)
    raise ValueError(f"Неизвестный период {key!r}")


def parse_custom_period(text: str) -> tuple[date, date] | None:
    """«01.12.2026-15.12.2026» / «01.12.2026 15.12.2026» / одна дата."""
    import re
    found = re.findall(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text or "")
    try:
        dates = [date(int(y), int(m), int(d)) for d, m, y in found]
    except ValueError:
        return None
    if len(dates) == 1:
        return dates[0], dates[0]
    if len(dates) == 2:
        return (min(dates), max(dates))
    return None


@dataclass
class PeriodSummary:
    period: Period
    processed: int = 0
    demand_total: int = 0
    by_type: Counter = field(default_factory=Counter)
    products: Counter = field(default_factory=Counter)
    languages: Counter = field(default_factory=Counter)
    categories: Counter = field(default_factory=Counter)
    geo: Counter = field(default_factory=Counter)
    demand_possible_geo: int = 0
    demand_unknown_geo: int = 0
    demand_other_city: int = 0
    seller_ads: int = 0
    stage_ai: int = 0
    new_terms: list = field(default_factory=list)
    api_requests: int = 0
    api_nonempty: int = 0
    api_errors: int = 0
    api_rate_limited: int = 0
    duplicates: int = 0
    ai_calls: int = 0
    ai_cost_usd: float = 0.0

    def product_share(self, product: str) -> float:
        return self.products[product] / self.demand_total if self.demand_total else 0.0


def summarize(repo: ThreadsRepository, direction: str, period: Period, *, min_term_occurrences: int = 2) -> PeriodSummary:
    s = PeriodSummary(period=period)
    start, end = period.start.isoformat(), period.end.isoformat()
    for e in repo.events(direction, start, end):
        s.processed += 1
        s.categories[e["category"]] += 1
        s.geo[e["geo"]] += 1
        if e["stage"] == "ai":
            s.stage_ai += 1
        if e["category"] == "SELLER_AD":
            s.seller_ads += 1
        if e["demand_type"]:
            if e["counted"]:
                s.demand_total += 1
                s.by_type[e["demand_type"]] += 1
                s.languages[e["language"]] += 1
                for product in e["products"]:
                    s.products[product] += 1
            elif e["geo"] == "TBILISI_POSSIBLE":
                s.demand_possible_geo += 1
            elif e["geo"] == "UNKNOWN":
                s.demand_unknown_geo += 1
            elif e["geo"] == "OTHER_CITY":
                s.demand_other_city += 1
    counters = repo.counters(direction, start, end)
    api = repo.counters("", start, end)
    s.api_requests = int(api.get("api_requests", 0))
    s.api_nonempty = int(api.get("api_nonempty", 0))
    s.api_errors = int(api.get("api_errors", 0))
    s.api_rate_limited = int(api.get("api_rate_limited", 0))
    s.duplicates = int(counters.get("duplicates_excluded", 0))
    s.ai_calls = int(counters.get("ai_calls", 0))
    s.ai_cost_usd = float(counters.get("ai_cost_usd", 0.0))
    s.new_terms = repo.new_terms_between(direction, start, end, min_occurrences=min_term_occurrences)
    return s


def trend(repo: ThreadsRepository, direction: str, period: Period) -> list[dict]:
    """По дням: запросы спроса (в основной статистике) по типам."""
    rows = {d: {"day": d, "total": 0, **{t: 0 for t in DEMAND_TYPES}} for d in day_range(period.start, period.end)}
    for e in repo.events(direction, period.start.isoformat(), period.end.isoformat()):
        if e["counted"] and e["day"] in rows:
            rows[e["day"]]["total"] += 1
            rows[e["day"]][e["demand_type"]] += 1
    return list(rows.values())


def delta_text(current: float, previous: float) -> str:
    if previous == 0:
        return "нов." if current else "0"
    change = (current - previous) / previous
    sign = "+" if change >= 0 else "−"
    return f"{sign}{abs(change):.0%}"


def today_local(repo: ThreadsRepository, now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(repo.tz).date()
