"""callback_data раздела Threads-аналитики (например «💊 Медицина |
Тбилиси») — отдельный namespace "thr_", не пересекающийся с acc_*/camp_*/
limits_*/dmc_*/dmd_* (см. keyboards.py, dm_campaign_callbacks.py).

Без Telethon — чистое кодирование. callback_data публичны: направление,
период, id заявки и ссылка на термин проверяются server-side на каждом
нажатии (ThreadsController + ThreadsPanelService)."""

import re
from dataclasses import dataclass

MAX_CALLBACK_BYTES = 64
_PREFIX = "thr_"

VIEW_TODAY = "td"
VIEW_TREND = "tr"
VIEW_PRODUCTS = "pr"
VIEW_NEW_TERMS = "nw"
VIEW_DELIVERY = "dl"
VIEW_INTAKE = "in"
VIEW_STATS = "st"
VIEW_EXCEL = "xl"
VIEW_SETTINGS = "se"
VIEW_SOURCE = "so"
VIEW_OPERATORS = "op"       # работа операторов за период (статистика сотрудников)
# Подразделы «💊 Медицина | Тбилиси» (очередь обсуждений и управление).
VIEW_NEW_LIST = "nq"        # 🔥 Новые обсуждения
VIEW_WORK_LIST = "wq"       # 🙋 В работе
VIEW_DONE_LIST = "dq"       # ✅ Обработанные
VIEW_HISTORY = "hq"         # 📋 История
VIEW_STATS_MAIN = "sm"      # 📊 Статистика (сводка + отчёты)
VIEW_DICTIONARY = "dc"      # 💊 Словарь препаратов
VIEW_MEMBERS = "ow"         # 👥 Операторы (состав, роли, уведомления)
LIST_VIEWS = (VIEW_NEW_LIST, VIEW_WORK_LIST, VIEW_DONE_LIST, VIEW_HISTORY)
VIEWS = frozenset({
    VIEW_TODAY, VIEW_TREND, VIEW_PRODUCTS, VIEW_NEW_TERMS, VIEW_DELIVERY, VIEW_INTAKE, VIEW_STATS,
    VIEW_EXCEL, VIEW_SETTINGS, VIEW_SOURCE, VIEW_OPERATORS, VIEW_STATS_MAIN, VIEW_DICTIONARY, VIEW_MEMBERS,
    *LIST_VIEWS,
})
# Экраны с выбором периода и период по умолчанию.
PERIOD_VIEWS = {
    VIEW_TREND: "30d", VIEW_PRODUCTS: "7d", VIEW_DELIVERY: "7d", VIEW_STATS: "7d", VIEW_EXCEL: "30d",
    VIEW_OPERATORS: "7d", VIEW_STATS_MAIN: "today",
}
MAX_PAGE = 999
PERIOD_KEYS = ("today", "yesterday", "7d", "30d", "90d")
PERIOD_CUSTOM = "c"
NO_PERIOD = "-"

INTAKE_ACTIONS = {"w": "in_progress", "d": "done", "x": "declined", "del": None}

_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_REF_RE = re.compile(r"^[0-9a-f]{10}$")


@dataclass(frozen=True)
class ThreadsCallback:
    kind: str  # home | view | toggle | term | intake | page | notify | demo | source
    direction: str
    view: str | None = None
    period: str | None = None
    enabled: bool | None = None
    approve: bool | None = None
    ref: str | None = None
    intake_id: int | None = None
    intake_action: str | None = None
    page: int | None = None


def is_threads_callback(data: bytes | None) -> bool:
    return bool(data) and data.startswith(_PREFIX.encode("ascii"))


def _pack(payload: str) -> bytes:
    raw = payload.encode("ascii")
    if len(raw) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data длиннее {MAX_CALLBACK_BYTES} байт: {payload!r}")
    return raw


def _check_direction(direction: str) -> None:
    if not _ID_RE.match(direction):
        raise ValueError(f"недопустимый id направления {direction!r}")


def home(direction: str) -> bytes:
    _check_direction(direction)
    return _pack(f"{_PREFIX}h:{direction}")


def view(direction: str, view_code: str, period: str | None = None) -> bytes:
    _check_direction(direction)
    if view_code not in VIEWS:
        raise ValueError(view_code)
    if period is None:
        period = PERIOD_VIEWS.get(view_code, NO_PERIOD)
    return _pack(f"{_PREFIX}v:{direction}:{view_code}:{period}")


