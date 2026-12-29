"""Спрос по трём РАЗДЕЛЬНЫМ источникам («ФармМост | Тбилиси»).

- threads — Threads API (data/threads_monitor.db, thr_*): публикации класса
  спроса по Тбилиси. Показываются, только если сервис Threads разрешает
  рыночную статистику (coverage.py: демо / публичный поиск подтверждён /
  частичные данные). Иначе источник «недоступен», цифры не считаются.
- survey — добровольный опрос в боте (fm_survey): ответы по Тбилиси.
- manual — ручной ввод обезличенных наблюдений менеджером (fm_observation).

Источники считают РАЗНОЕ (публикации / ответы / наблюдения), поэтому в
отчётах они идут отдельными колонками и не складываются в одну цифру.

Сравнение с прошлым периодом — только по ЗАВЕРШЁННЫМ дням (сегодняшний
неполный день в Δ не входит); для Threads — ещё и при сопоставимой полноте
наблюдения (coverage.comparable).
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from reader.pharmbridge.storage import PharmBridgeStore, parse_iso
from reader.pharmbridge.survey import CITY_TBILISI

THREADS, SURVEY, MANUAL = "threads", "survey", "manual"
SOURCES = (THREADS, SURVEY, MANUAL)
SOURCE_LABELS = {THREADS: "Threads API", SURVEY: "Опрос в боте", MANUAL: "Ручной ввод"}
SOURCE_ICONS = {THREADS: "🧵", SURVEY: "📝", MANUAL: "✍️"}
SOURCE_UNITS = {THREADS: "запросов в публикациях", SURVEY: "ответов", MANUAL: "наблюдений"}
KINDS = ("availability", "purchase", "delivery", "price")
KIND_LABELS = {"availability": "наличие", "purchase": "покупка", "delivery": "доставка", "price": "стоимость"}
NO_DRUG = "—"
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


@dataclass(frozen=True)
class Signal:
    day: str
    hour: int | None            # None — время неизвестно (ручной ввод)
    drugs: tuple[str, ...]      # slug; пусто — без названия препарата
    kind: str | None
    n: int = 1


@dataclass
class SourceData:
    source: str
    available: bool
    status: str
    signals: list[Signal] = field(default_factory=list)
    note: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(s.n for s in self.signals)

    def by_drug(self) -> Counter:
        c: Counter = Counter()
        for s in self.signals:
            for d in s.drugs:
                c[d] += s.n
        return c

    def no_drug(self) -> int:
        return sum(s.n for s in self.signals if not s.drugs)

    def by_kind(self) -> Counter:
        c: Counter = Counter()
        for s in self.signals:
            if s.kind:
                c[s.kind] += s.n
        return c

    def by_day(self) -> Counter:
        c: Counter = Counter()
        for s in self.signals:
            c[s.day] += s.n
        return c


# ---------------- источники ----------------

class SurveySource:
    source = SURVEY

    def __init__(self, store: PharmBridgeStore, *, status: Callable[[], str] = lambda: "работает",
                 include_test: bool = True):
        self._store = store
        self._status = status
        # В тестовом режиме считаются все ответы (они помечены); после запуска
        # (test_mode: false) тестовые ответы в статистику не попадают.
        self._include_test = include_test

    def fetch(self, start: date, end: date) -> SourceData:
        signals, out_of_area = [], 0
        for at, day, city, drug, question, _lang in self._store.survey_detail(
                start, end, include_test=self._include_test):
            if city != CITY_TBILISI:
                out_of_area += 1
                continue
            hour = parse_iso(at).astimezone(self._store.tz).hour
            signals.append(Signal(day, hour, (drug,) if drug else (), question))
        return SourceData(SURVEY, True, self._status(), signals, extra={
            "out_of_area": out_of_area,
            "contacts": self._store.contact_count(start, end, include_test=self._include_test),
        })


class ManualSource:
    source = MANUAL

    def __init__(self, store: PharmBridgeStore, *, include_test: bool = True):
        self._store = store
        self._include_test = include_test

    def fetch(self, start: date, end: date) -> SourceData:
        rows = self._store.observations(start, end, include_test=self._include_test)
        signals = [Signal(o.day, None, (o.drug,), o.demand_type, o.count) for o in rows]
        last = self._store.last_observation_at()
        status = (f"последняя запись {last.astimezone(self._store.tz):%d.%m %H:%M}" if last else "записей ещё нет")
        return SourceData(MANUAL, True, status, signals, extra={
            "records": len(rows), "managers": len({o.entered_by for o in rows}),
        })


class ThreadsSource:
    """Адаптер к мониторингу Threads. panel — ThreadsPanelService (решает,
    можно ли показывать рыночные цифры), repo — его ThreadsRepository,
    slug_of — каноническое имя препарата → slug (словарь направления)."""

    source = THREADS

    def __init__(self, panel=None, repo=None, *, direction: str = "medicine_tbilisi",
                 slug_of: Callable[[str], str] = lambda name: name):
        self._panel = panel
        self._repo = repo
        self._direction = direction
        self._slug_of = slug_of

    @property
    def connected(self) -> bool:
        return self._panel is not None and self._repo is not None

    @staticmethod
    def _period(start: date, end: date):
        from reader.threads_monitor.stats import Period
        return Period("custom", f"{start:%d.%m.%Y}–{end:%d.%m.%Y}", start, end)

    def status(self, start: date, end: date):
        return self._panel.source_status(self._period(start, end)) if self.connected else None

    def fetch(self, start: date, end: date) -> SourceData:
        if not self.connected:
            return SourceData(THREADS, False, "не подключён",
                              note="Мониторинг Threads не настроен на этом сервере.")
        status = self.status(start, end)
        if not status.market_allowed:
            return SourceData(THREADS, False, status.label,
                              note="Цифры Threads не показываются: доступ к поиску чужих публикаций не подтверждён.")
        signals = []
        for e in self._repo.events(self._direction, start.isoformat(), end.isoformat()):
            if not e["counted"]:
                continue
            drugs = tuple(sorted({self._slug_of(p) for p in e["products"]}))
            signals.append(Signal(e["day"], e["hour"], drugs, e["demand_type"]))
        extra = {}
        if status.day is not None and status.day.planned:
            extra["coverage"] = status.day.ratio
        return SourceData(THREADS, True, status.label, signals, extra=extra)

    def compare_problem(self, cur: tuple[date, date], prev: tuple[date, date]) -> str | None:
        """None — периоды сопоставимы по полноте наблюдения."""
        from reader.threads_monitor import coverage as cov
        a = self._panel.coverage(self._period(*cur))
        b = self._panel.coverage(self._period(*prev))
        return None if cov.comparable(a, b) else cov.not_comparable_reason(a, b)

    def day_marks(self, start: date, end: date) -> dict[str, str]:
        """Пометки дней: «—» — проверок не было, «⚠️» — полнота < 90 %."""
        marks = {}
        for day, (ok, planned) in self._panel.coverage_by_day(self._period(start, end)).items():
            if planned and ok == 0:
                marks[day] = "—"
            elif planned and ok / planned < 0.9:
                marks[day] = "⚠️"
        return marks


# ---------------- аналитика ----------------

@dataclass(frozen=True)
class RatingRow:
    drug: str
    counts: dict
    sources: int
    total: int


@dataclass(frozen=True)
class Delta:
    current: int
    previous: int
    problem: str | None = None      # почему Δ не показывается

    def text(self) -> str:
        if self.problem:
            return "Δ не показывается"
        if self.previous == 0:
            return "нов." if self.current else "0"
        change = (self.current - self.previous) / self.previous
        return f"{'+' if change >= 0 else '−'}{abs(change):.0%}"


@dataclass(frozen=True)
class Bucket:
    label: str
    counts: dict                   # source → int | None (нет данных)
    marks: dict = field(default_factory=dict)
    partial: bool = False


@dataclass(frozen=True)
class Dynamics:
    kind: str                       # day | week | month
    title: str
    buckets: list
    deltas: dict                    # source → Delta | None
    delta_label: str
    sources: dict                   # source → SourceData (за весь интервал рядов)
    untimed: dict = field(default_factory=dict)   # source → n без времени (ручной ввод за день)


class DemandAnalytics:
    def __init__(self, survey: SurveySource, manual: ManualSource, threads: ThreadsSource | None = None, *,
                 tz, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.threads = threads or ThreadsSource()
        self.survey = survey
        self.manual = manual
        self.tz = tz
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def today(self) -> date:
        return self._clock().astimezone(self.tz).date()

    def providers(self):
        return {THREADS: self.threads, SURVEY: self.survey, MANUAL: self.manual}

    def fetch_all(self, start: date, end: date) -> dict[str, SourceData]:
        return {key: p.fetch(start, end) for key, p in self.providers().items()}

    def rating(self, data: dict[str, SourceData]) -> list[RatingRow]:
        drugs: set[str] = set()
        per_source = {k: d.by_drug() if d.available else Counter() for k, d in data.items()}
        for c in per_source.values():
            drugs |= set(c)
        rows = []
        for drug in drugs:
            counts = {k: per_source[k].get(drug, 0) for k in SOURCES}
            rows.append(RatingRow(drug, counts, sum(1 for v in counts.values() if v), sum(counts.values())))
        # Сначала — где препарат встречается в большем числе источников,
        # затем по сумме (ориентир: источники считают разное), затем по имени.
        rows.sort(key=lambda r: (-r.sources, -r.total, r.drug))
        return rows

    def _delta(self, key: str, cur: tuple[date, date], prev: tuple[date, date]) -> Delta | None:
        provider = self.providers()[key]
        a, b = provider.fetch(*cur), provider.fetch(*prev)
        if not a.available or not b.available:
            return None
        problem = provider.compare_problem(cur, prev) if key == THREADS else None
        return Delta(a.total, b.total, problem)

    def dynamics(self, kind: str) -> Dynamics:
        today = self.today()
        now = self._clock().astimezone(self.tz)
        if kind == "day":
            start = end = today
            data = self.fetch_all(start, end)
            buckets = []
            for h in range(0, 24, 4):
                if h > now.hour:
                    break
                counts = {}
                for key, d in data.items():
                    if not d.available:
                        counts[key] = None
                        continue
                    counts[key] = sum(s.n for s in d.signals if s.hour is not None and h <= s.hour < h + 4)
                buckets.append(Bucket(f"{h:02d}–{h + 4:02d}", counts, partial=h <= now.hour < h + 4))
            untimed = {k: sum(s.n for s in d.signals if s.hour is None) for k, d in data.items() if d.available}
            y = today - timedelta(days=1)
            deltas = {k: self._delta(k, (y, y), (y - timedelta(days=1), y - timedelta(days=1))) for k in SOURCES}
            return Dynamics(kind, f"День — сегодня {today:%d.%m.%Y}, по 4 часа (до {now:%H:%M})", buckets, deltas,
                            f"вчера {y:%d.%m} к позавчера", data,
                            untimed={k: v for k, v in untimed.items() if v})
        days = 7 if kind == "week" else 30
        start, end = today - timedelta(days=days - 1), today
        data = self.fetch_all(start, end)
        marks = self.threads.day_marks(start, end) if data[THREADS].available else {}
        per_day = {k: d.by_day() if d.available else None for k, d in data.items()}
        buckets = []
        for i in range(days):
            day = start + timedelta(days=i)
            iso = day.isoformat()
            counts = {k: (c.get(iso, 0) if c is not None else None) for k, c in per_day.items()}
            buckets.append(Bucket(f"{day:%d.%m} {WEEKDAYS[day.weekday()]}", counts,
                                  marks={THREADS: marks[iso]} if iso in marks else {}, partial=day == today))
        cur = (today - timedelta(days=days), today - timedelta(days=1))
        prev = (cur[0] - timedelta(days=days), cur[0] - timedelta(days=1))
        deltas = {k: self._delta(k, cur, prev) for k in SOURCES}
        title = ("Неделя — 7 дней" if kind == "week" else "Месяц — 30 дней") + f" ({start:%d.%m}–{end:%d.%m.%Y})"
        return Dynamics(kind, title, buckets, deltas,
                        f"{days} завершённых дней ({cur[0]:%d.%m}–{cur[1]:%d.%m}) к предыдущим {days}", data)
