"""География публикации — ТОЛЬКО по тексту (никогда по данным автора).

Классы:
- TBILISI_CONFIRMED — Тбилиси (любая форма/район) упомянут как место
  потребности; «из Москвы в Тбилиси» — тоже подтверждение;
- TBILISI_POSSIBLE — упомянута только Грузия или слабое сокращение («тб»);
  Грузия НЕ считается подтверждением Тбилиси;
- OTHER_CITY — место потребности — другой город («в Батуми», «в Москве»);
- UNKNOWN — географии нет.

Названия классов универсальные для направлений с городом-целью: для
другого города (target_place) классы те же, смысл «целевой город».
"""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from reader.threads_monitor.normalize import normalize_text, word_spans

GEO_CONFIRMED = "TBILISI_CONFIRMED"
GEO_POSSIBLE = "TBILISI_POSSIBLE"
GEO_OTHER = "OTHER_CITY"
GEO_UNKNOWN = "UNKNOWN"
GEO_CLASSES = (GEO_CONFIRMED, GEO_POSSIBLE, GEO_OTHER, GEO_UNKNOWN)


class GeoConfigError(Exception):
    pass


# Грузинские падежные окончания и послелоги (თბილისში, ვაკეზე, ვაკის,
# ბათუმიდან): снимаются перед сравнением с названием без конечной гласной.
_KA_SUFFIXES = ("ისთვის", "იდან", "ამდე", "ებში", "ში", "ზე", "ის", "ით", "დან", "თან", "ს", "ი")
_KA_VOWELS = "აეიოუ"
_ROUTE_RE = re.compile(r"^\s*(?:->|→|—|–|-|/|to)\s*([^\W\d_][\w-]*)")


def _is_georgian(token: str) -> bool:
    return bool(token) and all(0x10A0 <= ord(ch) <= 0x10FF for ch in token)


def _ka_bases(token: str) -> set[str]:
    bases = {token}
    for suffix in _KA_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            bases.add(token[: -len(suffix)])
    return bases


def _ka_name_bases(name: str) -> set[str]:
    out = {name}
    if len(name) >= 4 and name[-1] in _KA_VOWELS:
        out.add(name[:-1])
    return out


@dataclass(frozen=True)
class PlaceSpec:
    key: str
    kind: str
    country: str | None
    names: frozenset[str]
    stems: tuple[str, ...]
    weak: frozenset[str]
    districts: frozenset[str]
    phrases: tuple[str, ...]
    ka_bases: frozenset[str] = frozenset()


@dataclass(frozen=True)
class GeoResult:
    geo: str
    city: str | None
    confidence: int
    other_city: str | None = None


@dataclass(frozen=True)
class _Mention:
    place: str
    strength: str      # strong | weak | country
    origin: bool
    negated: bool


def _norm_set(values) -> frozenset[str]:
    return frozenset(normalize_text(str(v)) for v in values or [] if str(v).strip())


def _place(key: str, raw: dict, kind_default: str) -> PlaceSpec:
    return PlaceSpec(
        key=key,
        kind=str(raw.get("kind") or kind_default),
        country=raw.get("country"),
        names=_norm_set(raw.get("names")),
        stems=tuple(sorted(_norm_set(raw.get("stems")), key=len, reverse=True)),
        weak=_norm_set(raw.get("weak")),
        districts=_norm_set(raw.get("districts")),
        phrases=tuple(_norm_set(raw.get("phrases"))),
        ka_bases=frozenset(
            base
            for name in _norm_set(raw.get("names")) | _norm_set(raw.get("districts"))
            if _is_georgian(name)
            for base in _ka_name_bases(name)
        ),
    )


