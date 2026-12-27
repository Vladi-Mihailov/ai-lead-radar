"""Тексты Telegram: отчёты и экраны раздела направления.

Только агрегаты: ни одного текста публикации, ссылки или автора.
"""

from reader.threads_monitor.stats import (
    DEMAND_TYPE_LABELS,
    DEMAND_TYPES,
    PeriodSummary,
    delta_text,
)

METHOD_NOTE = (
    "ℹ️ Это обнаруженный через поиск Threads публичный спрос, а не оценка всего рынка."
)


def _top_products(summary: PeriodSummary, limit: int = 8) -> list[str]:
    return [f"{name} — {count}" for name, count in summary.products.most_common(limit)]


def format_daily_report(title: str, summary: PeriodSummary, previous: PeriodSummary | None = None) -> str:
    lines = [title, "", "Спрос за последние 24 часа", ""]
    total = f"Всего запросов — {summary.demand_total}"
    if previous is not None:
        total += f" ({delta_text(summary.demand_total, previous.demand_total)} к пред. суткам)"
    lines.append(total)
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
    lines += ["", METHOD_NOTE]
    return "\n".join(lines)


def format_today(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    lines = [f"{title}", f"📊 Спрос — {summary.period.label.lower()} ({summary.period.start:%d.%m.%Y})", ""]
    lines.append(f"Всего запросов — {summary.demand_total} ({delta_text(summary.demand_total, previous.demand_total)})")
    for t in DEMAND_TYPES:
        lines.append(f"{DEMAND_TYPE_LABELS[t]} — {summary.by_type[t]}")
    top = _top_products(summary, 5)
    if top:
        lines += ["", "Препараты:"] + top
    lines += [
        "",
        f"Обработано публикаций — {summary.processed}",
        f"Возможно Тбилиси (не в статистике) — {summary.demand_possible_geo}",
        f"Реклама продавцов (не в статистике) — {summary.seller_ads}",
    ]
    return "\n".join(lines)


def format_trend(title: str, rows: list[dict], label: str) -> str:
    lines = [title, f"📈 Динамика спроса — {label}", ""]
    if not rows:
        return "\n".join(lines + ["Нет данных."])
    peak = max((r["total"] for r in rows), default=0) or 1
    for r in rows[-31:]:
        bar = "▇" * max(0, round(10 * r["total"] / peak)) if r["total"] else "·"
        lines.append(f"{r['day'][8:10]}.{r['day'][5:7]}  {r['total']:>3}  {bar}")
    if len(rows) > 31:
        lines.append(f"(показаны последние 31 из {len(rows)} дней; полностью — в Excel)")
    return "\n".join(lines)


def format_products(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    lines = [title, f"💊 Популярные препараты — {summary.period.label}", ""]
    if not summary.products:
        return "\n".join(lines + ["Пока нет запросов с названием препарата."])
    for name, count in summary.products.most_common(15):
        lines.append(
            f"{name} — {count} ({summary.product_share(name):.0%} запросов, "
            f"{delta_text(count, previous.products[name])})"
        )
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
        f"Запросов доставки — {current} ({delta_text(current, previous.by_type['delivery'])})",
        f"Доля в спросе — {current / summary.demand_total:.0%}" if summary.demand_total else "Доля в спросе — 0%",
    ]
    return "\n".join(lines)


def format_stats(title: str, summary: PeriodSummary, previous: PeriodSummary) -> str:
    s = summary
    langs = ", ".join(f"{k} {v}" for k, v in s.languages.most_common()) or "—"
    lines = [
        title, f"📋 Статистика — {s.period.label}", "",
        f"Обработано публикаций — {s.processed}",
        f"Релевантных запросов (Тбилиси) — {s.demand_total} ({delta_text(s.demand_total, previous.demand_total)})",
    ]
    for t in DEMAND_TYPES:
        lines.append(f"  {DEMAND_TYPE_LABELS[t]} — {s.by_type[t]}")
    lines += [
        f"Спрос вне основной статистики: возможно Тбилиси — {s.demand_possible_geo}, "
        f"география неизвестна — {s.demand_unknown_geo}, другой город — {s.demand_other_city}",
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
