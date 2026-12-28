"""Threads-монитор, направление medicine_tbilisi: нормализация, словарь
препаратов, география, классификатор, обезличивание, качество на
выборках.

Пороги качества на held-out выборках — защита от регрессий, а не цель
подгонки: выборки написаны независимыми агентами, по ошибкам holdout2
правила не правились (см. docs/threads/ARCHITECTURE.md, «Оценка»)."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.threads_monitor.anonymize import contains_identifiers, scrub_for_ai, scrub_health, scrub_identifiers
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.evaluation import evaluate, load_cases
from reader.threads_monitor.factory import build_classifier, build_lexicon
from reader.threads_monitor.geo import GeoClassifier
from reader.threads_monitor.normalize import damerau_levenshtein, detect_language, normalize_text

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "threads"


@pytest.fixture(scope="module")
def cfg():
    return load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)


@pytest.fixture(scope="module")
def direction(cfg):
    return cfg.direction("medicine_tbilisi")


@pytest.fixture(scope="module")
def lexicon(cfg, direction):
    return build_lexicon(cfg, direction)


@pytest.fixture(scope="module")
def classifier(cfg, direction):
    return build_classifier(cfg, direction)


@pytest.fixture(scope="module")
def geo(cfg, direction):
    return GeoClassifier.from_file(
        cfg.resolve(cfg.geo_file), target_place=direction.target_place, target_country=direction.target_country,
    )


# ---------------- нормализация ----------------

def test_normalize_folds_case_yo_and_repeats(lexicon):
    # 3+ одинаковых буквы сжимаются до двух (двойные буквы слова сохраняются),
    # остаток добирает нечёткое сравнение словаря.
    assert normalize_text("ОЗЕМПИИИИК ещё") == "оземпиик еще"
    assert lexicon.match_token("оземпиик") == "Оземпик"


def test_normalize_fixes_latin_homoglyphs_in_cyrillic_words():
    # «Оzемпик» с латинскими o/z не должен стать отдельным словом-мусором
    assert "оземпик" in normalize_text("Oземпик")


def test_detect_language():
    assert detect_language("Где купить оземпик?") == "ru"
    assert detect_language("სად ვიყიდო ოზემპიკი?") == "ka"
    assert detect_language("where to buy ozempic") == "en"
    assert detect_language("Need Tirzetta в Батуми, кто-нибудь?") == "mixed"


def test_damerau_levenshtein_bounded():
    assert damerau_levenshtein("оземпик", "озепмик") == 1  # перестановка
    assert damerau_levenshtein("оземпик", "мунджаро", max_distance=2) > 2


# ---------------- словарь препаратов ----------------

@pytest.mark.parametrize(
    ("token", "canonical"),
    [
        ("оземпик", "Оземпик"),
        ("оземпика", "Оземпик"),
        ("оземпиком", "Оземпик"),
        ("озэмпик", "Оземпик"),
        ("ozempic", "Оземпик"),
        ("мунджаро", "Мунджаро"),
        ("mounjaro", "Мунджаро"),
        ("тирзетту", "Тирзетта"),
        ("тирзетты", "Тирзетта"),
        ("тирзепатида", "Тирзепатид"),
        ("семаглутидом", "Семаглутид"),
        ("квинсенту", "Квинсента"),
        ("вегови", "Вегови"),
        ("wegovy", "Вегови"),
        ("ოზემპიკი", "Оземпик"),
    ],
)
def test_lexicon_matches_spellings_declensions_typos(lexicon, token, canonical):
    assert lexicon.match_token(normalize_text(token)) == canonical


@pytest.mark.parametrize("token", ["озеро", "мундиаль", "семья", "квитанция", "тбилиси"])
def test_lexicon_does_not_match_unrelated_words(lexicon, token):
    assert lexicon.match_token(normalize_text(token)) is None


def test_lexicon_substances_only_when_confirmed(lexicon):
    """Не придумывать медицинские соответствия: действующее вещество — только
    у записей со статусом confirmed; у остальных — None."""
    assert lexicon.product("Оземпик").substance == "семаглутид"
    assert lexicon.product("Мунджаро").substance == "тирзепатид"
    for name in ("Тирзетта", "Седжаро", "Семавик", "Квинсента"):
        assert lexicon.product(name).substance is None


# ---------------- география ----------------

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Где в Тбилиси купить оземпик?", "TBILISI_CONFIRMED"),
        ("ищу мунджаро, Сабуртало", "TBILISI_CONFIRMED"),
        ("ozempic in tbilisi?", "TBILISI_CONFIRMED"),
        ("თბილისში სად ვიყიდო?", "TBILISI_CONFIRMED"),
        ("Где в Грузии купить оземпик?", "TBILISI_POSSIBLE"),
        ("Ищу оземпик в Батуми", "OTHER_CITY"),
        ("Нужен мунджаро в Ереване", "OTHER_CITY"),
        ("Привезите оземпик из Тбилиси в Ереван", "OTHER_CITY"),
        ("Где купить оземпик?", "UNKNOWN"),
    ],
)
def test_geo_classes(geo, text, expected):
    assert geo.classify(text).geo == expected


def test_geo_rustaveli_street_is_not_rustavi_city(geo):
    assert geo.classify("улица Руставели, аптека").geo != "OTHER_CITY"


def test_geo_georgia_mention_does_not_confirm_tbilisi(geo):
    assert geo.classify("Кто знает, есть ли оземпик в Грузии?").geo != "TBILISI_CONFIRMED"


# ---------------- классификатор ----------------

@pytest.mark.parametrize(
    ("text", "category", "counted"),
    [
        ("Есть ли в Тбилиси Оземпик в аптеках? Все обзвонила", "AVAILABILITY_REQUEST", True),
        ("Где в Тбилиси купить Оземпик?", "PURCHASE_REQUEST", True),
        ("Куплю Мунджаро 5 мг, Тбилиси", "PURCHASE_REQUEST", True),
        ("Кто летит из Москвы в Тбилиси? Нужно передать оземпик, отблагодарю", "DELIVERY_REQUEST", True),
        ("Сколько стоит Оземпик в Тбилиси?", "PRICE_REQUEST", True),
        ("Продаю Оземпик, Тбилиси, доставка, пишите в лс", "SELLER_AD", False),
        ("Кто колет семаглутид, как переносимость?", "MEDICAL_DISCUSSION", False),
        ("Минус 8 кг за два месяца на мунджаро", "PERSONAL_EXPERIENCE", False),
        ("Ищу оземпик в Батуми", "AVAILABILITY_REQUEST", False),
        ("Купила новый диван, доставка за день", "IRRELEVANT", False),
    ],
)
def test_classifier_examples(classifier, text, category, counted):
    result = classifier.classify_rules(text)
    assert result.category == category
    assert result.counted is counted



# Приоритетные формулировки владельца (лидогенерация, 28.12): класс
# намерения определяется всегда, в учёт спроса попадает только Тбилиси.
@pytest.mark.parametrize(
    ("text", "category", "tbilisi_variant"),
    [
        ("Где купить Седжаро?", "PURCHASE_REQUEST", "Где купить Седжаро в Тбилиси?"),
        ("Где найти Тирзетту?", "AVAILABILITY_REQUEST", "Где найти Тирзетту в Тбилиси?"),
        ("Кто привезёт Оземпик из России?", "DELIVERY_REQUEST", "Кто привезет оземпик из России в Тбилиси?"),
        ("В каких аптеках есть Семавик?", "AVAILABILITY_REQUEST", "В каких аптеках Тбилиси есть Семавик?"),
        ("Нужна доставка лекарств из России.", "DELIVERY_REQUEST", "Нужна доставка лекарств из России в Тбилиси"),
    ],
)
def test_priority_phrases_intent_and_tbilisi_only(classifier, text, category, tbilisi_variant):
    without_city = classifier.classify_rules(text)
    assert without_city.category == category
    assert without_city.counted is False  # география не подтверждена
    with_city = classifier.classify_rules(tbilisi_variant)
    assert with_city.category == category
    assert with_city.counted is True
    assert with_city.geo == "TBILISI_CONFIRMED"


@pytest.mark.parametrize(
    ("text", "category", "product"),
    [
        ("Ищу Мунджаро в Тбилиси.", "AVAILABILITY_REQUEST", "Мунджаро"),
        ("где купить сежаро тбилиси", "PURCHASE_REQUEST", "Седжаро"),
        ("ищу монжаро тбилиси", "AVAILABILITY_REQUEST", "Мунджаро"),
        ("аземпик тбилиси где взять", "AVAILABILITY_REQUEST", "Оземпик"),
        ("sad vipovo ozempiki tbilisshi?", "AVAILABILITY_REQUEST", "Оземпик"),
        ("სად ვიყიდო ოზემპიკი თბილისში?", "PURCHASE_REQUEST", "Оземпик"),
        ("Where can I buy Mounjaro in Tbilisi?", "PURCHASE_REQUEST", "Мунджаро"),
        ("Anyone bringing Ozempic from Russia to Tbilisi?", "DELIVERY_REQUEST", "Оземпик"),
        ("Сколько стоит Тирзетта в Тбилиси?", "PRICE_REQUEST", "Тирзетта"),
    ],
)
def test_priority_phrases_typos_translit_languages(classifier, text, category, product):
    result = classifier.classify_rules(text)
    assert result.category == category
    assert result.counted is True
    assert product in result.products


def test_priority_phrases_seller_ads_and_experience_not_counted(classifier):
    assert classifier.classify_rules("Продаю Мунджаро, Тбилиси, пишите в лс").category == "SELLER_AD"
    assert classifier.classify_rules("Колю Семавик месяц, минус 4 кг").counted is False

def test_classifier_result_json_shape(classifier):
    data = classifier.classify_rules("Где в Тбилиси купить Оземпик?").to_dict()
    for key in ("category", "relevance_score", "city", "geo_confidence", "products", "language", "demand_type"):
        assert key in data
    assert data["products"] == ["Оземпик"]
    assert data["city"] == "Tbilisi"


def test_multiple_products_one_request(classifier):
    result = classifier.classify_rules("Ищу в Тбилиси Оземпик или Мунджаро, кто знает где есть?")
    assert result.is_demand and result.counted
    assert set(result.products) == {"Оземпик", "Мунджаро"}


def test_unknown_drug_name_surfaced_for_review(classifier):
    result = classifier.classify_rules("Где в Тбилиси найти препарат Трулисити? Нигде нет")
    assert result.is_demand
    assert any("трулисити" in t for t in result.unknown_terms)


async def test_ai_stage_not_called_when_disabled(classifier):
    result = await classifier.classify("Где в Тбилиси купить Оземпик?")
    assert result.stage == "rules"


# ---------------- обезличивание ----------------

def test_scrub_identifiers_removes_contacts():
    text = "Меня зовут Анна, пишите @anna_tbs или +995 555 12 34 56, почта anna@example.com, https://t.me/x"
    scrubbed = scrub_identifiers(text)
    assert "@anna_tbs" not in scrubbed
    assert "555" not in scrubbed
    assert "anna@example.com" not in scrubbed
    assert "https://" not in scrubbed
    assert "Анна" not in scrubbed
    assert not contains_identifiers(scrubbed)


def test_scrub_health_removes_diagnoses():
    assert "диабет" not in scrub_health("У меня диабет 2 типа, ищу оземпик").lower()


def test_scrub_for_ai_limits_length_and_identifiers():
    text = "Ищу оземпик, звоните +995 555 000 000. " * 30
    out = scrub_for_ai(text, max_chars=400)
    assert len(out) <= 400
    assert not contains_identifiers(out)


# ---------------- качество на выборках ----------------

def test_quality_dev_set(classifier):
    report = evaluate(classifier, load_cases(FIXTURES / "medicine_dev.jsonl"))
    assert report.precision >= 0.95
    assert report.recall >= 0.95


@pytest.mark.parametrize("name", ["medicine_holdout.jsonl", "medicine_holdout2.jsonl"])
def test_quality_holdout_sets_meet_targets(classifier, name):
    """Цель задачи: Precision ≥ 90 %, Recall ≥ 80 %."""
    report = evaluate(classifier, load_cases(FIXTURES / name))
    assert report.precision >= 0.90
    assert report.recall >= 0.80


def test_fixtures_have_200_plus_posts_in_three_languages():
    cases = []
    for name in ("medicine_dev.jsonl", "medicine_holdout.jsonl", "medicine_holdout2.jsonl"):
        cases += load_cases(FIXTURES / name)
    assert len(cases) >= 200
    langs = {detect_language(c.text) for c in cases}
    assert {"ru", "ka", "en"} <= langs


# Целевые обсуждения владельца (29.12): 10 приоритетных препаратов, районы
# Тбилиси, три языка; исключения — продавцы, другие города, закрытые запросы.
@pytest.mark.parametrize(
    ("text", "category", "product"),
    [
        ("Где в Тбилиси купить Седжаро?", "PURCHASE_REQUEST", "Седжаро"),
        ("Кто-нибудь видел Тирзетту в аптеках Тбилиси?", "AVAILABILITY_REQUEST", "Тирзетта"),
        ("Ищу Мунджаро в Тбилиси.", "AVAILABILITY_REQUEST", "Мунджаро"),
        ("Где заказать Оземпик в Тбилиси?", "DELIVERY_REQUEST", "Оземпик"),
        ("Кто может привезти Семавик в Тбилиси?", "DELIVERY_REQUEST", "Семавик"),
        ("В какой аптеке Тбилиси есть Квинсента?", "AVAILABILITY_REQUEST", "Квинсента"),
        ("Сколько стоит Вегови в Тбилиси?", "PRICE_REQUEST", "Вегови"),
        ("Где найти Саксенду в Тбилиси?", "AVAILABILITY_REQUEST", "Саксенда"),
        ("Тирзепатид в Тбилиси где купить?", "PURCHASE_REQUEST", "Тирзепатид"),
        ("Семаглутид Тбилиси аптека есть?", "AVAILABILITY_REQUEST", "Семаглутид"),
        ("Ищу Оземпик на Сабуртало", "AVAILABILITY_REQUEST", "Оземпик"),
        ("Где купить Оземпик в Крцаниси?", "PURCHASE_REQUEST", "Оземпик"),
        ("Ищу Мунджаро в Дидгори", "AVAILABILITY_REQUEST", "Мунджаро"),
        ("Wegovy in Tbilisi price?", "PRICE_REQUEST", "Вегови"),
        ("Where to buy Saxenda in Tbilisi?", "PURCHASE_REQUEST", "Саксенда"),
        ("სად ვიყიდო ვეგოვი თბილისში?", "PURCHASE_REQUEST", "Вегови"),
        ("სად ვიშოვო მუნჯარო საბურთალოზე?", "PURCHASE_REQUEST", "Мунджаро"),
        ("Kvinsenta tbilisshi sad aris?", "AVAILABILITY_REQUEST", "Квинсента"),
        ("Кто везёт из Москвы в Тбилиси Квинсенту?", "DELIVERY_REQUEST", "Квинсента"),
    ],
)
def test_owner_target_discussions(classifier, text, category, product):
    result = classifier.classify_rules(text)
    assert (result.category, result.counted, result.geo) == (category, True, "TBILISI_CONFIRMED")
    assert product in result.products


@pytest.mark.parametrize(
    "text",
    [
        "В какой аптеке есть Квинсента?",                          # город не указан
        "Где купить Вегови в Батуми?",                              # другой город
        "Продаю Оземпик, Тбилиси, доставка",                        # продавец
        "Уже нашла Мунджаро в Тбилиси, спасибо всем",               # закрытый запрос
        "Где в Тбилиси купить Седжаро? UPD: купила, неактуально",   # закрыт обновлением
        "Колю Вегови третий месяц, минус 10 кг",                    # опыт, не спрос
    ],
)
def test_owner_exclusions_not_counted(classifier, text):
    assert classifier.classify_rules(text).counted is False


@pytest.mark.parametrize("district", ["Крцаниси", "Дидгори", "Глдани", "Ваке", "Сабуртало", "Варкетили"])
def test_tbilisi_districts_confirm_geography(geo, district):
    assert geo.classify(f"Ищу Оземпик, живу в районе {district}").geo == "TBILISI_CONFIRMED"
