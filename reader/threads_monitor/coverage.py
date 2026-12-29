"""Статус источника Threads и полнота наблюдения.

Три разных вопроса, которые нельзя смешивать:

1. Права доступа — видит ли поиск ЧУЖИЕ публикации. HTTP 200 и наличие
   токена этого не доказывают: без одобренного threads_keyword_search Meta
   ищет только по публикациям самого владельца токена. Поэтому права
   определяются по факту выдачи: id из выдачи сравниваются с id
   собственных публикаций (GET /me/threads?fields=id). id своих
   публикаций держатся только в памяти процесса, в БД не пишутся.
   - unknown — сравнить ещё не с чем (не было выдачи или своих id);
   - own_only — вся непустая выдача состоит из своих публикаций;
   - public — в выдаче была чужая публикация (действует PUBLIC_EVIDENCE_DAYS).
2. Здоровье API — последняя успешная проверка, ошибки, 429, остановка.
3. Полнота наблюдения — сколько плановых проверок выполнено, сколько
   пропущено и почему, сколько ответов пусты, сколько упёрлись в limit.

Режим источника (что показывать владельцу):
- demo — локальное демо на синтетических данных (отдельная БД);
- no_access — нет токена, токен недействителен, нет разрешения или права
  не подтверждены: статистику рынка НЕ показываем;
- own_only — поиск видит только свои публикации: статистику рынка НЕ
  показываем;
- public_confirmed — чужие публикации видны и за период выполнено не
  меньше COMPLETE_RATIO плановых проверок без обрезанных окон;
- partial — чужие публикации видны, но наблюдение неполное (пропуски,
  ошибки, 429, обрезанные окна): цифры показываются с пометкой, динамика —
  только при сопоставимом покрытии.

Пропуск проверки или ошибка — не «нулевой спрос»: «Ничего не найдено в
доступной выдаче» пишется только после успешных проверок.
"""

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from reader.threads_monitor.storage import ThreadsRepository, day_range, format_time, parse_time

MODE_DEMO = "demo"
MODE_NO_ACCESS = "no_access"
MODE_OWN_ONLY = "own_only"
MODE_PUBLIC = "public_confirmed"
MODE_PARTIAL = "partial"
MODE_LABELS = {
    MODE_DEMO: "🧪 демо (синтетические данные)",
    MODE_NO_ACCESS: "⛔ нет доступа",
    MODE_OWN_ONLY: "🟡 только свои посты",
    MODE_PUBLIC: "🟢 публичный поиск подтверждён",
    MODE_PARTIAL: "🟠 частичные данные",
}
MARKET_MODES = frozenset({MODE_DEMO, MODE_PUBLIC, MODE_PARTIAL})

RIGHTS_UNKNOWN = "unknown"
RIGHTS_OWN = "own_only"
RIGHTS_PUBLIC = "public"
RIGHTS_LABELS = {
    RIGHTS_UNKNOWN: "не подтверждены (чужих публикаций в выдаче ещё не было)",
    RIGHTS_OWN: "выдача содержит только собственные публикации (threads_keyword_search не одобрен?)",
    RIGHTS_PUBLIC: "в выдаче есть чужие публикации — публичный поиск работает",
}

STATE_RIGHTS = "access_rights"
STATE_RIGHTS_AT = "access_rights_at"
STATE_PUBLIC_SEEN_AT = "access_public_seen_at"
STATE_LAST_SUCCESS = "last_success_at"
STATE_DEMO = "demo_mode"
STATE_OBSERVATION_START = "observation_started_at"

PUBLIC_EVIDENCE_DAYS = 7
COMPLETE_RATIO = 0.9
COMPARABLE_DIFF = 0.1

# Счётчики thr_counters (direction = "": поисковые запросы общие).
C_OK = "query_ok"
C_EMPTY = "query_empty"
C_FAILED = "query_failed"
C_AT_LIMIT = "query_at_limit"
C_SPLITS = "query_splits"
C_TRUNCATED = "query_truncated"
C_MISSED_RATE_LIMIT = "slots_missed_rate_limit"
C_MISSED_ERROR = "slots_missed_error"
C_RATE_LIMITED = "api_rate_limited"
C_OWN_EXCLUDED = "own_posts_excluded"   # свои / неотличимые от своих — вне статистики спроса


