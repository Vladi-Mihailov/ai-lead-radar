"""Тексты экранов раздела направления, связанных с очередью обсуждений:
списки карточек, история действий, состав операторов, сводная статистика,
словарь препаратов. Без Telethon и без доступа к БД — только форматирование
того, что передал ThreadsPanelService.

Ни в одном экране нет текстов публикаций, авторов и ссылок: карточка — это
номер, категория спроса, время и статус; ссылку оператор получает только в
самой карточке после «🙋 Взять в работу»."""

from dataclasses import dataclass
from datetime import datetime, tzinfo

from reader.threads_monitor.config import ROLE_ADMIN, OperatorQueueConfig
from reader.threads_monitor.operator_queue import (
    ACTION_LABELS,
    ANSWERED,
    CATEGORY_LABELS,
    IRRELEVANT,
    NEW,
    STATUS_LABELS,
    TAKEN,
    LogEntry,
    QueueItem,
    QueueStats,
    ago,
    card_number,
    format_staff_stats,
)

LIST_NEW = "new"
LIST_WORK = "work"
LIST_DONE = "done"
LIST_TITLES = {
    LIST_NEW: "🔥 Новые обсуждения",
    LIST_WORK: "🙋 В работе",
    LIST_DONE: "✅ Обработанные",
}
QUEUE_OFF = ("Очередь обсуждений выключена (operator_queue.enabled: false). Карточки начнут приходить "
             "после одобрения публичного поиска Threads и решения владельца о включении.")
ROLE_LABELS = {ROLE_ADMIN: "администратор", "operator": "оператор"}


@dataclass(frozen=True)
class QueueCounts:
    new: int
    taken: int
    mine: int


def _local(moment: datetime | None, tz: tzinfo) -> str:
    return moment.astimezone(tz).strftime("%d.%m %H:%M") if moment else "—"


def _who(cfg: OperatorQueueConfig, uid: int | None) -> str:
    if uid is None:
        return "система"
    return cfg.operator_label(uid) or "сотрудник вне списка"


def home_status(counts: QueueCounts | None, role: str, notify: bool | None) -> list[str]:
    lines = []
    if counts is not None:
        lines.append(f"🔥 Новых — {counts.new} · 🙋 В работе — {counts.taken}"
                     + (f" (у вас — {counts.mine})" if counts.mine else ""))
    role_text = f"Роль: {ROLE_LABELS.get(role, role)}"
    if notify is not None:
        role_text += " · " + ("🔔 уведомления включены" if notify else "🔕 уведомления выключены")
    lines.append(role_text)
    return lines


def item_button_label(item: QueueItem, cfg: OperatorQueueConfig, viewer_id: int) -> str:
    category = CATEGORY_LABELS.get(item.category, item.category)
    if item.status == TAKEN:
        tail = "у вас" if item.operator_id == viewer_id else _who(cfg, item.operator_id)
        return f"{item.number} · {category} · {tail}"
    if item.status in (ANSWERED, IRRELEVANT):
        return f"{item.number} · {'✅' if item.status == ANSWERED else '❌'} · {_who(cfg, item.operator_id)}"
    if item.status != NEW:
        return f"{item.number} · {STATUS_LABELS.get(item.status, item.status)}"
    return f"{item.number} · {category}"


def format_list(kind: str, items: list[QueueItem], total: int, page: int, pages: int,
                cfg: OperatorQueueConfig, viewer_id: int, now: datetime, tz: tzinfo) -> str:
    title = LIST_TITLES[kind]
    lines = [f"{title} — {total}"]
    if pages > 1:
        lines[0] += f" (стр. {page + 1} из {pages})"
    if not items:
        lines.append({
            LIST_NEW: "Свободных обсуждений нет — новые карточки придут уведомлением.",
            LIST_WORK: "Сейчас никто не работает над обсуждениями.",
            LIST_DONE: "Обработанных обсуждений пока нет.",
        }[kind])
        return "\n".join(lines)
    lines.append("")
    for item in items:
        category = CATEGORY_LABELS.get(item.category, item.category)
        if kind == LIST_NEW:
            lines.append(f"{item.number} · {category} · опубликовано {ago(item.posted_at, now)}")
        elif kind == LIST_WORK:
            who = "у вас" if item.operator_id == viewer_id else _who(cfg, item.operator_id)
            lines.append(f"{item.number} · {category} · {who} · взято {_local(item.taken_at, tz)}")
        else:
            status = STATUS_LABELS.get(item.status, item.status)
            who = f" · {_who(cfg, item.operator_id)}" if item.status in (ANSWERED, IRRELEVANT) else ""
            lines.append(f"{item.number} · {status}{who} · {_local(item.closed_at, tz)}")
    lines += ["", "Откройте обсуждение кнопкой ниже."]
    return "\n".join(lines)


