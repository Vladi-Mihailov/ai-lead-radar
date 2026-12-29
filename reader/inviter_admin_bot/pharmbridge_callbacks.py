"""callback_data раздела «🌉 ФармМост | Тбилиси» — отдельный namespace
"pbr_", не пересекающийся с acc_*/camp_*/limits_*/dmc_*/dmd_*/thr_*.

Без Telethon — чистое кодирование. callback_data публичны: id обращения,
статус, менеджер и поля наблюдения проверяются server-side на каждом
нажатии (PharmBridgeController + PharmBridgePanel + PharmBridgeStore).

Формат (ASCII, ≤ 64 байт):
  pbr_h                                 главный экран раздела
  pbr_v:<view>:<period>                 экраны su/ra/xl (period d|w|m|c), dy (d|w|m), so, se, mo
  pbr_q:<filter>:<page>                 очередь (filter n|a|m|x)
  pbr_c:<id>                            карточка обращения
  pbr_t:<id>                            взять себе
  pbr_a:<id>                            выбор ответственного
  pbr_m:<id>:<manager_id>               назначить ответственного
  pbr_s:<id>:<status>                   сменить статус
  pbr_o[:drug[:kind[:count[:channel[:day]]]]]      шаги ручного ввода (day — дней от 2020-01-01)
  pbr_O:drug:kind:count:channel:day:<nonce>        сохранить наблюдение
  pbr_ok:<drug>:<kind>                  «другое число» (ввод текстом)
  pbr_ol                                мои наблюдения
  pbr_od:<id>                           удалить своё наблюдение
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta

from reader.pharmbridge import storage as st

MAX_CALLBACK_BYTES = 64
_PREFIX = "pbr_"

VIEW_SUMMARY = "su"
VIEW_RATING = "ra"
VIEW_DYNAMICS = "dy"
VIEW_EXCEL = "xl"
VIEW_SOURCES = "so"
VIEW_SETTINGS = "se"
VIEW_MANUAL = "mo"
VIEWS = frozenset({VIEW_SUMMARY, VIEW_RATING, VIEW_DYNAMICS, VIEW_EXCEL, VIEW_SOURCES, VIEW_SETTINGS, VIEW_MANUAL})
PERIOD_VIEWS = {VIEW_SUMMARY: "w", VIEW_RATING: "w", VIEW_EXCEL: "m", VIEW_DYNAMICS: "w"}
PERIODS = ("d", "w", "m")
PERIOD_CUSTOM = "c"
NO_PERIOD = "-"
FILTERS = ("n", "a", "m", "x")
STATUS_CODES = {
    "w": st.IN_PROGRESS, "a": st.ANSWERED, "c": st.CLOSED, "n": st.NEW, "d": st.DECLINED, "e": st.DELETED,
}
STATUS_TO_CODE = {v: k for k, v in STATUS_CODES.items()}
KIND_CODES = {"av": "availability", "pu": "purchase", "de": "delivery", "pr": "price"}
KIND_TO_CODE = {v: k for k, v in KIND_CODES.items()}
CHANNEL_CODES = {"tm": "threads_manual", "so": "social", "in": "inbound", "of": "offline"}
CHANNEL_TO_CODE = {v: k for k, v in CHANNEL_CODES.items()}

_SLUG_RE = re.compile(r"^[a-z0-9_]{1,24}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{8}$")


@dataclass(frozen=True)
class PbrCallback:
    kind: str                     # home | view | queue | card | take | assign_menu | assign | status |
                                  # manual | manual_save | manual_count | manual_list | manual_delete
    view: str | None = None
    period: str | None = None
    flt: str | None = None
    page: int = 0
    contact_id: int | None = None
    manager_id: int | None = None
    status: str | None = None
    picked: dict | None = None
    nonce: str | None = None
    obs_id: int | None = None


def is_pharmbridge_callback(data: bytes | None) -> bool:
    return bool(data) and data.startswith(_PREFIX.encode("ascii"))


def _pack(payload: str) -> bytes:
    raw = (_PREFIX + payload).encode("ascii")
    if len(raw) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data длиннее {MAX_CALLBACK_BYTES} байт: {payload!r}")
    return raw


def home() -> bytes:
    return _pack("h")


def view(view_code: str, period: str | None = None) -> bytes:
    if view_code not in VIEWS:
        raise ValueError(view_code)
    if period is None:
        period = PERIOD_VIEWS.get(view_code, NO_PERIOD)
    return _pack(f"v:{view_code}:{period}")


def queue(flt: str = "n", page: int = 0) -> bytes:
    if flt not in FILTERS:
        raise ValueError(flt)
    return _pack(f"q:{flt}:{int(page)}")


def card(contact_id: int) -> bytes:
    return _pack(f"c:{int(contact_id)}")


def take(contact_id: int) -> bytes:
    return _pack(f"t:{int(contact_id)}")


def assign_menu(contact_id: int) -> bytes:
    return _pack(f"a:{int(contact_id)}")


def assign(contact_id: int, manager_id: int) -> bytes:
    return _pack(f"m:{int(contact_id)}:{int(manager_id)}")


def status(contact_id: int, new_status: str) -> bytes:
    return _pack(f"s:{int(contact_id)}:{STATUS_TO_CODE[new_status]}")


def manual(picked: dict | None = None) -> bytes:
    parts = _picked_parts(picked or {})
    return _pack(":".join(["o"] + parts))


def manual_save(picked: dict, nonce: str) -> bytes:
    parts = _picked_parts(picked)
    if len(parts) != 5 or not _NONCE_RE.match(nonce):
        raise ValueError("неполное наблюдение")
    return _pack(":".join(["O"] + parts + [nonce]))


def manual_count(drug: str, kind: str) -> bytes:
    return _pack(f"ok:{drug}:{KIND_TO_CODE[kind]}")


def manual_list() -> bytes:
    return _pack("ol")


def manual_delete(obs_id: int) -> bytes:
    return _pack(f"od:{int(obs_id)}")


def _picked_parts(picked: dict) -> list[str]:
    parts: list[str] = []
    if picked.get("drug") is None:
        return parts
    if not _SLUG_RE.match(picked["drug"]):
        raise ValueError(picked["drug"])
    parts.append(picked["drug"])
    if picked.get("kind") is None:
        return parts
    parts.append(KIND_TO_CODE[picked["kind"]])
    if picked.get("count") is None:
        return parts
    parts.append(str(int(picked["count"])))
    if picked.get("channel") is None:
        return parts
    parts.append(CHANNEL_TO_CODE[picked["channel"]])
    if picked.get("day") is None:
        return parts
    # Абсолютная дата, а не «сегодня − N»: подтверждение в 23:59 и сохранение
    # в 00:01 не должны сдвигать день наблюдения.
    parts.append(str((picked["day"] - DAY_EPOCH).days))
    return parts


DAY_EPOCH = date(2020, 1, 1)


def _parse_picked(args: list[str]) -> dict | None:
    picked: dict = {}
    if len(args) > 5:
        return None
    if args:
        if not _SLUG_RE.match(args[0]):
            return None
        picked["drug"] = args[0]
    if len(args) > 1:
        if args[1] not in KIND_CODES:
            return None
        picked["kind"] = KIND_CODES[args[1]]
    if len(args) > 2:
        if not args[2].isdigit() or not 1 <= int(args[2]) <= st.MAX_OBSERVATION_COUNT:
            return None
        picked["count"] = int(args[2])
    if len(args) > 3:
        if args[3] not in CHANNEL_CODES:
            return None
        picked["channel"] = CHANNEL_CODES[args[3]]
    if len(args) > 4:
        if not args[4].isdigit() or len(args[4]) > 6:
            return None
        picked["day"] = DAY_EPOCH + timedelta(days=int(args[4]))
    return picked


def decode(data: bytes | None) -> PbrCallback | None:
    """None — не наш или повреждённый callback."""
    if not is_pharmbridge_callback(data):
        return None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    parts = text[len(_PREFIX):].split(":")
    kind, args = parts[0], parts[1:]
    if kind == "h" and not args:
        return PbrCallback("home")
    if kind == "v" and len(args) == 2 and args[0] in VIEWS:
        if args[1] not in PERIODS + (PERIOD_CUSTOM, NO_PERIOD):
            return None
        return PbrCallback("view", view=args[0], period=args[1])
    if kind == "q" and len(args) == 2 and args[0] in FILTERS and args[1].isdigit():
        return PbrCallback("queue", flt=args[0], page=int(args[1]))
    if kind in ("c", "t", "a") and len(args) == 1 and args[0].isdigit():
        return PbrCallback({"c": "card", "t": "take", "a": "assign_menu"}[kind], contact_id=int(args[0]))
    if kind == "m" and len(args) == 2 and args[0].isdigit() and args[1].isdigit():
        return PbrCallback("assign", contact_id=int(args[0]), manager_id=int(args[1]))
    if kind == "s" and len(args) == 2 and args[0].isdigit() and args[1] in STATUS_CODES:
        return PbrCallback("status", contact_id=int(args[0]), status=STATUS_CODES[args[1]])
    if kind == "o":
        picked = _parse_picked(args)
        return PbrCallback("manual", picked=picked) if picked is not None else None
    if kind == "O" and len(args) == 6 and _NONCE_RE.match(args[5]):
        picked = _parse_picked(args[:5])
        if picked is None or len(picked) != 5:
            return None
        return PbrCallback("manual_save", picked=picked, nonce=args[5])
    if kind == "ok" and len(args) == 2 and _SLUG_RE.match(args[0]) and args[1] in KIND_CODES:
        return PbrCallback("manual_count", picked={"drug": args[0], "kind": KIND_CODES[args[1]]})
    if kind == "ol" and not args:
        return PbrCallback("manual_list")
    if kind == "od" and len(args) == 1 and args[0].isdigit():
        return PbrCallback("manual_delete", obs_id=int(args[0]))
    return None