def toggle(direction: str, enabled: bool) -> bytes:
    _check_direction(direction)
    return _pack(f"{_PREFIX}s:{direction}:{int(enabled)}")


def term(direction: str, ref: str, approve: bool) -> bytes:
    _check_direction(direction)
    return _pack(f"{_PREFIX}t:{direction}:{'a' if approve else 'r'}:{ref}")


def intake(direction: str, intake_id: int, action: str) -> bytes:
    _check_direction(direction)
    if action not in INTAKE_ACTIONS:
        raise ValueError(action)
    return _pack(f"{_PREFIX}i:{direction}:{action}:{int(intake_id)}")


def page(direction: str, list_view: str, number: int) -> bytes:
    """Страница списка (новые / в работе / обработанные / история)."""
    _check_direction(direction)
    if list_view not in LIST_VIEWS or not 0 <= int(number) <= MAX_PAGE:
        raise ValueError(list_view)
    return _pack(f"{_PREFIX}g:{direction}:{list_view}:{int(number)}")


def notify(direction: str, enabled: bool) -> bytes:
    """Свои уведомления о новых обсуждениях: включить / выключить."""
    _check_direction(direction)
    return _pack(f"{_PREFIX}n:{direction}:{int(enabled)}")


DEMO_ACTIONS = ("menu", "on", "more", "reset", "off")
# Фильтр статистики по источнику: все / Threads / Telegram.
SOURCE_ALL, SOURCE_THREADS, SOURCE_TELEGRAM = "all", "th", "tg"
SOURCES = (SOURCE_ALL, SOURCE_THREADS, SOURCE_TELEGRAM)


def stats_source(direction: str, source: str, period: str) -> bytes:
    """«📊 Статистика» с фильтром по источнику (период сохраняется)."""
    _check_direction(direction)
    if source not in SOURCES or (period not in PERIOD_KEYS):
        raise ValueError((source, period))
    return _pack(f"{_PREFIX}f:{direction}:{source}:{period}")
_DEMO_PREFIX = f"{_PREFIX}d:"


def demo(direction: str, action: str) -> bytes:
    """Демо-режим раздела (только администраторам): экран и действия."""
    _check_direction(direction)
    if action not in DEMO_ACTIONS:
        raise ValueError(action)
    return _pack(f"{_DEMO_PREFIX}{direction}:{action}")


def is_demo_callback(data: bytes | None) -> bool:
    return bool(data) and data.startswith(_DEMO_PREFIX.encode("ascii"))


def decode(data: bytes | None) -> ThreadsCallback | None:
    """None — не наш или повреждённый callback."""
    if not is_threads_callback(data):
        return None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    parts = text[len(_PREFIX):].split(":")
    kind, args = parts[0], parts[1:]
    if not args or not _ID_RE.match(args[0]):
        return None
    direction = args[0]
    if kind == "h" and len(args) == 1:
        return ThreadsCallback("home", direction)
    if kind == "v" and len(args) == 3:
        view_code, period = args[1], args[2]
        if view_code not in VIEWS:
            return None
        if period not in PERIOD_KEYS and period not in (PERIOD_CUSTOM, NO_PERIOD):
            return None
        return ThreadsCallback("view", direction, view=view_code, period=period)
    if kind == "s" and len(args) == 2 and args[1] in ("0", "1"):
        return ThreadsCallback("toggle", direction, enabled=args[1] == "1")
    if kind == "t" and len(args) == 3 and args[1] in ("a", "r") and _REF_RE.match(args[2]):
        return ThreadsCallback("term", direction, approve=args[1] == "a", ref=args[2])
    if kind == "i" and len(args) == 3 and args[1] in INTAKE_ACTIONS and args[2].isdigit():
        return ThreadsCallback("intake", direction, intake_action=args[1], intake_id=int(args[2]))
    if (kind == "g" and len(args) == 3 and args[1] in LIST_VIEWS and args[2].isdigit()
            and len(args[2]) <= 3):
        return ThreadsCallback("page", direction, view=args[1], page=int(args[2]))
    if kind == "n" and len(args) == 2 and args[1] in ("0", "1"):
        return ThreadsCallback("notify", direction, enabled=args[1] == "1")
    if kind == "d" and len(args) == 2 and args[1] in DEMO_ACTIONS:
        return ThreadsCallback("demo", direction, ref=args[1])
    if kind == "f" and len(args) == 3 and args[1] in SOURCES and args[2] in PERIOD_KEYS:
        return ThreadsCallback("source", direction, view=VIEW_STATS_MAIN, period=args[2], ref=args[1])
    return None
