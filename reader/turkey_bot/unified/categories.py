"""Категории результата для пользователя: штрафы, Евразийский тоннель,
платные дороги и мосты (задача 28.12.2026 «понятный результат проверки»).

Источники остаются прежними: штрафы — GİB, тоннель и дороги — один ответ
KGM. Страница KGM — 10 фиксированных разделов операторов (kgm/parser.py),
второй из них — Avrasya Tüneli: долг тоннеля берётся из него, а дороги и
мосты — всё остальное. Одна строка KGM попадает ровно в одну категорию,
поэтому сумма категорий равна сумме KGM и ничего не задваивается. Прямая
проверка Avrasya (avrasyatuneli.com) — только запасной источник тоннеля на
случай, когда KGM тоннель не проверил; ответили оба, но по-разному — в итог
идёт сумма KGM (как и в сохранённом total_amount, models.py::
total_amount_for), а расхождение — пояснением (direct_tunnel_amount).
Выключенная выключателем (error_type "disabled") прямая проверка не
показывается вовсе.

Модуль ничего не запрашивает и ничего не сохраняет: только раскладывает уже
готовые ProviderCheckResult. Отсутствие ответа никогда не превращается в
0 ₺: у категории есть состояние (CategoryState), и итог помечается
неполным, если хотя бы одна категория не проверена."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from reader.turkey_bot.unified.models import (
    DebtItem,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    unchecked_sections,
)

TUNNEL_OPERATOR = "avrasya"

# GİB вне плановой очереди не запрашивается (check_service.py::_check_gib):
# это не сбой сайта, а «в этой проверке не запрашивался».
GIB_NOT_REQUESTED_ERROR_TYPE = "not_requested"

# Выезд строки тоннеля в ответе KGM: поля въезда нет, «выезд» — сторона
# пролива (реальный ответ, tests/fixtures/kgm_sorgulama_m295yb196_success.html).
TUNNEL_EXITS = ("ASYA", "AVRUPA")

CATEGORY_FINES = "fines"
CATEGORY_TUNNEL = "tunnel"
CATEGORY_ROADS = "roads"


class CategoryState(StrEnum):
    OK = "ok"                    # проверено: amount — полная сумма (0 — долга нет)
    PARTIAL = "partial"          # ответили не все операторы: amount — нижняя граница
    UNKNOWN = "unknown"          # источник не ответил: суммы нет
    NO_DATA = "no_data"          # GİB не запрашивался, сохранённых данных нет
    NOT_CHECKED = "not_checked"  # в этой проверке не запрашивался


@dataclass(frozen=True)
class Category:
    key: str
    state: CategoryState
    amount: Decimal = Decimal(0)
    items: tuple[DebtItem, ...] = ()
    # Значение взято из сохранённой проверки, а не из этой: момент той проверки.
    as_of: datetime | None = None
    # Источник не ответил: последняя успешная проверка (в итог не входит).
    last_known_amount: Decimal | None = None
    last_known_at: datetime | None = None
    last_known_items: tuple[DebtItem, ...] = ()
    # Не проверенные разделы KGM внутри категории (ключи операторов).
    unchecked_operators: tuple[str, ...] = ()
    # Тоннель взят из прямой проверки Avrasya, а не из KGM.
    from_direct_source: bool = False

    @property
    def known(self) -> bool:
        return self.state in (CategoryState.OK, CategoryState.PARTIAL)

    @property
    def has_debt(self) -> bool:
        return self.known and self.amount > 0


@dataclass(frozen=True)
class ResultView:
    categories: tuple[Category, ...]
    total: Decimal               # сумма известных категорий (нижняя граница, если не complete)
    complete: bool               # все запрошенные категории проверены полностью
    checked_at: datetime
    any_answer: bool             # хотя бы одна категория проверена в ЭТОЙ проверке (сохранённые — нет)
    notes: tuple[str, ...] = field(default_factory=tuple)
    # Прямая проверка Avrasya ответила иначе, чем раздел тоннеля в KGM: её
    # сумма (в итог не входит, см. модуль).
    direct_tunnel_amount: Decimal | None = None

    def category(self, key: str) -> Category:
        return next(c for c in self.categories if c.key == key)

    @property
    def has_debt(self) -> bool:
        return any(c.has_debt for c in self.categories)

    @property
    def covers_all(self) -> bool:
        """Все три категории запрашивались (или взяты из сохранённой проверки)."""
        return all(c.state != CategoryState.NOT_CHECKED for c in self.categories)


def kgm_item_operator(item: DebtItem) -> str | None:
    """Оператор строки KGM: сохранённый ключ, а у строк, сохранённых до
    28.12.2026 (без ключа), — тоннель по направлению выезда (вторая строка
    описания, см. check_service.py::_kgm_item_description). None — оператор
    дороги неизвестен (старая строка не тоннеля)."""
    if item.operator:
        return item.operator
    lines = (item.description or "").splitlines()
    if len(lines) > 1 and lines[1].strip() in TUNNEL_EXITS:
        return TUNNEL_OPERATOR
    return None


def is_tunnel_item(item: DebtItem) -> bool:
    return kgm_item_operator(item) == TUNNEL_OPERATOR


def _sum(items) -> Decimal:
    return sum((item.amount for item in items), Decimal(0))


def split_kgm(result: ProviderCheckResult | None) -> tuple[Category, Category]:
    """(тоннель, дороги) из одного результата KGM; None — KGM в этой
    проверке не запрашивался."""
    if result is None:
        return (
            Category(CATEGORY_TUNNEL, CategoryState.NOT_CHECKED),
            Category(CATEGORY_ROADS, CategoryState.NOT_CHECKED),
        )
    tunnel_items = tuple(i for i in result.items if is_tunnel_item(i))
    road_items = tuple(i for i in result.items if not is_tunnel_item(i))
    if result.status == ProviderStatus.NO_DEBT:
        return Category(CATEGORY_TUNNEL, CategoryState.OK), Category(CATEGORY_ROADS, CategoryState.OK)
    if result.status == ProviderStatus.HAS_DEBT:
        tunnel_amount = _sum(tunnel_items)
        # Дороги = сумма KGM минус тоннель: сумма категорий всегда равна сумме
        # KGM (итог страницы, сверенный парсером со строками).
        return (
            Category(CATEGORY_TUNNEL, CategoryState.OK, tunnel_amount, tunnel_items),
            Category(CATEGORY_ROADS, CategoryState.OK, result.total_amount - tunnel_amount, road_items),
        )
    unchecked = unchecked_sections(result)
    if not unchecked:
        return Category(CATEGORY_TUNNEL, CategoryState.UNKNOWN), Category(CATEGORY_ROADS, CategoryState.UNKNOWN)
    # Частичный ответ: проверенные разделы — как обычно, непроверенные —
    # без суммы. Тоннель не проверен, только если не ответил его раздел.
    if TUNNEL_OPERATOR in unchecked:
        tunnel = Category(CATEGORY_TUNNEL, CategoryState.UNKNOWN, unchecked_operators=(TUNNEL_OPERATOR,))
    else:
        tunnel = Category(CATEGORY_TUNNEL, CategoryState.OK, _sum(tunnel_items), tunnel_items)
    road_unchecked = tuple(key for key in unchecked if key != TUNNEL_OPERATOR)
    roads = Category(
        CATEGORY_ROADS, CategoryState.PARTIAL if road_unchecked else CategoryState.OK,
        _sum(road_items), road_items, unchecked_operators=road_unchecked,
    )
    return tunnel, roads


def _direct_tunnel(result: ProviderCheckResult | None) -> Category | None:
    """Прямая проверка Avrasya, если она реально ответила (не выключена и
    не ошибка)."""
    if result is None or result.status == ProviderStatus.ERROR:
        return None
    amount = result.total_amount if result.status == ProviderStatus.HAS_DEBT else Decimal(0)
    return Category(CATEGORY_TUNNEL, CategoryState.OK, amount, result.items, from_direct_source=True)


def _with_last_known(category: Category, saved: Category | None, saved_at: datetime | None) -> Category:
    if category.known or saved is None or not saved.known:
        return category
    return Category(
        category.key, category.state, category.amount, category.items,
        unchecked_operators=category.unchecked_operators,
        last_known_amount=saved.amount, last_known_at=saved_at, last_known_items=saved.items,
    )


def build_result_view(
    result: UnifiedCheckResult, *,
    saved_gib: ProviderCheckResult | None = None,
    saved_gib_at: datetime | None = None,
    gib_not_requested: bool = False,
    last_known: dict[str, tuple[ProviderCheckResult, datetime]] | None = None,
) -> ResultView:
    """Категории одной проверки.

    saved_gib — последний успешный GİB, если в этой проверке GİB не
    запрашивался (суточная очередь, gib_not_requested): он ВХОДИТ в итог, с
    датой (as_of), как и раньше. last_known — {провайдер: (результат, момент)}
    последней успешной проверки провайдера, который в этой проверке не
    ответил: показывается с датой, в итог не входит никогда. Прямая проверка
    Avrasya в last_known не используется: тоннель — раздел KGM."""
    last_known = last_known or {}

    gib = result.provider_result("gib")
    if gib is not None and gib.error_type == GIB_NOT_REQUESTED_ERROR_TYPE:
        gib = None
    if gib is not None:
        if gib.status == ProviderStatus.ERROR:
            fines = Category(CATEGORY_FINES, CategoryState.UNKNOWN)
            saved = last_known.get("gib")
            if saved is not None and saved[0].status != ProviderStatus.ERROR:
                fines = _with_last_known(fines, _fines_from(saved[0]), saved[1])
        else:
            fines = _fines_from(gib)
    elif gib_not_requested and saved_gib is not None and saved_gib.status != ProviderStatus.ERROR:
        fines = Category(
            CATEGORY_FINES, CategoryState.OK, _fines_from(saved_gib).amount, saved_gib.items, as_of=saved_gib_at,
        )
    elif gib_not_requested:
        fines = Category(CATEGORY_FINES, CategoryState.NO_DATA)
    else:
        fines = Category(CATEGORY_FINES, CategoryState.NOT_CHECKED)

    kgm = result.provider_result("kgm")
    tunnel, roads = split_kgm(kgm)
    if kgm is not None and kgm.status == ProviderStatus.ERROR and not unchecked_sections(kgm):
        saved = last_known.get("kgm")
        if saved is not None and saved[0].status != ProviderStatus.ERROR:
            saved_tunnel, saved_roads = split_kgm(saved[0])
            tunnel = _with_last_known(tunnel, saved_tunnel, saved[1])
            roads = _with_last_known(roads, saved_roads, saved[1])

    notes: list[str] = []
    direct_differs: Decimal | None = None
    direct = _direct_tunnel(result.provider_result("avrasya"))
    if direct is not None:
        if not tunnel.known:
            # KGM тоннель не проверил (или KGM не запрашивался): прямой ответ.
            tunnel = direct
        elif direct.amount != tunnel.amount:
            # Ответили оба, но по-разному: в итог — KGM (без задвоения, как в
            # сохранённом total_amount), расхождение — пояснением.
            notes.append("tunnel_sources_differ")
            direct_differs = direct.amount

    categories = (fines, tunnel, roads)
    requested = [c for c in categories if c.state != CategoryState.NOT_CHECKED]
    known = [c for c in requested if c.known]
    return ResultView(
        categories=categories,
        total=sum((c.amount for c in known), Decimal(0)),
        complete=bool(requested) and all(c.state == CategoryState.OK for c in requested),
        checked_at=result.finished_at,
        any_answer=any(c.as_of is None for c in known),
        notes=tuple(notes),
        direct_tunnel_amount=direct_differs,
    )


def _fines_from(result: ProviderCheckResult) -> Category:
    if result.status == ProviderStatus.HAS_DEBT:
        return Category(CATEGORY_FINES, CategoryState.OK, result.total_amount, result.items)
    return Category(CATEGORY_FINES, CategoryState.OK)

