"""Threads, medicine_tbilisi — правила, добавленные 28.12.2026 по
регрессионному набору владельца (tests/fixtures/threads/qa_tbilisi).

Формулировки здесь свои, а не фразы набора: тесты закрепляют правило
(покупатель против продавца, цитаты, закрытые запросы, аксессуары,
место потребности, отрицания, словарь), а не конкретные публикации.
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.factory import build_classifier, build_lexicon
from reader.threads_monitor.geo import GeoClassifier
from reader.threads_monitor.lexicon import term_key
from reader.threads_monitor.normalize import normalize_text, sentence_spans, strip_quotes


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
def clf(cfg, direction):
    return build_classifier(cfg, direction)


@pytest.fixture(scope="module")
def geo(cfg, direction):
    return GeoClassifier.from_file(
        cfg.resolve(cfg.geo_file), target_place=direction.target_place, target_country=direction.target_country,
    )


def counted(clf, text):
    return clf.classify_rules(text).counted


# ---------------- покупатель, продавец, курьер ----------------

@pytest.mark.parametrize("text", [
    "Кто сможет привезти Кеппру в Глдани? Заплачу за доставку",
    "Could anyone deliver Saxenda to Saburtalo this week?",
    "ვინ მომიტანს საქსენდას საბურთალოზე?",
])
def test_who_will_bring_is_delivery_demand(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "DELIVERY_REQUEST" and r.counted


@pytest.mark.parametrize("text", [
    "Лечу в Тбилиси в субботу, могу привезти Оземпик. Кому нужно — пишите",
    "Flying to Tbilisi next week, I can bring Mounjaro. Anyone interested?",
    "ზეგ თბილისში ჩამოვდივარ, შემიძლია მუნჯარო ჩამოგიტანოთ. ვის სჭირდება?",
])
def test_i_can_bring_is_an_offer_not_demand(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "SELLER_AD" and not r.counted


def test_seller_rhetorical_question_is_seller(clf):
    r = clf.classify_rules("Ищете Мунджаро в Тбилиси? У нас есть, пишите в личку")
    assert r.category == "SELLER_AD" and not r.counted
    r = clf.classify_rules("Need Keppra in Vake? We've got it, message us.")
    assert r.category == "SELLER_AD" and not r.counted


def test_question_in_first_sentence_does_not_hide_seller_signals(clf):
    # Признаки продавца с not_question проверяются по своему предложению.
    r = clf.classify_rules("Где купить Тирзетту в Тбилиси? Есть в наличии, оригинал, звоните.")
    assert r.category == "SELLER_AD" and not r.counted


def test_buyer_quoting_offers_is_still_demand(clf):
    r = clf.classify_rules("Мне пишут «привезу за три дня», а нужно сегодня. В какой аптеке Тбилиси есть Кеппра?")
    assert r.counted and r.category == "AVAILABILITY_REQUEST"
    r = clf.classify_rules("Got “we deliver” spam all day. Which Saburtalo pharmacy has Wegovy?")
    assert r.counted


def test_strip_quotes_keeps_positions():
    norm = normalize_text("Вижу «могу привезти» везде. Где есть?")
    stripped = strip_quotes(norm)
    assert len(stripped) == len(norm) and "привезти" not in stripped


def test_sentence_spans_mark_questions():
    spans = sentence_spans(normalize_text("Где купить? У нас есть. Пишите!"))
    assert [q for _, _, q in spans] == [True, False, False]


# ---------------- закрытые запросы ----------------

@pytest.mark.parametrize("text", [
    "Искала Саксенду в Тбилиси. Уже нашла, всем спасибо!",
    "Где в Ваке Оземпик? UPD: купила, вопрос закрыт",
    "Need Keppra in Tbilisi. Update: found it, thanks everyone",
    "თბილისში კეპრა მჭირდებოდა, უკვე ვიშოვე. მადლობა!",
])
def test_resolved_request_is_not_counted(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted and r.reason == "resolved"


def test_question_about_finding_is_not_resolved(clf):
    r = clf.classify_rules("Has anyone found Keppra in Tbilisi? Every pharmacy says no")
    assert r.counted and r.reason is None


# ---------------- не тот предмет ----------------

@pytest.mark.parametrize("text", [
    "Ищу сумку-холодильник для Мунджаро в Тбилиси, сам препарат уже есть",
    "Need a cooling case for my Wegovy pens, I'm in Vake",
    "ვეძებ ჩანთას მუნჯაროსთვის თბილისში, წამალი უკვე მაქვს",
])
def test_accessory_for_drug_is_wrong_object(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted and r.reason == "wrong_object"


def test_drug_and_accessory_without_for_is_still_demand(clf):
    r = clf.classify_rules("Где купить Оземпик в Тбилиси? И ещё ищу термосумку")
    assert r.counted


# ---------------- повторы и несколько препаратов ----------------

def test_repeated_name_is_one_mention_two_names_two(clf):
    r = clf.classify_rules("Тбилиси: сколько стоит Кеппра? Кеппра нужна срочно, Кеппра!")
    assert r.counted and list(r.products) == ["Кеппра"]
    r = clf.classify_rules("Vake — any pharmacy with Saxenda or Keppra in stock?")
    assert r.counted and sorted(r.products) == ["Кеппра", "Саксенда"]


# ---------------- категории ----------------

def test_explicit_delivery_beats_generic_availability(clf):
    r = clf.classify_rules("Нужна доставка Седжаро на Сабуртало. Может у кого есть курьер?")
    assert r.category == "DELIVERY_REQUEST" and r.counted


def test_price_question_with_brand_repeated(clf):
    r = clf.classify_rules("Saxenda in Vake: what's the usual price for Saxenda now?")
    assert r.category == "PRICE_REQUEST" and r.counted


def test_pharmacy_as_landmark_is_not_topic(clf):
    for text in (
        "Тбилиси, где купить цветы возле аптеки на Пекина?",
        "Looking for a flat near the pharmacy in Vake",
        "საბურთალოზე აფთიაქთან ოთახს ვეძებ",
    ):
        assert not counted(clf, text), text


# ---------------- место потребности ----------------

@pytest.mark.parametrize("text,expected", [
    ("Ищу Кеппру в Кутаиси, Тбилиси не предлагайте", "OTHER_CITY"),
    ("Need Wegovy in Batumi, please don't suggest Tbilisi", "OTHER_CITY"),
    ("საქსენდა ქუთაისში მჭირდება, თბილისი არ მაწყობს", "OTHER_CITY"),
    ("Куплю Оземпик в Тбилиси, кроме Батуми ничего не предлагать", "TBILISI_CONFIRMED"),
    ("Ищу Мунджаро в Тбилиси, Батуми не предлагать", "TBILISI_CONFIRMED"),
    ("Keppra in Tbilisi please, skip offers from Kutaisi", "TBILISI_CONFIRMED"),
    ("მუნჯაროს ვიყიდი თბილისში, ქუთაისში არ მაწყობს", "TBILISI_CONFIRMED"),
])
def test_place_negation(geo, text, expected):
    assert geo.classify(text).geo == expected


def test_verb_negation_does_not_negate_place(geo):
    assert geo.classify("Не могу найти Оземпик в Тбилиси").geo == "TBILISI_CONFIRMED"
    assert geo.classify("Can't find Keppra in Tbilisi anywhere").geo == "TBILISI_CONFIRMED"


@pytest.mark.parametrize("text,expected", [
    ("Кто отвезёт Кеппру из Тбилиси в Кутаиси?", "OTHER_CITY"),
    ("Who can send Saxenda from Tbilisi?", "TBILISI_POSSIBLE"),
    ("Кто привезёт Седжаро из Батуми в Тбилиси?", "TBILISI_CONFIRMED"),
    ("ვინ ჩამომიტანს კეპრას რუსთავიდან თბილისში?", "TBILISI_CONFIRMED"),
    ("Я из Тбилиси, где найти Кеппру?", "TBILISI_CONFIRMED"),
    ("I'm from Tbilisi, where do I get Saxenda?", "TBILISI_CONFIRMED"),
    ("თბილისიდან ვარ, სად ვიყიდო კეპრა?", "TBILISI_CONFIRMED"),
])
def test_origin_destination_and_residence(geo, text, expected):
    assert geo.classify(text).geo == expected


@pytest.mark.parametrize("text", [
    "Прилетаю в TBS, оттуда сразу в Батуми. Где в Батуми Кеппра?",
    "Landing at TBS, then a bus to Kutaisi — where to buy Saxenda there?",
])
def test_airport_transit_is_not_tbilisi(clf, text):
    r = clf.classify_rules(text)
    assert r.geo == "OTHER_CITY" and not r.counted


def test_country_only_is_possible_not_counted(clf):
    r = clf.classify_rules("Где в Грузии найти Саксенду?")
    assert r.geo == "TBILISI_POSSIBLE" and not r.counted


@pytest.mark.parametrize("text", [
    "Тбилсии где Кеппра есть?",
    "tbilsi keppra any pharmacy?",
    "Сабуртала, у кого есть Оземпик?",
])
def test_one_letter_city_typos(geo, text):
    assert geo.classify(text).geo == "TBILISI_CONFIRMED"


def test_fuzzy_city_does_not_catch_ordinary_words(geo):
    for text in ("Купить батуты детям", "Ищу тбилисскую прописку", "Ремонт москитных сеток"):
        assert geo.classify(text).geo in ("UNKNOWN", "TBILISI_CONFIRMED"), text
    assert geo.classify("Купить батуты детям").geo == "UNKNOWN"
    assert geo.classify("Ремонт москитных сеток").geo == "UNKNOWN"


@pytest.mark.parametrize("text", ["I'd buy Mounjaro in Didi Dighomi", "Куплю Оземпик, Вазисубани", "ვაზისუბანში ოზემპიკს ვიყიდი"])
def test_more_districts(geo, text):
    assert geo.classify(text).geo == "TBILISI_CONFIRMED"


# ---------------- словарь ----------------

@pytest.mark.parametrize("token,canonical", [
    ("саксенду", "Саксенда"), ("саксендой", "Саксенда"), ("saxenda", "Саксенда"), ("საქსენდას", "Саксенда"),
    ("საქსენდით", "Саксенда"), ("кеппру", "Кеппра"), ("кепру", "Кеппра"), ("keppra", "Кеппра"),
    ("კეპრას", "Кеппра"), ("კეპრით", "Кеппра"), ("ოზემპიკისთვის", "Оземпик"), ("მუნჯაროსთვის", "Мунджаро"),
])
def test_new_brands_and_georgian_cases(lexicon, token, canonical):
    assert lexicon.match_token(normalize_text(token)) == canonical


def test_slugs_are_unique_latin_ids(lexicon):
    slugs = [p.slug for p in lexicon.products]
    assert all(slugs) and len(slugs) == len(set(slugs))
    assert lexicon.slug("Кеппра") == "keppra" and lexicon.slug("Саксенда") == "saxenda"


def test_new_brands_have_no_invented_substance(lexicon):
    for name in ("Саксенда", "Кеппра"):
        product = lexicon.product(name)
        assert product.substance is None and product.substance_status == "unconfirmed"


@pytest.mark.parametrize("word", [
    "Нино", "Тамара", "Ксения", "Сабина", "Сандра", "Кира", "Петра", "Георгий", "Мария", "Кеша",
    "ნინო", "თამარი", "გიორგი", "ქეთევანი", "მარიამი",
    "Sandra", "Kendra", "Sabrina", "Wendy", "Kevin", "Kepler",
    "эпилепсия", "диабет", "депрессия", "мигрень", "гастрит", "epilepsy", "diabetes", "ეპილეფსია",
])
def test_names_and_diagnoses_never_become_drugs(lexicon, word):
    assert lexicon.match_token(normalize_text(word)) is None


def test_term_key_joins_scripts_and_cases():
    keys = {term_key(w) for w in ("Виктоза", "виктозу", "Victoza", "ვიქტოზა", "ვიქტოზას")}
    assert len(keys) == 1
    keys = {term_key(w) for w in ("Трулисити", "Trulicity", "ტრულისითი")}
    assert len(keys) == 1
    assert term_key("Виктоза") != term_key("Трулисити")


def test_latin_brand_in_georgian_text_is_a_new_term_candidate(clf):
    r = clf.classify_rules("თბილისში რომელ აფთიაქშია Rybelsus მარაგში?")
    assert "rybelsus" in r.unknown_terms
