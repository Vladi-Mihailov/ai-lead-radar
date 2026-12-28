"""Сервис раздела направления в Telegram-админке — без Telethon.

inviter_admin_bot/threads_controller.py отвечает за доступ, кнопки и шаги
диалога, а здесь — что показать: тексты экранов, Excel, переключение
направления, решения по новым названиям и статусы заявок. Всё — только
агрегаты из thr_*: ни текстов публикаций, ни авторов, ни ссылок.

Админка открывает ту же SQLite (WAL), что и процесс монитора; пишет только
thr_direction_overrides, thr_unknown_terms.status и thr_intake.status.
"""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from collections.abc import Callable

from reader.threads_monitor import coverage as cov
from reader.threads_monitor.config import DirectionConfig, ThreadsMonitorConfig
from reader.threads_monitor.excel_export import build_demand_workbook, build_xlsx
from reader.threads_monitor.factory import build_lexicon
from reader.threads_monitor.jobs import STATE_STOP_REASON, direction_enabled
from reader.threads_monitor.planner import QueryPlanner, build_query_specs
from reader.threads_monitor.stats import (
    Period,
    resolve_period,
    summarize,
    today_local,
    trend,
)
from reader.threads_monitor.storage import ThreadsRepository, UnknownTerm
from reader.threads_monitor.texts import (
    MODE_EXPLAIN,
    NO_CHECKS,
    format_delivery,
    format_intake,
    format_new_terms,
    format_products,
    format_settings,
    format_source,
    format_stats,
    format_today,
    format_trend,
    market_blocked_text,
    not_comparable,
    source_banner,
)
from reader.threads_monitor.token_store import TokenStore

# Свой период длиннее — только через Excel по частям: защита от тяжёлых выборок.
MAX_CUSTOM_DAYS = 366
NEW_TERMS_LIMIT = 10
INTAKE_LIMIT = 5
_STOP_REASONS = {
    "token_invalid": "остановлен: токен недействителен — нужна повторная авторизация",
    "permission_missing": "остановлен: нет разрешения threads_keyword_search",
}


def term_ref(term: str) -> str:
    """Короткая ссылка на термин для callback_data (сам термин может быть
    длиннее 64 байт в UTF-8)."""
    return hashlib.sha1(term.encode("utf-8")).hexdigest()[:10]


@dataclass(frozen=True)
class ExcelFile:
    filename: str
    content: bytes
    caption: str


_HEADINGS = {
    "today": lambda p: f"📊 Спрос — {p.label.lower()} ({p.start:%d.%m.%Y})",
    "trend": lambda p: f"📈 Динамика спроса — {p.label}",
    "products": lambda p: f"💊 Популярные препараты — {p.label}",
    "delivery": lambda p: f"🚚 Спрос на доставку — {p.label}",
    "stats": lambda p: f"📋 Статистика — {p.label}",
}


def _with_notes(body: str, notes: list[str]) -> str:
    """Пометки об источнике — сразу под заголовком экрана (2-я строка)."""
    lines = body.split("\n")
    return "\n".join(lines[:2] + notes + lines[2:])


