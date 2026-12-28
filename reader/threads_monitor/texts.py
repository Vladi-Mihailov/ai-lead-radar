"""Тексты Telegram: отчёты и экраны раздела направления.

Только агрегаты: ни одного текста публикации, ссылки или автора.
"""

from datetime import datetime

from reader.threads_monitor.coverage import (
    MODE_DEMO,
    MODE_NO_ACCESS,
    MODE_OWN_ONLY,
    MODE_PARTIAL,
    MODE_PUBLIC,
    COMPLETE_RATIO,
    RIGHTS_LABELS,
    Coverage,
    SourceStatus,
    comparable,
    not_comparable_reason,
)
from reader.threads_monitor.stats import (
    DEMAND_TYPE_LABELS,
    DEMAND_TYPES,
    PeriodSummary,
    delta_text,
)

METHOD_NOTE = (
    "ℹ️ Это обнаруженный через поиск Threads публичный спрос, а не оценка всего рынка."
)
NOTHING_FOUND = "Ничего не найдено в доступной выдаче."
NO_CHECKS = "Проверок за этот период не было — данных нет. Это не нулевой спрос."
NOT_COMPARABLE = "Динамика не показывается"
TREND_GAPS_NOTE = ("⚠️ — проверок меньше плана: низкое значение может означать пропуск, а не падение спроса; "
                   "«—» — проверок не было (это не нулевой спрос).")
MODE_EXPLAIN = {
    MODE_DEMO: "Демо: отдельная БД, синтетические публикации; Threads, Telegram и AI не используются. "
               "Цифры показывают работу отчётов, а не рынок.",
    MODE_NO_ACCESS: "Статистика рынка не показывается: доступ к поиску чужих публикаций не подтверждён "
                    "(HTTP 200 и наличие токена этого не доказывают).",
    MODE_OWN_ONLY: "Поиск возвращает только публикации владельца токена — так Threads работает без "
                   "одобрения threads_keyword_search. Статистика рынка не показывается.",
    MODE_PUBLIC: "Чужие публикации видны, наблюдение полное. Цифры — обнаруженный публичный спрос "
                 "в доступной выдаче.",
    MODE_PARTIAL: "Чужие публикации видны, но наблюдение неполное (пропуски, ошибки, 429 или обрезанные "
                  "окна): цифры занижены на пропуски, динамика — только при сопоставимом покрытии.",
}


def _local(moment: datetime | None, tz) -> str:
    return f"{moment.astimezone(tz):%d.%m.%Y %H:%M} (Тбилиси)" if moment else "не было"


def coverage_lines(cov: Coverage | None, label: str) -> list[str]:
    if cov is None:
        return []
    if not cov.started:
        return [f"Полнота наблюдения ({label}) — наблюдение ещё не начиналось."]
    lines = [
        f"Полнота наблюдения ({label}) — выполнено {cov.ok} из {cov.planned} плановых проверок "
        f"({cov.ratio:.0%})",
        f"  пустых ответов — {cov.empty}; неудачных — {cov.failed}",
        f"  пропущено: из-за лимита API (429) — {cov.missed_rate_limit}, из-за ошибок — {cov.missed_error}",
    ]
    if cov.at_limit or cov.truncated:
        lines.append(
            f"  ответов ровно в limit — {cov.at_limit}, дозапросов окна — {cov.splits}, "
            f"обрезанных окон — {cov.truncated}"
        )
    return lines


def source_banner(status: SourceStatus, cov: Coverage | None, tz) -> str:
    parts = [f"📡 Источник: {status.label}"]
    if cov is not None and cov.started:
        parts.append(f"проверок {cov.ok}/{cov.planned} ({cov.ratio:.0%})")
    if status.mode != MODE_DEMO:
        parts.append(f"последняя успешная {_local(status.last_success_at, tz)}")
    return " · ".join(parts)


def market_blocked_text(title: str, status: SourceStatus, tz, *, heading: str | None = None) -> str:
    return "\n".join([
        title,
        *([heading] if heading else []),
        f"📡 Источник: {status.label}",
        "",
        MODE_EXPLAIN[status.mode],
        "",
        f"Последняя успешная проверка — {_local(status.last_success_at, tz)}",
        "Подробности — «📡 Источник данных».",
    ])


def format_source(
    title: str, status: SourceStatus, day: Coverage | None, week: Coverage | None, *,
    collector: str, token: str, rights_at: datetime | None, tz,
) -> str:
    lines = [
        title, "📡 Источник данных", "",
        f"Режим — {status.label}",
        f"Права на чужие публикации — {RIGHTS_LABELS[status.rights]}"
        + (f", проверено {_local(rights_at, tz)}" if rights_at else ""),
        f"Токен Threads — {token}",
        f"Сбор — {collector}",
        f"Последняя успешная проверка — {_local(status.last_success_at, tz)}",
        "",
    ]
    lines += coverage_lines(day, "сегодня")
    if week is not None and week.started:
        lines.append(f"Полнота за 7 дней — {week.ok} из {week.planned} ({week.ratio:.0%}), "
                     f"обрезанных окон — {week.truncated}")
    lines += ["", MODE_EXPLAIN[status.mode]]
    return "\n".join(lines)