def format_history(entries: list[LogEntry], total: int, page: int, pages: int,
                   cfg: OperatorQueueConfig, tz: tzinfo) -> str:
    lines = [f"📋 История действий — {total}" + (f" (стр. {page + 1} из {pages})" if pages > 1 else "")]
    if not entries:
        lines.append("Действий пока не было.")
        return "\n".join(lines)
    lines.append("")
    for e in entries:
        action = ACTION_LABELS.get(e.action, e.action)
        subject = card_number(e.item_id) + " · " if e.item_id else ""
        who = "" if e.operator_id is None else f" — {_who(cfg, e.operator_id)}"
        lines.append(f"{_local(e.at, tz)} · {subject}{action}{who}")
    lines += ["", "Хранится только журнал действий сотрудников: без текстов, авторов и ссылок."]
    return "\n".join(lines)


def format_members(cfg: OperatorQueueConfig, notify: dict[int, bool], in_work: dict[int, int],
                   trusted_extra: int = 0) -> str:
    lines = ["👥 Операторы раздела", ""]
    if not cfg.operators:
        lines.append("— никто не назначен")
    for uid, label in cfg.operators:
        role = ROLE_LABELS.get(cfg.role(uid) or "", "—")
        bell = "🔔" if notify.get(uid, True) else "🔕"
        work = in_work.get(uid, 0)
        lines.append(f"• {label} — {role} · {bell} · в работе {work}")
    lines += [
        "",
        "Администратор — весь раздел: статистика, Excel, словарь, сбор, состав операторов, сообщения о "
        "зависшей очереди. Оператор — очередь, история, свои уведомления.",
        "Состав и роли — config/threads_directions.yaml (operator_queue.operators), применяются после "
        "перезапуска админ-бота. Добавить человека может только владелец.",
        f"Карточка без отметки возвращается в очередь через {cfg.take_timeout_minutes} мин "
        f"(предупреждение — за {cfg.warn_before_minutes} мин).",
    ]
    if trusted_extra:
        lines.append(f"Ещё {trusted_extra} доверенных администратора бота видят раздел, но карточек не получают.")
    return "\n".join(lines)


SOURCE_TITLES = {"all": "Все источники", "th": "⚫ Threads", "tg": "🔵 Telegram"}


def format_stats_main(title: str, period_label: str, market_lines: list[str], queue: QueueStats | None,
                      inbound: dict[str, int] | None, *, source: str = "all") -> str:
    lines = [title, f"📊 Статистика — {period_label}", f"Источник — {SOURCE_TITLES.get(source, source)}", ""]
    lines += market_lines
    lines.append("")
    if queue is not None:
        lines += [
            "Карточки операторам" + ("" if source == "all" else f" ({SOURCE_TITLES.get(source, source)})") + ":",
            f"Передано операторам — {queue.created}",
            f"Взято в работу — {queue.taken} · обработано — {queue.processed} "
            f"(✅ ответ {queue.answered}, ❌ неактуально {queue.irrelevant}) · пропусков — {queue.skips}",
            f"Среднее время реакции — {_min(queue.minutes_to_take_mean)} (медиана {_min(queue.minutes_to_take)})",
        ]
        if queue.detect_minutes_median is not None:
            lines.append(f"Задержка обнаружения — медиана {_min(queue.detect_minutes_median)}, "
                         f"90% — до {_min(queue.detect_minutes_p90)}")
    else:
        lines.append("Очередь операторов выключена — показатели обработки появятся после включения.")
    if source == "tg":
        pass   # обращения в ФармМост считаются по метке перехода из Threads
    elif inbound is not None:
        lines.append(f"Добровольные обращения (ФармМост, переход из Threads) — {inbound.get('contacts', 0)}"
                     f" · опросов — {inbound.get('surveys', 0)}")
    else:
        lines.append("Добровольные обращения — раздел «ФармМост» не подключён к этому боту")
    lines.append("Конверсия обращений в заказы — появится после запуска заказов (сейчас продажи выключены)")
    if queue is not None and queue.operators:
        lines += ["", "По операторам:"]
        for st in queue.operators:
            share = f", результат по {st.efficiency:.0%} взятых" if st.efficiency is not None else ""
            lines.append(f"• {st.label}: взято {st.taken}, ответов {st.answered}, неактуально {st.irrelevant}, "
                         f"пропусков {st.skipped}{share}")
    return "\n".join(lines)