class ThreadsPanelService:
    def __init__(
        self,
        cfg: ThreadsMonitorConfig,
        repo: ThreadsRepository,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        min_term_occurrences: dict[str, int] | None = None,
    ):
        self._cfg = cfg
        self._repo = repo
        self._clock = clock
        self._min_terms = min_term_occurrences or {}
        self._planner = QueryPlanner(repo, cfg.api.budget)
        self._tokens = TokenStore(
            cfg.resolve(cfg.api.token.file), env_var=cfg.api.token.env_var,
            expires_env_var=cfg.api.token.expires_at_env_var,
        )
        try:
            lexicons = {d.id: build_lexicon(cfg, d) for d in cfg.enabled_directions()}
            specs = build_query_specs(cfg.enabled_directions(), lexicons)
        except Exception:  # noqa: BLE001 — без словаря плановая частота неизвестна
            specs = []
        self._per_day = cov.planned_per_day(
            [s.min_interval_minutes for s in specs], cfg.api.budget.usable, cfg.api.budget.window_hours,
        ) if specs else 0

    # ---------------- направления ----------------

    def directions(self) -> list[DirectionConfig]:
        """В админке — направления, разрешённые конфигом; ⚙️ только
        выключает/включает их обратно, но не включает выключенные в YAML."""
        return self._cfg.enabled_directions() if self._cfg.admin_panel_enabled else []

    def direction(self, direction_id: str) -> DirectionConfig | None:
        for d in self.directions():
            if d.id == direction_id:
                return d
        return None

    def direction_by_title(self, title: str) -> DirectionConfig | None:
        for d in self.directions():
            if d.title == title:
                return d
        return None

    # ---------------- периоды ----------------

    def today(self) -> date:
        return today_local(self._repo, self._clock())

    def period(self, key: str, custom: tuple[date, date] | None = None) -> Period:
        return resolve_period(key, self.today(), custom=custom)

    def check_custom(self, custom: tuple[date, date]) -> str | None:
        """Ошибка для пользователя или None."""
        start, end = custom
        if end > self.today():
            return "Конец периода — в будущем."
        if (end - start).days + 1 > MAX_CUSTOM_DAYS:
            return f"Период длиннее {MAX_CUSTOM_DAYS} дней."
        return None

    # ---------------- экраны ----------------

    def _min_terms_for(self, d: DirectionConfig) -> int:
        return self._min_terms.get(d.id, 2)

    def _pair(self, d: DirectionConfig, period: Period):
        current = summarize(self._repo, d.id, period, min_term_occurrences=self._min_terms_for(d))
        previous = summarize(self._repo, d.id, period.previous(), min_term_occurrences=self._min_terms_for(d))
        return current, previous

    # ---- источник и полнота наблюдения ----

    def coverage(self, period: Period) -> cov.Coverage:
        return cov.coverage(self._repo, period.start, period.end, per_day=self._per_day, now=self._clock())

    def coverage_by_day(self, period: Period) -> dict[str, tuple[int, int]]:
        """{день: (выполнено, плановых)} — для пометок дней с пропусками."""
        return cov.coverage_by_day(self._repo, period.start, period.end, per_day=self._per_day, now=self._clock())

    def source_status(self, period: Period | None = None) -> cov.SourceStatus:
        now = self._clock()
        record = self._tokens.load(now, bootstrap=False)
        token = "none" if record is None else ("expired" if record.expired(now) else "ok")
        demo = cov.is_demo(self._repo)
        if demo:
            token = "ok"
        period_cov = self.coverage(period) if period is not None else None
        stopped = self._repo.get_state(STATE_STOP_REASON)
        access = cov.rights(self._repo, now)
        return cov.SourceStatus(
            mode=cov.source_mode(demo=demo, token=token, stopped_reason=stopped, access=access, period=period_cov),
            rights=access, token=token, stopped_reason=stopped, paused_until=self._planner.paused_until(),
            last_success_at=cov.last_success(self._repo), day=period_cov,
        )

    def _market(self, d: DirectionConfig, period: Period, render, screen: str) -> str:
        """Экран рынка: при неподтверждённом доступе — только статус (рыночные
        цифры даже не считаются); иначе строка источника под заголовком
        экрана, динамика — только при сопоставимом покрытии."""
        status = self.source_status(period)
        if not status.market_allowed:
            return market_blocked_text(d.title, status, self._repo.tz, heading=_HEADINGS[screen](period))
        current, previous = self._pair(d, period)
        period_cov = status.day
        prev_cov = self.coverage(period.previous())
        show_delta = cov.comparable(period_cov, prev_cov)
        body = render(d.title, current, previous if show_delta else None)
        notes = [source_banner(status, period_cov, self._repo.tz)]
        if period_cov is not None and period_cov.started and not period_cov.observed:
            notes.append(NO_CHECKS)
        elif not show_delta:
            notes.append(not_comparable(period_cov, prev_cov))
        return _with_notes(body, notes)

    def today_text(self, d: DirectionConfig) -> str:
        return self._market(d, self.period("today"), format_today, "today")

    def trend_text(self, d: DirectionConfig, period: Period) -> str:
        status = self.source_status(period)
        if not status.market_allowed:
            return market_blocked_text(d.title, status, self._repo.tz, heading=_HEADINGS["trend"](period))
        by_day = self.coverage_by_day(period)
        text = format_trend(d.title, trend(self._repo, d.id, period), period.label, coverage=by_day)
        return _with_notes(text, [source_banner(status, status.day, self._repo.tz)])

    def products_text(self, d: DirectionConfig, period: Period) -> str:
        return self._market(d, period, format_products, "products")

    def delivery_text(self, d: DirectionConfig, period: Period) -> str:
        return self._market(d, period, format_delivery, "delivery")

    def stats_text(self, d: DirectionConfig, period: Period) -> str:
        return self._market(d, period, format_stats, "stats")

    def source_text(self, d: DirectionConfig) -> str:
        now = self._clock()
        today = self.period("today")
        status = self.source_status(today)
        week = self.coverage(self.period("7d"))
        raw_at = self._repo.get_state(cov.STATE_RIGHTS_AT)
        from reader.threads_monitor.storage import parse_time
        demo = status.mode == cov.MODE_DEMO
        return format_source(
            d.title, status, status.day, week,
            collector="не используется (демо)" if demo else self._collector_text(now),
            token="не нужен (демо)" if demo else self._token_text(now),
            rights_at=parse_time(raw_at) if raw_at else None, tz=self._repo.tz,
        )

    def new_terms(self, d: DirectionConfig) -> list[UnknownTerm]:
        return self._repo.unknown_terms(
            d.id, min_occurrences=self._min_terms_for(d), status="new", limit=NEW_TERMS_LIMIT,
        )

    def new_terms_text(self, d: DirectionConfig) -> tuple[str, list[UnknownTerm]]:
        terms = self.new_terms(d)
        return format_new_terms(d.title, terms), terms

    def decide_term(self, d: DirectionConfig, ref: str, approve: bool) -> str | None:
        """Термин по короткой ссылке среди текущих «новых»; None — не найден
        (уже решён или устарела кнопка)."""
        for t in self._repo.unknown_terms(d.id, min_occurrences=1, status="new", limit=500):
            if term_ref(t.term) == ref:
                self._repo.set_unknown_term_status(d.id, t.term, "approved" if approve else "rejected")
                return t.term
        return None

    def _source_rows(self, status: cov.SourceStatus, period_cov: cov.Coverage | None) -> list[list]:
        tz = self._repo.tz
        last = status.last_success_at.astimezone(tz).strftime("%Y-%m-%d %H:%M") if status.last_success_at else "не было"
        rows: list[list] = [
            ["Показатель", "Значение"],
            ["Режим источника", status.label],
            ["Права на чужие публикации", cov.RIGHTS_LABELS[status.rights]],
            ["Последняя успешная проверка (Тбилиси)", last],
            ["Что это значит", MODE_EXPLAIN[status.mode]],
        ]
        if period_cov is not None:
            rows += [
                ["Плановых проверок за период", period_cov.planned],
                ["Выполнено", period_cov.ok],
                ["Полнота", round(period_cov.ratio, 4)],
                ["Пустых ответов", period_cov.empty],
                ["Неудачных", period_cov.failed],
                ["Пропущено из-за 429", period_cov.missed_rate_limit],
                ["Пропущено из-за ошибок", period_cov.missed_error],
                ["Ответов ровно в limit", period_cov.at_limit],
                ["Дозапросов окна (until)", period_cov.splits],
                ["Обрезанных окон", period_cov.truncated],
            ]
        return rows

    def excel(self, d: DirectionConfig, period: Period) -> ExcelFile:
        status = self.source_status(period)
        filename = f"threads_{d.id}_{period.start:%Y%m%d}_{period.end:%Y%m%d}.xlsx"
        caption = f"{d.title}\n📤 Выгрузка — {period.label} ({period.start:%d.%m.%Y}–{period.end:%d.%m.%Y})"
        source_rows = self._source_rows(status, status.day)
        if not status.market_allowed:
            # Без подтверждённого доступа — только лист об источнике.
            content = build_xlsx([("Источник", source_rows)])
            return ExcelFile(filename, content, caption + f"\n📡 {status.label}: статистика рынка не выгружается")
        current, previous = self._pair(d, period)
        prev_cov = self.coverage(period.previous())
        compare = cov.comparable(status.day, prev_cov)
        by_day = self.coverage_by_day(period)
        rows = [dict(r, checks_ok=by_day[r["day"]][0], checks_planned=by_day[r["day"]][1])
                for r in trend(self._repo, d.id, period)]
        content = build_demand_workbook(
            d.title, current, previous, rows, generated_at=self._clock(), source_rows=source_rows,
            compare_note=None if compare else cov.not_comparable_reason(status.day, prev_cov),
        )
        return ExcelFile(filename, content, caption + f"\n📡 {status.label}")

    def intake(self, d: DirectionConfig):
        requests = self._repo.list_intake(d.id, limit=INTAKE_LIMIT)
        text = format_intake(d.title, requests, self._repo.count_intake(d.id, status="new"))
        return text, requests

    def set_intake_status(self, d: DirectionConfig, intake_id: int, status: str) -> bool:
        if not any(r.id == intake_id for r in self._repo.list_intake(d.id, limit=500)):
            return False
        return self._repo.set_intake_status(intake_id, status)

    def delete_intake(self, d: DirectionConfig, intake_id: int) -> bool:
        if not any(r.id == intake_id for r in self._repo.list_intake(d.id, limit=500)):
            return False
        return self._repo.delete_intake(intake_id)

    # ---------------- настройки ----------------

    def is_enabled(self, d: DirectionConfig) -> bool:
        return direction_enabled(self._repo, d)

    def set_enabled(self, d: DirectionConfig, enabled: bool, *, by: int) -> None:
        self._repo.set_direction_override(d.id, enabled, by=by, at=self._clock())

    def _collector_text(self, now: datetime) -> str:
        reason = self._repo.get_state(STATE_STOP_REASON)
        if reason:
            return _STOP_REASONS.get(reason, f"остановлен ({reason})")
        paused = self._planner.paused_until()
        if paused is not None and paused > now:
            return f"пауза до {paused.astimezone(self._repo.tz):%H:%M} (Тбилиси)"
        last = self._repo.last_api_call_at()
        if last is None:
            return "ещё не запускался"
        minutes = int((now - last).total_seconds() // 60)
        return f"работает, последний запрос {minutes} мин назад"

    def _token_text(self, now: datetime) -> str:
        # Ни одного символа токена в Telegram: только срок.
        record = self._tokens.load(now, bootstrap=False)
        if record is None:
            return "не настроен"
        if record.expired(now):
            return "истёк"
        return f"действует ещё {record.days_left(now):.0f} дн."

    # ---------------- очередь обсуждений для операторов ----------------

    def operator_queue_enabled(self, d: DirectionConfig) -> bool:
        q = self._cfg.operator_queue
        return q.enabled and q.direction == d.id

    def operators_text(self, d: DirectionConfig, period: Period) -> str:
        if not self.operator_queue_enabled(d):
            return "Очередь обсуждений для операторов выключена (operator_queue.enabled)."
        from reader.threads_monitor.operator_queue import OperatorQueueStore, format_staff_stats
        tz = self._repo.tz
        start = datetime.combine(period.start, datetime.min.time(), tz).astimezone(timezone.utc)
        end = datetime.combine(period.end + timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc)
        stats = OperatorQueueStore(self._repo.conn).stats(start, end, self._cfg.operator_queue.operators)
        return format_staff_stats(stats, period.label)

    def settings_text(self, d: DirectionConfig) -> str:
        now = self._clock()
        status = self._planner.status(now)
        ai = self._cfg.ai
        info = {
            "enabled": self.is_enabled(d),
            "collector": self._collector_text(now),
            "token": self._token_text(now),
            "budget": (
                f"{status.used_nonempty} из {status.usable} непустых запросов за {status.window_hours} ч "
                f"(лимит Threads 2200, резерв {self._cfg.api.budget.reserve_fraction:.0%})"
            ),
            "pace": f"раз в {d.poll_interval_minutes} мин на запрос, не чаще 1 запроса в {status.min_gap_seconds:.0f} с",
            "threshold": str(d.relevance_threshold),
            "queries": str(sum(len(v) for v in d.queries.values()))
            + (" + названия препаратов" if d.include_product_queries else ""),
            "ai": f"включён ({ai.model}, до {ai.max_calls_per_day}/день)" if ai.enabled else "выключен (платный, по согласованию)",
            "daily": f"{d.daily_report_time} (Тбилиси)" if d.daily_report_enabled else "выключен",
        }
        return format_settings(d.title, info)


def custom_period_example(today: date) -> str:
    start = today - timedelta(days=13)
    return f"{start:%d.%m.%Y}-{today:%d.%m.%Y}"