def _disputed(summary: PeriodSummary) -> str:
    uncertain = summary.categories.get("UNCERTAIN", 0)
    return (
        f"Спорные (не в статистике): возможно Тбилиси — {summary.demand_possible_geo}, "
        f"намерение не распознано — {uncertain}"
    )


def _top_products(summary: PeriodSummary, limit: int = 8) -> list[str]:
    return [f"{name} — {count}" for name, count in summary.products.most_common(limit)]


def format_daily_report(
    title: str, summary: PeriodSummary, previous: PeriodSummary | None = None, *,
    source: SourceStatus | None = None, cov: Coverage | None = None, prev_cov: Coverage | None = None, tz=None,
) -> str:
    """Без source — как раньше (для старых вызовов). С source: режим и
    полнота наблюдения; статистика рынка — только в режимах demo /
    public_confirmed / partial; «ничего не найдено» — только после успешных
    проверок; динамика — только при сопоставимом покрытии."""
    if source is not None and not source.market_allowed:
        blocked = market_blocked_text(title, source, tz, heading="Спрос за последние 24 часа")
        return blocked + ("\n\n" + "\n".join(coverage_lines(cov, "сутки")) if cov is not None else "")
    lines = [title, "", "Спрос за последние 24 часа", ""]
    show_delta = previous is not None
    if source is not None:
        lines.insert(1, source_banner(source, cov, tz))
        if cov is not None and not cov.observed:
            lines += [NO_CHECKS, ""] + coverage_lines(cov, "сутки") + ["", METHOD_NOTE]
            return "\n".join(lines)
        show_delta = previous is not None and comparable(cov, prev_cov)
    total = f"Всего запросов — {summary.demand_total}"
    if show_delta:
        total += f" ({delta_text(summary.demand_total, previous.demand_total)} к пред. суткам)"
    lines.append(total)
    if source is not None and summary.demand_total == 0:
        lines.append(NOTHING_FOUND)
    for t in ("availability", "purchase", "delivery", "price"):
        if summary.by_type[t] or t != "price":
            lines.append(f"{DEMAND_TYPE_LABELS[t]} — {summary.by_type[t]}")
    top = _top_products(summary, 6)
    if top:
        lines += ["", "Популярные препараты:", ""] + top
    if summary.new_terms:
        lines += ["", "🆕 Новые названия для проверки: " + str(len(summary.new_terms))]
    extra = []
    if summary.demand_possible_geo:
        extra.append(f"возможно Тбилиси — {summary.demand_possible_geo}")
    if summary.seller_ads:
        extra.append(f"реклама продавцов — {summary.seller_ads}")
    if extra:
        lines += ["", "Вне основной статистики: " + ", ".join(extra)]
    if source is not None:
        lines += ["", _disputed(summary)]
        if previous is not None and not show_delta:
            lines.append(not_comparable(cov, prev_cov))
        lines += [""] + coverage_lines(cov, "сутки")
    lines += ["", METHOD_NOTE]
    return "\n".join(lines)


def _delta(current: float, previous: PeriodSummary | None, attr) -> str:
    if previous is None:
        return ""
    return f" ({delta_text(current, attr(previous))})"


