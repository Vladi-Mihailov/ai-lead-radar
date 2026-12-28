"""Двухэтапная классификация публикации направления.

Этап 1 (бесплатно, локально): нормализация, препараты/тематика, минус-слова,
шаблоны намерений, география → категория + уверенность.
Этап 2 (опционально, AI): только для неоднозначных случаев (уверенность
ниже ai.confidence_cutoff), только обезличенный фрагмент
(anonymize.scrub_for_ai). География всегда из этапа 1.

Результат — ClassificationResult; to_dict() даёт структуру из ТЗ:
{"category", "relevance_score", "city", "geo_confidence", "products",
 "language", "demand_type"} + служебные поля (geo, stage, counted...).

Текст публикации живёт только в памяти этого вызова — в результат он не
попадает.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace

from reader.threads_monitor.anonymize import scrub_for_ai, sensitive_words
from reader.threads_monitor.geo import GEO_OTHER, GeoClassifier, GeoResult
from reader.threads_monitor.lexicon import Lexicon
from reader.threads_monitor.normalize import (
    detect_language,
    is_question,
    normalize_text,
    sentence_is_question,
    sentence_spans,
    strip_quotes,
    tokenize,
    word_spans,
)

logger = logging.getLogger(__name__)

IRRELEVANT = "IRRELEVANT"
UNCERTAIN = "UNCERTAIN"
SELLER_AD = "SELLER_AD"

_CAPITALIZED_RE = re.compile(r"\b([A-ZА-ЯЁ][\w-]{3,})")
_SENTENCE_START_RE = re.compile(r"(?:^|[.!?\n]|[\u2600-\u27bf\U0001F300-\U0001FAFF])\s*[\"«(]*$")


def _mid_sentence_capitalized(text: str) -> set[str]:
    """Кириллические слова с заглавной не в начале предложения
    («где купить Трулисити»): первое слово предложения заглавное всегда."""
    out = set()
    for m in _CAPITALIZED_RE.finditer(text):
        word = m.group(1)
        if not re.match(r"[А-ЯЁ]", word):
            continue
        if _SENTENCE_START_RE.search(text[: m.start()]):
            continue
        out.add(normalize_text(word))
    return out
_LATIN_WORD_RE = re.compile(r"^[a-z][a-z-]{3,}$")
_STRONG_SLOTS = frozenset({
    "купить", "найти", "достать", "заказать", "привезти", "передать", "продается",
    "продаются", "продают", "продает", "buy", "find", "order", "препарат", "лекарство",
    "лекарства", "таблетки", "капли", "уколы", "ампулы", "мазь", "сироп", "medicine",
    "medication", "drug", "pills", "წამალი", "პრეპარატი",
})


@dataclass(frozen=True)
class ClassificationResult:
    category: str
    relevance_score: int
    city: str | None
    geo_confidence: int
    products: tuple[str, ...]
    language: str
    demand_type: str | None
    geo: str
    stage: str = "rules"              # rules | ai
    confidence: int = 0               # уверенность этапа 1 (0–100)
    counted: bool = False             # входит в основную статистику спроса
    unknown_terms: tuple[str, ...] = ()
    ai_cost_usd: float = 0.0
    # Почему публикация с признаками спроса исключена правилами:
    # resolved | wrong_object | negative_keyword (код, без текста).
    reason: str | None = None
    scores: dict = field(default_factory=dict, compare=False)

    @property
    def is_demand(self) -> bool:
        return self.demand_type is not None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["products"] = list(self.products)
        data["unknown_terms"] = list(self.unknown_terms)
        data.pop("scores", None)
        return data


@dataclass(frozen=True)
class AiVerdict:
    category: str
    relevance_score: int
    products: tuple[str, ...]
    cost_usd: float = 0.0


_CONJUNCTIONS = frozenset({"и", "или", "а", "плюс", "and", "or", "plus", "also", "და", "ან"})
# Между аксессуаром и препаратом: «для», «for», «под», «to fit» и до 3 слов.
_FOR_GAP_RE = re.compile(r"^\s+(?:[\w-]+\s+){0,4}?(?:для|под|к|for|to\s+fit)\s+(?:[\w-]+\s+){0,2}?$")


AiClassifyFn = Callable[[str, dict], Awaitable[AiVerdict | None]]


class DemandClassifier:
    def __init__(
        self,
        lexicon: Lexicon,
        geo: GeoClassifier,
        *,
        relevance_threshold: int = 60,
        count_geo: tuple[str, ...] = ("TBILISI_CONFIRMED",),
        ai_classify: AiClassifyFn | None = None,
        ai_confidence_cutoff: int = 70,
        ai_max_chars: int = 400,
    ):
        self._lex = lexicon
        self._geo = geo
        self._threshold = relevance_threshold
        self._count_geo = tuple(count_geo)
        self._ai = ai_classify
        self._ai_cutoff = ai_confidence_cutoff
        self._ai_max_chars = ai_max_chars
        self._negative = [
            re.compile(r"(?<!\w)" + re.escape(kw)) for kw in lexicon.negative_keywords
        ]

    # ---------------- этап 1 ----------------

    def _intent_scores(self, norm: str, spans: list[tuple[int, int, bool]]) -> dict[str, int]:
        """Баллы намерений. not_question/only_question проверяются по
        предложению, в котором найден шаблон, а не по всей публикации."""
        scores: dict[str, int] = {}
        for pattern in self._lex.intents:
            for match in pattern.regex.finditer(norm):
                if pattern.not_question or pattern.only_question:
                    in_question = sentence_is_question(spans, match.start())
                    if pattern.not_question and in_question:
                        continue
                    if pattern.only_question and not in_question:
                        continue
                scores[pattern.category] = scores.get(pattern.category, 0) + pattern.weight
                break
        return scores

    def _demand_focus(self, norm: str, spans: list[tuple[int, int, bool]]) -> list[tuple[int, int]]:
        """Предложения, в которых стоит сам запрос (шаблон категории спроса).
        По ним решается спор «Тбилиси или другой город»."""
        demand = set(self._lex.demand_categories)
        out: list[tuple[int, int]] = []
        for pattern in self._lex.intents:
            if pattern.category not in demand:
                continue
            for match in pattern.regex.finditer(norm):
                in_question = sentence_is_question(spans, match.start())
                if (pattern.not_question and in_question) or (pattern.only_question and not in_question):
                    continue
                for start, end, _q in spans:
                    if start <= match.start() < end and (start, end) not in out:
                        out.append((start, end))
        return out

    def _exclusion(self, norm: str, spans: list[tuple[int, int, bool]]) -> str | None:
        for ex in self._lex.exclusions:
            for match in ex.regex.finditer(norm):
                if ex.not_question and sentence_is_question(spans, match.start()):
                    continue
                if ex.product_slot and not self._slot_has_product(norm, match):
                    continue
                return ex.reason
        return None

    def _accessory_object(self, norm: str, focus: list[tuple[int, int]]) -> bool:
        """Просят аксессуар, а не препарат: в предложении с запросом есть
        аксессуар (чехол, кейс, ჩანთა, sharps container), а препарат там
        либо не стоит вовсе («Оземпик у меня есть. Ищу термочехол»), либо
        только определяет аксессуар («covers for a Mounjaro pen»,
        «მუნჯაროს კალმის ქეისი»). «Нужен Оземпик и иглы» — спрос на препарат."""
        if not self._lex.accessories or not focus:
            return False

        def in_focus(pos: int) -> bool:
            return any(s <= pos < e for s, e in focus)

        acc = [m for p in self._lex.accessories for m in p.finditer(norm) if in_focus(m.start())]
        if not acc:
            return False
        spans = word_spans(norm)
        # «Мунджаро есть, а вот где купить контейнер?» — препарат у автора
        # уже есть; такое упоминание не считается запросом препарата.
        possessed: set[int] = set()
        for pattern in self._lex.possession:
            for m in pattern.regex.finditer(norm):
                obj = m.groupdict().get("obj")
                if obj and self._lex.match_token(obj):
                    possessed.add(m.start("obj"))
        prods = [
            (i, s, e) for i, (t, s, e) in enumerate(spans)
            if in_focus(s) and s not in possessed and self._lex.match_token(t)
        ]
        if not prods:
            return True
        acc_starts = [m.start() for m in acc]
        for i, start, end in prods:
            modifier = False
            # препарат, затем до одного слова и аксессуар: «Mounjaro pen case»
            for j in range(i + 1, min(i + 3, len(spans))):
                gap = norm[end:spans[j][1]]
                if "," in gap or spans[j][0] in _CONJUNCTIONS:
                    break
                if any(spans[j][1] <= a < spans[j][2] for a in acc_starts):
                    modifier = True
                    break
            # аксессуар … для/for … препарат: «чехол для ручки Оземпика»
            if not modifier:
                for m in acc:
                    if m.end() <= start and _FOR_GAP_RE.match(norm[m.end():start]):
                        modifier = True
                        break
            # «მუნჯაროსთვის ჩანთა» / «ჩანთა მუნჯაროსთვის»
            if not modifier and spans[i][0].endswith("სთვის"):
                modifier = any(abs(a - start) <= 40 for a in acc_starts)
            if not modifier:
                return False
        return True

    def _slot_has_product(self, norm: str, match: re.Match) -> bool:
        obj = match.groupdict().get("obj")
        candidates = [obj] if obj else tokenize(norm[match.end():])[:2]
        return any(c and self._lex.match_token(c) for c in candidates)

    def _products(self, tokens: list[str]) -> list[str]:
        found: list[str] = []
        for token in tokens:
            canonical = self._lex.match_token(token)
            if canonical and canonical not in found:
                found.append(canonical)
        return found

    def _candidate_ok(self, candidate: str, geo_skip: set[str]) -> bool:
        return (
            candidate not in self._lex.stopwords
            and candidate not in geo_skip
            and candidate not in self._lex.slot_words
            and len(candidate) >= self._lex.unknown_min_length
            and candidate.isalpha()
            and not self._lex.is_topic_token(candidate)
            and self._lex.match_token(candidate) is None
        )

    def _unknown_terms(
        self, text: str, norm_tokens: list[str], geo_skip: set[str], *, has_known: bool = False,
    ) -> list[str]:
        """Кандидаты в новые препараты — см. config unknown_terms.

        1) слово сразу после «слота» (купить X, препарат X, ищу X);
        2) если известных препаратов в публикации нет — ещё и слово с
           заглавной буквы не в начале предложения или латинское слово в
           кириллическом тексте («Саксенда есть у кого?» — заглавная в
           начале тоже, если это не служебное слово из стоп-списка).
        В статистику термин попадает только после min_occurrences
        независимых публикаций и проверки администратором. Состояния
        здоровья и имя после «меня зовут…» кандидатами не бывают."""
        geo_skip = set(geo_skip) | sensitive_words(text)
        capitalized = _mid_sentence_capitalized(text)
        # Латинское слово в кириллическом или грузинском тексте — признак
        # торгового названия («რომელ აფთიაქშია Saxenda?»).
        script_cyr = sum(1 for t in norm_tokens if re.search(r"[а-я\u10a0-\u10ff]", t))
        out: list[str] = []
        if not has_known:
            for token in norm_tokens:
                latin_in_cyr = bool(_LATIN_WORD_RE.match(token)) and script_cyr >= 2
                if (token in capitalized or latin_in_cyr) and self._candidate_ok(token, geo_skip):
                    if token not in out:
                        out.append(token)
        for i, token in enumerate(norm_tokens[:-1]):
            if token not in self._lex.slot_words:
                continue
            strong = token in _STRONG_SLOTS
            for candidate in norm_tokens[i + 1:i + 3]:
                if candidate in self._lex.stopwords or candidate in geo_skip:
                    continue
                if candidate in self._lex.slot_words or len(candidate) < self._lex.unknown_min_length:
                    continue
                if not candidate.isalpha() or self._lex.is_topic_token(candidate):
                    continue
                if self._lex.match_token(candidate):
                    break
                latin_in_cyr = bool(_LATIN_WORD_RE.match(candidate)) and script_cyr >= 2
                if strong or candidate in capitalized or latin_in_cyr:
                    if candidate not in out:
                        out.append(candidate)
                break
        return out[:3]

    def _topic(self, norm: str) -> bool:
        """Тематика без «аптеки как ориентира» («квартира рядом с аптекой»,
        «cafe near the pharmacy», «აფთიაქთან»)."""
        for pattern in self._lex.topic_locative:
            norm = pattern.sub(" ", norm)
        return any(self._lex.is_topic_token(t) for t in tokenize(norm))

    def classify_rules(self, text: str) -> ClassificationResult:
        norm = normalize_text(text)
        tokens = tokenize(norm)
        language = detect_language(text)
        question = is_question(norm, self._lex.question_markers)
        products = self._products(tokens)
        # Намерения — по тексту без цитат и по предложениям.
        norm_i = strip_quotes(norm)
        spans = sentence_spans(norm_i, self._lex.question_markers)
        topic = self._topic(norm_i)
        scores = self._intent_scores(norm_i, spans)
        # strip_quotes сохраняет длину, позиции norm_i и norm совпадают.
        focus = self._demand_focus(norm_i, spans)
        geo: GeoResult = self._geo.classify(norm, normalized=True, focus=focus)

        def result(category: str, relevance: int, confidence: int, *, demand_type=None, unknown=(), reason=None) -> ClassificationResult:
            counted = bool(
                demand_type is not None and geo.geo in self._count_geo and relevance >= self._threshold
            )
            return ClassificationResult(
                category=category, relevance_score=max(0, min(100, relevance)),
                city=geo.city, geo_confidence=geo.confidence, products=tuple(products),
                language=language, demand_type=demand_type, geo=geo.geo, stage="rules",
                confidence=max(0, min(100, confidence)), counted=counted,
                unknown_terms=tuple(unknown), reason=reason, scores=dict(scores),
            )

        if any(p.search(norm) for p in self._negative):
            return result(IRRELEVANT, 0, 90, reason="negative_keyword")

        demand_order = list(self._lex.demand_categories)
        demand_any = max((scores.get(c, 0) for c in demand_order), default=0)
        geo_tokens = self._geo.place_tokens(tokens)
        if not products and not topic:
            # Без препарата и тематики: медицинское обсуждение по явным
            # маркерам (дозировка, эндокринолог) или неизвестное название в
            # явном запросе (UNCERTAIN → этап 2); иначе — нерелевантно.
            if scores.get("MEDICAL_DISCUSSION", 0) >= 3:
                return result("MEDICAL_DISCUSSION", 15, 60)
            if scores.get("NEWS", 0) >= 3 and scores.get("MEDICAL_DISCUSSION", 0):
                return result("NEWS", 10, 55)
            if demand_any >= 3:
                unknown = self._unknown_terms(text, tokens, geo_tokens)
                if unknown:
                    return result(UNCERTAIN, 25, 30, unknown=unknown)
            return result(IRRELEVANT, 0, 85 if not scores else 70)
        if not products and not any(scores.values()):
            # Одно тематическое слово («аптека на углу закрыта») — не спрос.
            return result(IRRELEVANT, 5, 70)

        demand_best, demand_score = None, 0
        for category in demand_order:
            value = scores.get(category, 0)
            if value > demand_score:
                demand_best, demand_score = category, value
        # Явная просьба доставить сильнее общих «нужна / есть у кого»:
        # в «Нужна доставка X в Тбилиси. Есть у кого такая услуга?» спрашивают
        # про доставку, а не про наличие в аптеках.
        if demand_best == "AVAILABILITY_REQUEST" and scores.get("DELIVERY_REQUEST", 0) >= 3:
            demand_best = "DELIVERY_REQUEST"
        # Явное намерение купить («хочу купить X, где взять?», «სად ვიყიდო»)
        # — покупка, даже если вопрос «где» дал наличию больше баллов.
        elif demand_best == "AVAILABILITY_REQUEST" and scores.get("PURCHASE_REQUEST", 0) >= 3:
            demand_best = "PURCHASE_REQUEST"
        seller = scores.get(SELLER_AD, 0)
        other_best, other_score = None, 0
        for category in self._lex.other_categories:
            if category == SELLER_AD:
                continue
            value = scores.get(category, 0)
            if value > other_score:
                other_best, other_score = category, value

        # Реклама: сильные признаки продавца и они не слабее признаков запроса.
        if seller >= 3 and seller >= demand_score:
            return result(SELLER_AD, 15, 85 if seller >= 5 or not demand_score else 60)
        if seller >= 2 and demand_score == 0 and not question and seller > other_score:
            return result(SELLER_AD, 10, 60)

        # Без препарата одного слабого признака («ищу…» + слово «аптека»)
        # мало: «Ищу соседку, работаю в аптеке» — не запрос лекарства.
        is_demand = demand_score >= 3 or (
            bool(products) and demand_score >= 2 and demand_score > other_score and other_score < 3
        )
        if is_demand and demand_best is not None:
            reason = self._exclusion(norm_i, spans)
            if reason is None and self._accessory_object(norm_i, focus):
                reason = "wrong_object"
            if reason in ("resolved", "no_request"):
                # Запрос был, но уже закрыт («уже купила, вопрос закрыт»),
                # или автор прямо пишет, что не спрашивает («просто делюсь»).
                return result("PERSONAL_EXPERIENCE", 10, 75, reason=reason)
            if reason == "wrong_object":
                # Нужен аксессуар, а не препарат («термочехол для Оземпика»).
                return result(IRRELEVANT, 5, 75, reason=reason)
            relevance = 55 + min(demand_score, 6) * 5
            relevance += 15 if products else 8
            relevance += 5 if question else 0
            relevance -= 10 if seller else 0
            relevance -= 10 if other_score >= 3 else 0
            confidence = 90 if demand_score >= 3 else 65
            if seller or other_score >= 3:
                confidence -= 25
            if not products and not question and demand_score < 4:
                confidence -= 10
            unknown = self._unknown_terms(text, tokens, geo_tokens, has_known=bool(products))
            return result(
                demand_best, relevance, confidence,
                demand_type=self._lex.demand_categories[demand_best], unknown=unknown,
            )

        # Намерения спроса нет; код закрытия/аксессуара всё равно ставится —
        # для счётчика «закрытые запросы» в отчёте.
        reason = self._exclusion(norm_i, spans)
        if other_best is not None and other_score >= 2:
            return result(other_best, 20, 80 if other_score >= 3 else 60, reason=reason)
        if seller:
            return result(SELLER_AD, 10, 45, reason=reason)
        # Есть препарат/тематика, но намерение не распознано.
        return result(UNCERTAIN, 30 if products else 20, 30 if demand_score else 35, reason=reason)

    # ---------------- этап 2 ----------------

    def needs_ai(self, r: ClassificationResult) -> bool:
        if self._ai is None:
            return False
        if r.category == IRRELEVANT or r.geo == GEO_OTHER:
            return False
        return r.confidence < self._ai_cutoff

    async def classify(self, text: str) -> ClassificationResult:
        r = self.classify_rules(text)
        if not self.needs_ai(r):
            return r
        snippet = scrub_for_ai(text, max_chars=self._ai_max_chars)
        hints = {"rules_category": r.category, "products": list(r.products), "geo": r.geo}
        try:
            verdict = await self._ai(snippet, hints)
        except Exception:
            logger.warning("threads: этап 2 недоступен, остаётся результат правил", exc_info=False)
            return r
        if verdict is None:
            return r
        return self.merge_ai(r, verdict)

    def merge_ai(self, r: ClassificationResult, verdict: AiVerdict) -> ClassificationResult:
        products = list(r.products)
        unknown = list(r.unknown_terms)
        for name in verdict.products:
            norm = normalize_text(name)
            canonical = self._lex.match_token(norm) if " " not in norm else None
            if canonical:
                if canonical not in products:
                    products.append(canonical)
            elif norm and norm not in unknown and len(norm) >= self._lex.unknown_min_length:
                unknown.append(norm)
        demand_type = self._lex.demand_categories.get(verdict.category)
        relevance = max(0, min(100, int(verdict.relevance_score)))
        counted = bool(demand_type and r.geo in self._count_geo and relevance >= self._threshold)
        return replace(
            r, category=verdict.category, relevance_score=relevance, demand_type=demand_type,
            products=tuple(products), unknown_terms=tuple(unknown[:3]), stage="ai",
            counted=counted, ai_cost_usd=verdict.cost_usd,
        )