# ---------------- права доступа ----------------

OWN_RETRY = timedelta(minutes=10)        # повтор чтения своих после ошибки
OWN_SINCE_MARGIN = timedelta(minutes=2)  # запас на расхождение часов при дочитывании свежих своих

class AccessTracker:
    """Права на чужие публикации — по факту выдачи (см. модуль)."""

    def __init__(self, repo: ThreadsRepository, *, refresh: timedelta = timedelta(hours=24)):
        self._repo = repo
        self._refresh = refresh
        self._own: frozenset[str] | None = None
        self._own_complete = False
        self._full_at: datetime | None = None   # последнее полное чтение (раз в refresh)
        self._own_at: datetime | None = None    # список своих точен до этого момента

    async def refresh_own(self, fetch: Callable[[], Awaitable[Iterable[str]]] | None, now: datetime, *,
                          scan: Callable[[], Awaitable[tuple[Iterable[str], bool]]] | None = None) -> None:
        """scan — предпочтительно: (свои id, список полный?). fetch — только
        id (старый интерфейс): полнота тогда считается подтверждённой."""
        if fetch is None and scan is None:
            return
        if self._full_at is not None and now - self._full_at < self._refresh:
            return
        self._full_at = now
        try:
            if scan is not None:
                ids, complete = await scan()
            else:
                ids, complete = await fetch(), True
            self._own = frozenset(str(x) for x in ids)
            self._own_complete = bool(complete)
            self._own_at = now
        except Exception:  # noqa: BLE001 — без своих id права просто остаются неизвестными
            self._own = None
            self._own_complete = False
            # повторить через OWN_RETRY, а не через сутки
            self._own_at = None
            self._full_at = now - self._refresh + OWN_RETRY

    @property
    def has_own_ids(self) -> bool:
        return self._own is not None

    def is_own(self, post_id: str) -> bool:
        return self._own is not None and str(post_id) in self._own

    async def sync_recent(self, posts: Iterable, now: datetime,
                          since_fetch: Callable[[int], Awaitable[tuple[Iterable[str], bool]]] | None) -> set[str]:
        """Свежие публикации выдачи, которых нет в списке своих, могли быть
        опубликованы нами ПОСЛЕ последнего чтения списка. Дочитываем свои
        публикации с этого момента (лёгкий вызов). Возвращает id, которые
        так и не удалось отличить от своих (дочитать не вышло) — их нельзя
        ни считать чужими, ни учитывать в статистике."""
        if self._own is None or self._own_at is None:
            return set()
        edge = self._own_at - OWN_SINCE_MARGIN
        fresh = {str(p.id) for p in posts
                 if str(p.id) not in self._own and getattr(p, "timestamp", None) is not None and p.timestamp >= edge}
        if not fresh:
            return set()
        if since_fetch is None:
            return fresh
        try:
            ids, complete = await since_fetch(int(edge.timestamp()))
        except Exception:  # noqa: BLE001 — не вышло: свежие остаются неотличимыми
            return fresh
        self._own = self._own | frozenset(str(x) for x in ids)
        if not complete:
            return {pid for pid in fresh if pid not in self._own}
        self._own_at = now
        return set()

    def observe(self, posts: Iterable, now: datetime, unsure: Iterable[str] = ()) -> str:
        """posts — пары (id, is_own) или просто id (is_own неизвестен).
        is_own — сравнение owner.id публикации с id владельца токена: True —
        своя (в т.ч. свой ответ), False — подтверждённо чужая. Если он
        неизвестен, чужой считается публикация, которой нет в ПОЛНОМ списке
        своих; unsure — свежие публикации, которые могут быть своими (список
        своих ещё не обновлён): по ним вывода нет."""
        pairs = [(str(p[0]), p[1]) if isinstance(p, tuple) else (str(p), None) for p in posts]
        doubtful = {str(pid) for pid in unsure}
        current = rights(self._repo, now)
        if not pairs:
            return current

        def foreign(pid: str, is_own) -> bool:
            if is_own is not None:
                return is_own is False
            return (self._own is not None and self._own_complete and pid not in self._own
                    and pid not in doubtful)

        def mine(pid: str, is_own) -> bool:
            return is_own is True or (is_own is None and self._own is not None and pid in self._own)

        if any(foreign(pid, is_own) for pid, is_own in pairs):
            self._repo.set_state(STATE_RIGHTS, RIGHTS_PUBLIC)
            self._repo.set_state(STATE_PUBLIC_SEEN_AT, format_time(now))
            self._repo.set_state(STATE_RIGHTS_AT, format_time(now))
            return RIGHTS_PUBLIC
        if not all(mine(pid, is_own) for pid, is_own in pairs):
            return current          # есть неотличимые от своих (неполный список / свежие) — без вывода
        if current != RIGHTS_PUBLIC:
            self._repo.set_state(STATE_RIGHTS, RIGHTS_OWN)
            self._repo.set_state(STATE_RIGHTS_AT, format_time(now))
            return RIGHTS_OWN
        return current

    def revoke(self, now: datetime) -> None:
        """Разрешение отозвано / токен недействителен: права снова неизвестны."""
        self._repo.set_state(STATE_RIGHTS, RIGHTS_UNKNOWN)
        self._repo.set_state(STATE_PUBLIC_SEEN_AT, None)
        self._repo.set_state(STATE_RIGHTS_AT, format_time(now))