class GeoClassifier:
    def __init__(self, raw: dict, *, target_place: str | None, target_country: str | None):
        places = raw.get("places") or {}
        others = raw.get("other_places") or {}
        self._max_suffix = int(raw.get("max_suffix", 4))
        self._origin_prefixes = tuple(sorted(_norm_set(raw.get("origin_prefixes")), key=len, reverse=True))
        self._origin_suffixes = tuple(_norm_set(raw.get("origin_suffixes")))
        self._negation_prefixes = tuple(_norm_set(raw.get("negation_prefixes")))
        self._places: dict[str, PlaceSpec] = {k: _place(k, v, "city") for k, v in places.items()}
        self._others: dict[str, PlaceSpec] = {k: _place(k, v, "city") for k, v in others.items()}
        if target_place and target_place not in self._places:
            raise GeoConfigError(f"Нет места {target_place!r} в places")
        if target_country and target_country not in self._places:
            # Страна-цель может отсутствовать в справочнике (направление-заготовка).
            target_country = None
        self.target_place = target_place
        self.target_country = target_country
        if target_place:
            # Другие города той же страны и чужие — всё конкуренты цели.
            for key, spec in self._places.items():
                if key not in (target_place, target_country) and spec.kind == "city":
                    self._others.setdefault(key, spec)

    @classmethod
    def from_file(cls, path: Path | str, *, target_place: str | None, target_country: str | None) -> "GeoClassifier":
        path = Path(path)
        if not path.exists():
            raise GeoConfigError(f"Файл географии не найден: {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(raw, target_place=target_place, target_country=target_country)

    # ---- поиск упоминаний ----

    def _token_is(self, token: str, spec: PlaceSpec) -> str | None:
        if token in spec.names or token in spec.districts:
            return "strong"
        for stem in spec.stems:
            if token.startswith(stem) and len(token) - len(stem) <= self._max_suffix:
                return "strong"
        if spec.ka_bases and _is_georgian(token) and _ka_bases(token) & spec.ka_bases:
            return "strong"
        if token in spec.weak:
            return "weak"
        return None

    def _is_place_word(self, token: str) -> bool:
        return any(
            self._token_is(token, spec) == "strong"
            for spec in list(self._places.values()) + list(self._others.values())
        )

    def _is_route_origin(self, text: str, end: int) -> bool:
        """«Tbilisi to London», «Москва — Тбилиси», «MOW-TBS»: первое место
        маршрута — откуда."""
        m = _ROUTE_RE.match(text[end:end + 40])
        return bool(m and self._is_place_word(m.group(1)))

    def place_tokens(self, tokens: list[str]) -> set[str]:
        """Токены, распознанные как география (для исключения из новых терминов)."""
        out = set()
        for token in tokens:
            for spec in list(self._places.values()) + list(self._others.values()):
                if self._token_is(token, spec):
                    out.add(token)
                    break
        return out

    def _is_origin(self, text: str, start: int, token: str) -> bool:
        if any(token.endswith(sfx) for sfx in self._origin_suffixes):
            return True
        before = text[max(0, start - 12):start].rstrip()
        for prefix in self._origin_prefixes:
            if re.search(r"(?:^|\W)" + re.escape(prefix) + r"$", before):
                return True
        return False

    def _is_negated(self, text: str, start: int) -> bool:
        before = text[max(0, start - 10):start].rstrip()
        return any(re.search(r"(?:^|\W)" + re.escape(p) + r"$", before) for p in self._negation_prefixes)

    def _mentions(self, text: str) -> list[_Mention]:
        mentions: list[_Mention] = []
        spans = word_spans(text)
        # Многословные формы (например «по грузии», «st petersburg»).
        for key, spec in list(self._places.items()) + list(self._others.items()):
            for phrase in spec.phrases + tuple(n for n in spec.names if " " in n or "-" in n):
                for m in re.finditer(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text):
                    strength = "country" if spec.kind == "country" else "strong"
                    mentions.append(_Mention(key, strength, self._is_origin(text, m.start(), phrase), self._is_negated(text, m.start())))
        for token, start, end in spans:
            origin = None
            for key, spec in self._places.items():
                strength = self._token_is(token, spec)
                if strength:
                    if spec.kind == "country":
                        strength = "country"
                    if origin is None:
                        origin = self._is_origin(text, start, token) or self._is_route_origin(text, end)
                    mentions.append(_Mention(key, strength, origin, self._is_negated(text, start)))
            for key, spec in self._others.items():
                if key in self._places:
                    continue
                if self._token_is(token, spec) == "strong":
                    if origin is None:
                        origin = self._is_origin(text, start, token) or self._is_route_origin(text, end)
                    mentions.append(_Mention(key, "strong", origin, self._is_negated(text, start)))
        return mentions

    # ---- решение ----

    def classify(self, text: str, *, normalized: bool = False) -> GeoResult:
        norm = text if normalized else normalize_text(text)
        mentions = self._mentions(norm)
        target = self.target_place
        target_city = target.capitalize() if target else None

        target_strong = [m for m in mentions if m.place == target and m.strength == "strong"]
        target_weak = [m for m in mentions if m.place == target and m.strength == "weak"]
        country = [m for m in mentions if self.target_country and m.place == self.target_country and not m.origin]
        others = [m for m in mentions if m.place not in (target, self.target_country) and m.strength == "strong"]
        others_dest = [m for m in others if not m.origin and not m.negated]

        affirmed_target = [m for m in target_strong if not m.negated]
        target_as_destination = [m for m in affirmed_target if not m.origin]

        if target_as_destination:
            confidence = 100 if not others_dest else 80
            return GeoResult(GEO_CONFIRMED, target_city, confidence)
        if affirmed_target and not others_dest:
            # Тбилиси только как «откуда» и нет другого места назначения —
            # потребность всё равно связана с Тбилиси (низкая уверенность).
            return GeoResult(GEO_CONFIRMED, target_city, 60)
        if others_dest:
            return GeoResult(GEO_OTHER, "other", 90, other_city=others_dest[0].place)
        if target_weak:
            return GeoResult(GEO_POSSIBLE, None, 50)
        if country:
            return GeoResult(GEO_POSSIBLE, None, 40)
        return GeoResult(GEO_UNKNOWN, None, 0)
