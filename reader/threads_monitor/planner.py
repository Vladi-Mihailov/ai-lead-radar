"""Планировщик поисковых запросов Threads.

Лимит Meta (docs/threads/THREADS_API_LIMITS.md): 2 200 запросов keyword
search за скользящие 24 часа на пользователя-владельца токена (по всем его
приложениям); повтор того же запроса тоже считается; запросы без
результатов НЕ считаются.

Как планировщик держится в лимите:
- usable = max_queries × (1 − reserve_fraction) — не больше стольких
  непустых запросов в окне; жёсткий предохранитель — всего запросов
  (включая пустые) не больше 2 × usable;
- равномерный темп: между вызовами не меньше window / usable;
- каждый запрос — не чаще poll_interval_minutes своего направления;
- приоритет: «просроченность» × (0.5 + 2 × доля релевантных результатов,
  EWMA); новые запросы — первыми (исследование);
- since = время последней увиденной публикации этого запроса − 60 с:
  приходят новые публикации плюс перекрытие (последняя увиденная снова —
  её отсекает дедупликация). Перекрытие страхует от публикаций, попавших в
  индекс с опозданием; цена — повторный опрос почти никогда не пуст и
  считается в лимите Meta, поэтому темп (≤ 1 вызова в window / usable)
  рассчитан так, будто считаются все вызовы;
- пауза после 429 (Retry-After) хранится в БД и переживает перезапуск.

Обход ограничений платформы не выполняется: один токен, один поток,
никаких ротаций аккаунтов/IP.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from reader.threads_monitor.config import BudgetConfig, DirectionConfig
from reader.threads_monitor.lexicon import Lexicon
from reader.threads_monitor.storage import ThreadsRepository, parse_time

STATE_PAUSED_UNTIL = "collector_paused_until"
SINCE_OVERLAP_SECONDS = 60


@dataclass(frozen=True)
class QuerySpec:
    key: str
    text: str
    language: str
    directions: tuple[str, ...]
    search_type: str
    min_interval_minutes: int
    priority: float = 1.0


@dataclass(frozen=True)
class BudgetStatus:
    used_nonempty: int
    used_total: int
    usable: int
    window_hours: int
    min_gap_seconds: float
    paused_until: datetime | None

    @property
    def exhausted(self) -> bool:
        return self.used_nonempty >= self.usable or self.used_total >= 2 * self.usable


def query_key(text: str, language: str, search_type: str) -> str:
    raw = f"{search_type}|{language}|{text.strip().casefold()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def product_query_texts(lexicon: Lexicon) -> list[tuple[str, str]]:
    """[(язык, запрос)] по препаратам: каноническое имя + латинские торговые
    имена + грузинская запись (первая из вариантов)."""
    out: list[tuple[str, str]] = []
    for product in lexicon.products:
        out.append((product.language, product.canonical))
        for name in product.trade_names:
            if name.isascii() and name != product.canonical:
                out.append(("en", name))
        for form in sorted(product.forms):
            if form and all(0x10A0 <= ord(ch) <= 0x10FF for ch in form):
                out.append(("ka", form))
                break
    seen, unique = set(), []
    for lang, text in out:
        if text.casefold() not in seen:
            seen.add(text.casefold())
            unique.append((lang, text))
    return unique


def build_query_specs(directions: list[DirectionConfig], lexicons: dict[str, Lexicon]) -> list[QuerySpec]:
    """Запросы всех переданных направлений; одинаковый текст у нескольких
    направлений выполняется ОДИН раз (результат обрабатывают все)."""
    merged: dict[str, dict] = {}
    for d in directions:
        prio = {(lang, text.strip().casefold()) for lang, text in d.all_priority_queries()}
        items = list(d.all_priority_queries()) + list(d.all_queries())
        if d.include_product_queries and d.id in lexicons:
            items += product_query_texts(lexicons[d.id])
        for lang, text in items:
            key = query_key(text, lang, d.search_type)
            entry = merged.setdefault(key, {
                "text": text, "language": lang, "directions": set(), "search_type": d.search_type,
                "interval": d.poll_interval_minutes, "priority": 1.0,
            })
            if (lang, text.strip().casefold()) in prio:
                entry["priority"] = max(entry["priority"], d.priority_weight)
            entry["directions"].add(d.id)
            entry["interval"] = min(entry["interval"], d.poll_interval_minutes)
    return [
        QuerySpec(
            key=key, text=e["text"], language=e["language"], directions=tuple(sorted(e["directions"])),
            search_type=e["search_type"], min_interval_minutes=e["interval"],
            priority=e["priority"],
        )
        for key, e in merged.items()
    ]


class QueryPlanner:
    def __init__(self, repository: ThreadsRepository, budget: BudgetConfig):
        self._repo = repository
        self._budget = budget

    @property
    def window(self) -> timedelta:
        return timedelta(hours=self._budget.window_hours)

    def min_gap_seconds(self) -> float:
        return self.window.total_seconds() / self._budget.usable

    def paused_until(self) -> datetime | None:
        raw = self._repo.get_state(STATE_PAUSED_UNTIL)
        return parse_time(raw) if raw else None

    def pause(self, until: datetime) -> None:
        from reader.threads_monitor.storage import format_time
        self._repo.set_state(STATE_PAUSED_UNTIL, format_time(until))

    def clear_pause(self) -> None:
        self._repo.set_state(STATE_PAUSED_UNTIL, None)

    def status(self, now: datetime) -> BudgetStatus:
        since = now - self.window
        return BudgetStatus(
            used_nonempty=self._repo.api_calls_since(since, nonempty_only=True),
            used_total=self._repo.api_calls_since(since, nonempty_only=False),
            usable=self._budget.usable,
            window_hours=self._budget.window_hours,
            min_gap_seconds=self.min_gap_seconds(),
            paused_until=self.paused_until(),
        )

    def register(self, specs: list[QuerySpec]) -> None:
        for spec in specs:
            self._repo.upsert_query(spec.key, spec.text, spec.language, spec.directions)

    def since_for(self, spec: QuerySpec) -> int | None:
        state = self._repo.query_states().get(spec.key)
        if state is None or state.last_post_ts is None:
            return None
        return state.last_post_ts - SINCE_OVERLAP_SECONDS

    def next_query(self, now: datetime, specs: list[QuerySpec], enabled: set[str]) -> QuerySpec | None:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        paused = self.paused_until()
        if paused is not None and paused > now:
            return None
        status = self.status(now)
        if status.exhausted:
            return None
        last_call = self._repo.last_api_call_at()
        if last_call is not None and (now - last_call).total_seconds() < status.min_gap_seconds:
            return None
        states = self._repo.query_states()
        best: tuple[float, QuerySpec] | None = None
        for spec in specs:
            if not enabled.intersection(spec.directions):
                continue
            state = states.get(spec.key)
            interval = timedelta(minutes=spec.min_interval_minutes)
            if state is None or state.last_run_at is None:
                score = float("inf")
            else:
                elapsed = now - state.last_run_at
                if elapsed < interval:
                    continue
                due = elapsed / interval
                prior = 0.3 if state.runs < 3 else state.yield_ewma
                score = due * (0.5 + 2.0 * prior) * spec.priority
            if best is None or score > best[0]:
                best = (score, spec)
        return best[1] if best else None