def rights(repo: ThreadsRepository, now: datetime) -> str:
    value = repo.get_state(STATE_RIGHTS) or RIGHTS_UNKNOWN
    if value == RIGHTS_PUBLIC:
        seen = repo.get_state(STATE_PUBLIC_SEEN_AT)
        if not seen or now - parse_time(seen) > timedelta(days=PUBLIC_EVIDENCE_DAYS):
            return RIGHTS_UNKNOWN
    return value


# ---------------- полнота наблюдения ----------------

def planned_per_day(intervals_minutes: Iterable[int], usable_per_window: int, window_hours: int) -> int:
    """Плановых проверок в сутки: каждый запрос — раз в свой интервал, но не
    больше бюджета (usable за window_hours, пересчитанного на сутки)."""
    wanted = sum(max(1, 1440 // max(1, int(m))) for m in intervals_minutes)
    cap = int(usable_per_window * 24 / max(1, window_hours))
    return min(wanted, cap)


@dataclass(frozen=True)
class Coverage:
    start: date
    end: date
    planned: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    at_limit: int = 0
    splits: int = 0
    truncated: int = 0
    missed_rate_limit: int = 0
    missed_error: int = 0
    rate_limited: int = 0
    started: bool = False

    @property
    def ratio(self) -> float:
        return min(1.0, self.ok / self.planned) if self.planned else 0.0

    @property
    def observed(self) -> bool:
        return self.ok > 0

    @property
    def missed(self) -> int:
        return max(0, self.planned - self.ok)

    @property
    def complete(self) -> bool:
        return self.planned > 0 and self.ratio >= COMPLETE_RATIO and self.truncated == 0


def _observation_start(repo: ThreadsRepository) -> datetime | None:
    raw = repo.get_state(STATE_OBSERVATION_START)
    return parse_time(raw) if raw else None


def _planned_for_day(day: date, obs_start: datetime | None, per_day: int, now: datetime, tz) -> float:
    """Плановых проверок за сутки по Тбилиси — пропорционально времени
    наблюдения (с начала наблюдения и до «сейчас»)."""
    if obs_start is None:
        return 0.0
    day_begin = datetime.combine(day, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
    begin = max(day_begin, obs_start)
    finish = min(day_begin + timedelta(days=1), now)
    return per_day * (finish - begin).total_seconds() / 86400 if finish > begin else 0.0


def coverage_by_day(
    repo: ThreadsRepository, start: date, end: date, *, per_day: int, now: datetime,
) -> dict[str, tuple[int, int]]:
    """{день: (выполнено, плановых)} — для пометок в динамике по дням."""
    obs_start = _observation_start(repo)
    counters = repo.counters_by_day("", start.isoformat(), end.isoformat())
    out = {}
    for day in day_range(start, end):
        planned = int(round(_planned_for_day(date.fromisoformat(day), obs_start, per_day, now, repo.tz)))
        out[day] = (int(counters.get(day, {}).get(C_OK, 0)), planned)
    return out


def coverage(
    repo: ThreadsRepository, start: date, end: date, *, per_day: int, now: datetime,
) -> Coverage:
    obs_start = _observation_start(repo)
    planned = sum(
        _planned_for_day(date.fromisoformat(day), obs_start, per_day, now, repo.tz) for day in day_range(start, end)
    )
    c = repo.counters("", start.isoformat(), end.isoformat())
    return Coverage(
        start=start, end=end, planned=int(round(planned)),
        ok=int(c.get(C_OK, 0)), empty=int(c.get(C_EMPTY, 0)), failed=int(c.get(C_FAILED, 0)),
        at_limit=int(c.get(C_AT_LIMIT, 0)), splits=int(c.get(C_SPLITS, 0)), truncated=int(c.get(C_TRUNCATED, 0)),
        missed_rate_limit=int(c.get(C_MISSED_RATE_LIMIT, 0)), missed_error=int(c.get(C_MISSED_ERROR, 0)),
        rate_limited=int(c.get(C_RATE_LIMITED, 0)), started=obs_start is not None,
    )


def _volume_gap(a: Coverage, b: Coverage) -> float:
    big = max(a.planned, b.planned)
    return abs(a.planned - b.planned) / big if big else 1.0


def comparable(a: Coverage | None, b: Coverage | None) -> bool:
    """Динамика показывается, только если оба периода наблюдались почти
    полностью, с близкой полнотой и сравнимым объёмом наблюдения (иначе,
    например, половина сегодняшнего дня сравнивалась бы с целыми вчерашними
    сутками)."""
    if a is None or b is None:
        return False
    return (
        a.complete and b.complete and abs(a.ratio - b.ratio) <= COMPARABLE_DIFF
        and _volume_gap(a, b) <= COMPARABLE_DIFF
    )


def not_comparable_reason(a: Coverage | None, b: Coverage | None) -> str:
    if b is None or b.planned == 0:
        return "за предыдущий период наблюдения не было"
    if a is None or a.planned == 0:
        return "за текущий период наблюдения не было"
    if _volume_gap(a, b) > COMPARABLE_DIFF:
        return "период ещё идёт или наблюдение начато позже — объём проверок несравним"
    return f"наблюдение неполное ({a.ratio:.0%} и {b.ratio:.0%} плановых проверок)"


# ---------------- режим источника ----------------

@dataclass(frozen=True)
class SourceStatus:
    mode: str
    rights: str
    token: str                      # none | expired | ok
    stopped_reason: str | None
    paused_until: datetime | None
    last_success_at: datetime | None
    day: Coverage | None = None     # сегодня (по Тбилиси)

    @property
    def label(self) -> str:
        return MODE_LABELS[self.mode]

    @property
    def market_allowed(self) -> bool:
        return self.mode in MARKET_MODES


def source_mode(
    *, demo: bool, token: str, stopped_reason: str | None, access: str, period: Coverage | None,
) -> str:
    if demo:
        return MODE_DEMO
    if token != "ok" or stopped_reason in ("token_invalid", "permission_missing"):
        return MODE_NO_ACCESS
    if access == RIGHTS_OWN:
        return MODE_OWN_ONLY
    if access != RIGHTS_PUBLIC:
        return MODE_NO_ACCESS
    if period is not None and period.complete:
        return MODE_PUBLIC
    return MODE_PARTIAL


def is_demo(repo: ThreadsRepository) -> bool:
    return repo.get_state(STATE_DEMO) == "1"


def last_success(repo: ThreadsRepository) -> datetime | None:
    raw = repo.get_state(STATE_LAST_SUCCESS)
    return parse_time(raw) if raw else None


def mark_observation_started(repo: ThreadsRepository, now: datetime) -> None:
    if repo.get_state(STATE_OBSERVATION_START) is None:
        repo.set_state(STATE_OBSERVATION_START, format_time(now))