def format_today(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    lines = [f"{title}", f"📊 Спрос — {summary.period.label.lower()} ({summary.period.start:%d.%m.%Y})", ""]
    lines.append(f"Всего запросов — {summary.demand_total}{_delta(summary.demand_total, previous, lambda p: p.demand_total)}")
    for t in DEMAND_TYPES:
        lines.append(f"{DEMAND_TYPE_LABELS[t]} — {summary.by_type[t]}")
    top = _top_products(summary, 5)
    if top:
        lines += ["", "Препараты:"] + top
    lines += [
        "",
        f"Обработано публикаций — {summary.processed}",
        f"Возможно Тбилиси (не в статистике) — {summary.demand_possible_geo}",
        f"Намерение не распознано (не в статистике) — {summary.categories.get('UNCERTAIN', 0)}",
        f"Реклама продавцов (не в статистике) — {summary.seller_ads}",
    ]
    return "\n".join(lines)


def not_comparable(cur: Coverage | None, prev: Coverage | None) -> str:
    return f"{NOT_COMPARABLE}: {not_comparable_reason(cur, prev)}."


def format_trend(title: str, rows: list[dict], label: str, coverage: dict[str, tuple[int, int]] | None = None) -> str:
    """coverage — {день: (выполнено, плановых)}: дни без проверок — «—»
    вместо нуля, дни с неполным наблюдением — «⚠️ NN%»."""
    lines = [title, f"📈 Динамика спроса — {label}", ""]
    if not rows:
        return "\n".join(lines + ["Нет данных."])
    peak = max((r["total"] for r in rows), default=0) or 1
    marked = False
    for r in rows[-31:]:
        day = f"{r['day'][8:10]}.{r['day'][5:7]}"
        ok, planned = (coverage or {}).get(r["day"], (None, None))
        if coverage is not None and not ok:
            lines.append(f"{day}    —  " + ("проверок не было" if planned else "наблюдение не велось"))
            marked = True
            continue
        bar = "▇" * max(0, round(10 * r["total"] / peak)) if r["total"] else "·"
        line = f"{day}  {r['total']:>3}  {bar}"
        if coverage is not None and planned and ok / planned < COMPLETE_RATIO:
            line += f"  ⚠️ {ok / planned:.0%} проверок"
            marked = True
        lines.append(line)
    if len(rows) > 31:
        lines.append(f"(показаны последние 31 из {len(rows)} дней; полностью — в Excel)")
    if marked:
        lines += ["", TREND_GAPS_NOTE]
    return "\n".join(lines)


def format_products(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    lines = [title, f"💊 Популярные препараты — {summary.period.label}", ""]
    if not summary.products:
        return "\n".join(lines + ["Пока нет запросов с названием препарата."])
    for name, count in summary.products.most_common(15):
        change = f", {delta_text(count, previous.products[name])}" if previous is not None else ""
        lines.append(f"{name} — {count} ({summary.product_share(name):.0%} запросов{change})")
    lines += ["", f"Запросов спроса всего — {summary.demand_total}"]
    lines.append("Одна публикация может упоминать несколько препаратов.")
    return "\n".join(lines)


def format_new_terms(title: str, terms: list) -> str:
    lines = [title, "🆕 Новые названия препаратов (на проверку)", ""]
    if not terms:
        return "\n".join(lines + ["Новых названий нет."])
    for t in terms:
        lines.append(f"• {t.term} — {t.occurrences} публ., с {t.first_day}")
    lines += [
        "",
        "✅ — добавить в справочник вручную (config/threads/*.yaml), ❌ — отклонить.",
        "Система не сопоставляет названия с действующими веществами.",
    ]
    return "\n".join(lines)


def format_delivery(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    current = summary.by_type["delivery"]
    lines = [
        title, f"🚚 Спрос на доставку — {summary.period.label}", "",
        f"Запросов доставки — {current}{_delta(current, previous, lambda p: p.by_type['delivery'])}",
        f"Доля в спросе — {current / summary.demand_total:.0%}" if summary.demand_total else "Доля в спросе — 0%",
    ]
    return "\n".join(lines)


def format_stats(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    s = summary
    langs = ", ".join(f"{k} {v}" for k, v in s.languages.most_common()) or "—"
    lines = [
        title, f"📋 Статистика — {s.period.label}", "",
        f"Обработано публикаций — {s.processed}",
        f"Релевантных запросов (Тбилиси) — {s.demand_total}{_delta(s.demand_total, previous, lambda p: p.demand_total)}",
    ]
    for t in DEMAND_TYPES:
        lines.append(f"  {DEMAND_TYPE_LABELS[t]} — {s.by_type[t]}")
    lines += [
        f"Спрос вне основной статистики: возможно Тбилиси — {s.demand_possible_geo}, "
        f"география неизвестна — {s.demand_unknown_geo}, другой город — {s.demand_other_city}",
        f"Намерение не распознано (спорные) — {s.categories.get('UNCERTAIN', 0)}",
        f"Реклама продавцов — {s.seller_ads}",
        f"Языки запросов — {langs}",
        f"Новых названий — {len(s.new_terms)}",
        "",
        f"API-запросов — {s.api_requests} (непустых {s.api_nonempty}, ошибок {s.api_errors}, 429 — {s.api_rate_limited})",
        f"Исключено дубликатов — {s.duplicates}",
        f"AI-классификаций — {s.ai_calls}, стоимость ${s.ai_cost_usd:.2f}",
        "",
        METHOD_NOTE,
    ]
    return "\n".join(lines)


def format_settings(title: str, info: dict) -> str:
    lines = [
        title, "⚙️ Настройки", "",
        f"Направление — {'🟢 включено' if info['enabled'] else '⚪ выключено'}",
        f"Сбор — {info['collector']}",
        f"Токен Threads — {info['token']}",
        f"Бюджет API — {info['budget']}",
        f"Плановая частота — {info['pace']}",
        f"Порог релевантности — {info['threshold']}",
        f"Поисковых запросов — {info['queries']}",
        f"AI-этап — {info['ai']}",
        f"Ежедневный отчёт — {info['daily']}",
    ]
    return "\n".join(lines)


def format_intake(title: str, requests: list, total_new: int) -> str:
    lines = [title, "📥 Входящие заявки (добровольные, с согласием)", ""]
    if not requests:
        lines.append("Заявок нет.")
    for r in requests:
        lines.append(f"#{r.id} · {r.created_at:%d.%m %H:%M} UTC · {r.status}")
        lines.append(f"   {r.request_text[:120]}")
        lines.append(f"   город: {r.city} · контакт: {r.contact}")
    lines += [
        "",
        f"Новых — {total_new}.",
        "Заявки не связаны с мониторингом Threads: их оставляют сами клиенты через форму с согласием.",
    ]
    return "\n".join(lines)