def _min(value: float | None) -> str:
    return "—" if value is None else f"{value:g} мин"


def format_dictionary(title: str, products, priority: list[str], new_terms: int, queries: int) -> str:
    """products — Product из словаря направления; priority — приоритетные
    названия из конфигурации (порядок владельца)."""
    lines = [title, "💊 Словарь препаратов", ""]
    by_name = {p.canonical.lower(): p for p in products}
    shown = set()
    if priority:
        lines.append("Приоритетные (ищутся чаще):")
        for name in priority:
            p = by_name.get(name.lower())
            if p is None:
                lines.append(f"• {name} — нет в словаре")
                continue
            shown.add(p.canonical)
            lines.append(f"• {_product_line(p)}")
        lines.append("")
    rest = [p for p in products if p.canonical not in shown]
    if rest:
        lines.append(f"Остальные ({len(rest)}): " + ", ".join(p.canonical for p in rest[:40])
                     + (" …" if len(rest) > 40 else ""))
        lines.append("")
    lines += [
        f"Поисковых запросов направления — {queries}",
        f"Новых названий на проверке — {new_terms}",
        "Вещество указано только там, где соответствие подтверждено; замены препаратов не предлагаются.",
    ]
    return "\n".join(lines)


def _product_line(p) -> str:
    forms = len(p.forms)
    substance = p.substance if p.substance and p.substance_status == "confirmed" else "вещество не подтверждено"
    return f"{p.canonical} — {substance}; вариантов написания: {forms}"


def staff_sheet(stats: QueueStats) -> list[list]:
    rows: list[list] = [["Сотрудник", "Взято", "Обработано", "Неактуально", "Пропусков", "Возвратов",
                         "Доля взятых с результатом", "Медиана до взятия, мин", "Медиана до отметки, мин"]]
    for st in stats.operators:
        rows.append([st.label, st.taken, st.answered, st.irrelevant, st.skipped, st.returned + st.auto_returned,
                     st.efficiency if st.efficiency is not None else "", st.minutes_to_take or "",
                     st.minutes_to_close or ""])
    return rows


def queue_sheet(stats: QueueStats, inbound: dict[str, int] | None) -> list[list]:
    return [
        ["Показатель", "Значение"],
        ["Передано операторам", stats.created],
        ["Взято в работу", stats.taken],
        ["Обработано", stats.answered],
        ["Неактуально", stats.irrelevant],
        ["Пропусков", stats.skips],
        ["Пропущено всеми", stats.skipped_all],
        ["Возвратов в очередь", stats.returned],
        ["Истекло без ответа", stats.expired],
        ["Среднее время реакции, мин", stats.minutes_to_take_mean if stats.minutes_to_take_mean is not None else ""],
        ["Медиана времени реакции, мин", stats.minutes_to_take if stats.minutes_to_take is not None else ""],
        ["Задержка обнаружения, медиана, мин",
         stats.detect_minutes_median if stats.detect_minutes_median is not None else ""],
        ["Задержка обнаружения, 90%, мин", stats.detect_minutes_p90 if stats.detect_minutes_p90 is not None else ""],
        ["Добровольные обращения (ФармМост, из Threads)", "" if inbound is None else inbound.get("contacts", 0)],
        ["Конверсия обращений в заказы", "появится после запуска заказов"],
    ]


__all__ = [
    "LIST_DONE", "LIST_NEW", "LIST_TITLES", "LIST_WORK", "QUEUE_OFF", "QueueCounts", "format_dictionary",
    "format_history", "format_list", "format_members", "format_staff_stats", "format_stats_main", "home_status",
    "item_button_label", "queue_sheet", "staff_sheet",
]
