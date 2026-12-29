"""Словарь направления: препараты/сущности, тематика, минус-слова, шаблоны
намерений, слоты новых терминов (config/threads/<direction>.yaml).

Сопоставление сущностей (ProductMatcher) — по токенам нормализованного
текста, в три шага:
1. точная форма (каноническое имя, сгенерированные падежи, варианты,
   транслитерация, опечатки из словаря);
2. основа: токен = основа + не более 3 символов окончания;
3. нечётко: ограниченное расстояние Дамерау–Левенштейна до основы/формы
   (≤1 для слов от 6 букв, ≤2 от 9 букв) — ловит незнакомые опечатки.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reader.threads_monitor.normalize import damerau_levenshtein, normalize_text


class LexiconError(Exception):
    """Ошибка загрузки словаря направления."""


DEMAND_CLASSES = (
    "PURCHASE_REQUEST", "AVAILABILITY_REQUEST", "DELIVERY_REQUEST", "PRICE_REQUEST",
)
ALL_CATEGORIES = (
    "PURCHASE_REQUEST", "AVAILABILITY_REQUEST", "DELIVERY_REQUEST", "PRICE_REQUEST",
    "SELLER_AD", "MEDICAL_DISCUSSION", "PERSONAL_EXPERIENCE", "NEWS", "IRRELEVANT",
    "UNCERTAIN",
)

_FEM_A_ENDINGS = ("а", "у", "ы", "е", "ой", "ою")
_MASC_ENDINGS = ("а", "у", "ом", "е", "ы", "ов", "ами", "ах")
_SOFT_AFTER = set("кгхжшчщ")
# Окончания, которые снимаются перед нечётким сравнением.
_STRIP_ENDINGS = tuple(sorted({
    "ами", "ями", "ого", "ему", "ой", "ою", "ом", "ем", "ам", "ах", "ов", "ев",
    "а", "у", "ы", "е", "и", "ю", "я",
    "ის", "ით", "ში", "ზე", "დან", "ად", "ს", "ი",
    "s",
}, key=len, reverse=True))


def generate_declensions(canonical: str, declension: str) -> list[str]:
    """Падежные формы канонического имени (нижний регистр).

    fem_a: тирзетта → тирзетту, тирзетты, тирзетте, тирзеттой, тирзеттою;
    masc_cons: оземпик → оземпика, оземпику, оземпиком, оземпике, оземпики,
    оземпиков...; indecl: без форм. Склонение задаётся в словаре вручную —
    код не угадывает род слова."""
    base = normalize_text(canonical)
    if declension == "fem_a" and base.endswith("а"):
        stem = base[:-1]
        forms = []
        for ending in _FEM_A_ENDINGS:
            if ending == "ы" and stem and stem[-1] in _SOFT_AFTER:
                ending = "и"
            forms.append(stem + ending)
        return forms
    if declension == "masc_cons":
        forms = []
        for ending in _MASC_ENDINGS:
            if ending == "ы" and base[-1] in _SOFT_AFTER:
                ending = "и"
            forms.append(base + ending)
        return forms
    return []


def strip_ending(token: str) -> str:
    for ending in _STRIP_ENDINGS:
        if token.endswith(ending) and len(token) - len(ending) >= 4:
            return token[: -len(ending)]
    return token


# Грузинские падежные окончания и послелоги в названии препарата
# (ოზემპიკისთვის, კეპრას, საქსენდით): снимаются перед поиском формы.
_KA_PRODUCT_SUFFIXES = (
    "ებისთვის", "ისთვის", "სთვის", "ებით", "ებში", "ების", "ებს", "ით", "ის", "ში", "ზე", "ად", "მა", "ს", "ო",
)
_KA_VOWELS = "აეიოუ"


def _is_georgian_word(token: str) -> bool:
    return bool(token) and all(0x10A0 <= ord(ch) <= 0x10FF for ch in token)


# Придыхательные и абруптивные пары (ქ/კ, ფ/პ, თ/ტ, ჩ/ჭ, ც/წ, ყ/კ) в
# написании иностранных названий путают («ქეპრა» вместо «კეპრა»). Для
# сопоставления с препаратами пары сводятся к одной букве.
_KA_FOLD = str.maketrans({"ქ": "კ", "ყ": "კ", "ფ": "პ", "თ": "ტ", "ჩ": "ჭ", "ც": "წ"})


def ka_fold(token: str) -> str:
    return token.translate(_KA_FOLD)


def ka_product_bases(token: str) -> list[str]:
    if not _is_georgian_word(token):
        return []
    return [
        token[: -len(sfx)] for sfx in _KA_PRODUCT_SUFFIXES
        if token.endswith(sfx) and len(token) - len(sfx) >= 3
    ]


# Ключ термина, общий для алфавитов и падежей: «Трулисити», «трулисити»,
# «Trulicity», «ტრულისითი» и «трулисити» в другом падеже дают один ключ,
# поэтому независимые упоминания нового названия складываются. Ключ —
# только для группировки кандидатов, не для сопоставления с препаратами.
_PHONETIC_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s",
    "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "iu", "я": "ia", "і": "i",
}
_PHONETIC_KA = {
    "ა": "a", "ბ": "b", "გ": "g", "დ": "d", "ე": "e", "ვ": "v", "ზ": "z", "თ": "t", "ი": "i",
    "კ": "k", "ლ": "l", "მ": "m", "ნ": "n", "ო": "o", "პ": "p", "ჟ": "zh", "რ": "r", "ს": "s",
    "ტ": "t", "უ": "u", "ფ": "p", "ქ": "k", "ღ": "gh", "ყ": "k", "შ": "sh", "ჩ": "ch", "ც": "ts",
    "ძ": "dz", "წ": "ts", "ჭ": "ch", "ხ": "kh", "ჯ": "j", "ჰ": "h",
}


_KEY_ENDINGS = ("ami", "akh", "om", "ov", "ei", "oi", "iu", "ia", "s", "a", "e", "i", "o", "u")


def term_key(token: str) -> str:
    """Фонетическая основа кандидата в новые названия (см. выше)."""
    value = token.casefold()
    for base in ka_product_bases(value)[:1]:
        value = base
    value = "".join(_PHONETIC_CYR.get(ch, _PHONETIC_KA.get(ch, ch)) for ch in value)
    value = re.sub(r"c(?=[eiy])", "s", value)
    for old, new in (("ph", "f"), ("ck", "k"), ("q", "k"), ("c", "k"), ("x", "ks"), ("w", "v"),
                     ("y", "i"), ("dzh", "j"), ("zh", "j"), ("ou", "u")):
        value = value.replace(old, new)
    value = re.sub(r"[^a-z]", "", value)
    value = re.sub(r"(.)\1+", r"\1", value)
    for ending in _KEY_ENDINGS:
        if value.endswith(ending) and len(value) - len(ending) >= 4:
            value = value[: -len(ending)]
            break
    while len(value) > 4 and value[-1] in "aeiou":
        value = value[:-1]
    return value


@dataclass(frozen=True)
class Product:
    canonical: str
    language: str
    substance: str | None
    substance_status: str
    trade_names: tuple[str, ...]
    declension: str
    forms: frozenset[str]           # все точные формы (нормализованные)
    stems: tuple[str, ...]
    declensions: tuple[str, ...]    # только сгенерированные падежи (для отчёта)
    slug: str | None = None         # латинский идентификатор для выгрузок и проверок


@dataclass(frozen=True)
class IntentPattern:
    category: str
    weight: int
    regex: re.Pattern
    not_question: bool = False
    only_question: bool = False


@dataclass(frozen=True)
class ExclusionPattern:
    """Признак того, что публикация с намерением спроса всё же не спрос:
    resolved — запрос закрыт («уже купила», «found it, no longer looking»);
    wrong_object — нужен не препарат, а аксессуар к нему («термочехол для
    Оземпика»); с product_slot — только если сразу после шаблона (или в
    группе obj) стоит препарат из словаря."""
    reason: str
    regex: re.Pattern
    not_question: bool = True
    product_slot: bool = False


@dataclass(frozen=True)
class PossessionPattern:
    """«Мунджаро у меня есть», «already have my Ozempic pens», «ოზემპიკი
    მაქვს»: препарат в группе obj у автора уже есть."""
    regex: re.Pattern


@dataclass
class Lexicon:
    direction: str
    products: list[Product]
    topic_stems: tuple[str, ...]
    negative_keywords: tuple[str, ...]
    intents: list[IntentPattern]
    demand_categories: dict[str, str]
    other_categories: tuple[str, ...]
    question_markers: list[re.Pattern]
    unknown_min_occurrences: int = 2
    unknown_min_length: int = 4
    slot_words: frozenset[str] = frozenset()
    stopwords: frozenset[str] = frozenset()
    exclusions: list[ExclusionPattern] = field(default_factory=list)
    topic_locative: list[re.Pattern] = field(default_factory=list)
    # Аксессуары и расходники (чехол, кейс, ჩანთა, sharps container): если
    # просят их, а препарат только упомянут, — это не спрос на препарат.
    accessories: list[re.Pattern] = field(default_factory=list)
    possession: list[PossessionPattern] = field(default_factory=list)
    _form_index: dict[str, str] = field(default_factory=dict, repr=False)
    _fold_index: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        for product in self.products:
            for form in product.forms:
                self._form_index.setdefault(form, product.canonical)
                if _is_georgian_word(form):
                    self._fold_index.setdefault(ka_fold(form), product.canonical)

    # ---- сущности ----

    def match_token(self, token: str) -> str | None:
        """Каноническое имя препарата для токена или None."""
        if len(token) < 4:
            return None
        hit = self._form_index.get(token)
        if hit:
            return hit
        for product in self.products:
            for stem in product.stems:
                if token.startswith(stem) and len(token) - len(stem) <= 3:
                    return product.canonical
        for base in ka_product_bases(token):
            hit = self._form_index.get(base)
            if hit:
                return hit
            # Основа на гласную теряет её перед окончанием: კეპრა → კეპრით.
            for vowel in _KA_VOWELS:
                hit = self._form_index.get(base + vowel)
                if hit:
                    return hit
            for product in self.products:
                if any(base == stem or (base.startswith(stem) and len(base) - len(stem) <= 1) for stem in product.stems):
                    return product.canonical
        if _is_georgian_word(token) and self._fold_index:
            folded = ka_fold(token)
            for probe in [folded] + ka_product_bases(folded):
                for cand in (probe,) + tuple(probe + v for v in _KA_VOWELS):
                    hit = self._fold_index.get(cand)
                    if hit:
                        return hit
        if len(token) < 6 or token in self.stopwords:
            return None
        base = strip_ending(token)
        best: tuple[int, str] | None = None
        for product in self.products:
            candidates = set(product.stems) | {f for f in product.forms if len(f) >= 6}
            for cand in candidates:
                if len(cand) < 6:
                    continue
                limit = 2 if min(len(cand), len(base)) >= 9 else 1
                for probe in {token, base}:
                    if abs(len(probe) - len(cand)) > limit + 3:
                        continue
                    # сравниваем с основой той же длины, что и токен (окончание)
                    dist = damerau_levenshtein(probe, cand, limit)
                    if dist <= limit and (best is None or dist < best[0]):
                        best = (dist, product.canonical)
        return best[1] if best else None

    def known_forms(self) -> set[str]:
        return set(self._form_index)

    def is_topic_token(self, token: str) -> bool:
        return any(token.startswith(stem) for stem in self.topic_stems)

    def product(self, canonical: str) -> Product | None:
        for product in self.products:
            if product.canonical == canonical:
                return product
        return None

    def slug(self, canonical: str) -> str:
        product = self.product(canonical)
        return (product.slug if product and product.slug else canonical)


def _norm_list(values) -> list[str]:
    return [normalize_text(str(v)) for v in (values or []) if str(v).strip()]


def _build_product(entry: dict) -> Product:
    canonical = str(entry.get("canonical") or "").strip()
    if not canonical:
        raise LexiconError(f"Препарат без canonical: {entry}")
    declension = str(entry.get("declension") or "indecl")
    if declension not in ("fem_a", "masc_cons", "indecl"):
        raise LexiconError(f"{canonical}: неизвестное склонение {declension!r}")
    substance = entry.get("substance")
    status = str(entry.get("substance_status") or ("confirmed" if substance else "unconfirmed"))
    if status != "confirmed" and substance:
        raise LexiconError(
            f"{canonical}: substance задан, но substance_status={status!r} — "
            "указывайте вещество только при подтверждённом соответствии"
        )
    declensions = generate_declensions(canonical, declension)
    forms = {normalize_text(canonical), *declensions}
    forms.update(_norm_list(entry.get("trade_names")))
    forms.update(_norm_list(entry.get("variants")))
    forms.update(_norm_list(entry.get("typos")))
    stems = tuple(s for s in _norm_list(entry.get("stems")) if len(s) >= 5)
    slug = str(entry.get("slug") or "").strip() or None
    if slug is not None and not re.fullmatch(r"[a-z0-9_]{2,40}", slug):
        raise LexiconError(f"{canonical}: slug {slug!r} — только a-z, 0-9, _")
    return Product(
        canonical=canonical,
        language=str(entry.get("language") or "ru"),
        substance=str(substance) if substance else None,
        substance_status=status,
        trade_names=tuple(str(t) for t in entry.get("trade_names") or ()),
        declension=declension,
        forms=frozenset(f for f in forms if f),
        stems=stems,
        declensions=tuple(declensions),
        slug=slug,
    )


def _compile(path: Path, where: str, pattern: object) -> re.Pattern:
    try:
        return re.compile(str(pattern))
    except re.error as exc:
        raise LexiconError(f"{path}: плохой шаблон в {where}: {pattern!r} ({exc})") from exc


# no_request — автор прямо говорит, что не спрашивает («просто делюсь»,
# «just noting it for reference», «not looking to buy»).
EXCLUSION_REASONS = ("resolved", "wrong_object", "no_request")


def _load_exclusions(path: Path, raw: dict) -> list[ExclusionPattern]:
    out: list[ExclusionPattern] = []
    for reason, items in (raw or {}).items():
        if reason not in EXCLUSION_REASONS:
            raise LexiconError(f"{path}: неизвестная причина исключения {reason!r}")
        for item in items or []:
            if not isinstance(item, dict) or "p" not in item:
                raise LexiconError(f"{path}: исключение {reason} без шаблона p: {item!r}")
            out.append(ExclusionPattern(
                reason=reason,
                regex=_compile(path, f"exclusions.{reason}", item["p"]),
                not_question=bool(item.get("not_question", True)),
                product_slot=bool(item.get("product_slot", False)),
            ))
    return out


def load_lexicon(path: Path | str) -> Lexicon:
    path = Path(path)
    if not path.exists():
        raise LexiconError(f"Словарь не найден: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    products = [_build_product(e) for e in raw.get("products") or []]
    names = [p.canonical for p in products]
    if len(names) != len(set(names)):
        raise LexiconError(f"{path}: повторяющиеся canonical")
    slugs = [p.slug for p in products if p.slug]
    if len(slugs) != len(set(slugs)):
        raise LexiconError(f"{path}: повторяющиеся slug")

    intents: list[IntentPattern] = []
    for category, patterns in (raw.get("intents") or {}).items():
        if category not in ALL_CATEGORIES:
            raise LexiconError(f"{path}: неизвестная категория {category!r}")
        for item in patterns or []:
            try:
                regex = re.compile(str(item["p"]))
            except (KeyError, re.error) as exc:
                raise LexiconError(f"{path}: плохой шаблон в {category}: {item!r} ({exc})") from exc
            intents.append(IntentPattern(
                category=category, weight=int(item.get("w", 1)), regex=regex,
                not_question=bool(item.get("not_question", False)),
                only_question=bool(item.get("only_question", False)),
            ))

    demand = {str(k): str(v) for k, v in (raw.get("demand_categories") or {}).items()}
    for category in demand:
        if category not in DEMAND_CLASSES:
            raise LexiconError(f"{path}: {category} не может быть классом спроса")
    if not demand:
        demand = {c: c.split("_")[0].lower() for c in DEMAND_CLASSES}
    other = tuple(raw.get("other_categories") or ("SELLER_AD", "NEWS", "PERSONAL_EXPERIENCE", "MEDICAL_DISCUSSION"))

    unknown = raw.get("unknown_terms") or {}
    return Lexicon(
        direction=str(raw.get("direction") or path.stem),
        products=products,
        topic_stems=tuple(_norm_list(raw.get("topic_stems"))),
        negative_keywords=tuple(_norm_list(raw.get("negative_keywords"))),
        intents=intents,
        demand_categories=demand,
        other_categories=other,
        question_markers=[re.compile(str(p)) for p in raw.get("question_markers") or []],
        unknown_min_occurrences=int(unknown.get("min_occurrences", 2)),
        unknown_min_length=int(unknown.get("min_length", 4)),
        slot_words=frozenset(_norm_list(unknown.get("slot_words"))),
        stopwords=frozenset(_norm_list(unknown.get("stopwords"))),
        exclusions=_load_exclusions(path, raw.get("exclusions") or {}),
        topic_locative=[_compile(path, "topic_locative", p) for p in raw.get("topic_locative") or []],
        accessories=[_compile(path, "accessories", p) for p in raw.get("accessories") or []],
        possession=[PossessionPattern(_compile(path, "possession", p)) for p in raw.get("possession") or []],
    )
