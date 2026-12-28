"""Threads, medicine_tbilisi — второй раунд правил (28.12.2026).

Ошибки holdout-3 разобраны по группам; здесь закреплены общие правила
своими формулировками, а не фразы набора:
- два города: решает предложение с самим запросом, затем — где автор;
- аэропорт Тбилиси — пересадка; «только в X, Тбилиси не предлагать»;
- аксессуар вместо препарата (в т.ч. «препарат уже есть» в другом
  предложении);
- «not looking to buy», привычка «ვყიდულობ» против «ვყიდულობ X-ს»;
- доставка, цена, эллиптические вопросы, приоритет явной покупки;
- грузинские вопросительные слова только целым словом («ფასად» ≠ «სად»).
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.factory import build_classifier
from reader.threads_monitor.geo import GEO_CONFIRMED, GEO_OTHER, GEO_POSSIBLE, GeoClassifier


@pytest.fixture(scope="module")
def cfg():
    return load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)


@pytest.fixture(scope="module")
def direction(cfg):
    return cfg.direction("medicine_tbilisi")


@pytest.fixture(scope="module")
def clf(cfg, direction):
    return build_classifier(cfg, direction)


@pytest.fixture(scope="module")
def geo(cfg, direction):
    return GeoClassifier.from_file(
        cfg.resolve(cfg.geo_file), target_place=direction.target_place, target_country=direction.target_country,
    )


# ---------------- два города ----------------

@pytest.mark.parametrize("text", [
    "Подруга говорит, в Тбилиси Вегови есть. А где найти Вегови в Кутаиси?",
    "Telavi people — where can I get Ozempic? My cousin in Tbilisi can't help.",
    "გორში ვცხოვრობ და მუნჯარო მჭირდება. თბილისში ბევრია, მაგრამ აქ სად ვიშოვო?",
    "Я сейчас в Гори, в Тбилиси выбраться не получится. Нужен Мунджаро, где есть?",
])
def test_need_in_other_city_even_if_tbilisi_mentioned(clf, text):
    r = clf.classify_rules(text)
    assert r.geo == GEO_OTHER and not r.counted


@pytest.mark.parametrize("text", [
    "В Батуми Оземпика нет совсем. Где купить Оземпик в Тбилиси?",
    "Nothing in Kutaisi. Which pharmacy in Tbilisi has Wegovy?",
])
def test_request_sentence_names_tbilisi(clf, text):
    r = clf.classify_rules(text)
    assert r.geo == GEO_CONFIRMED and r.counted


def test_two_cities_without_focus_keep_old_behaviour(geo):
    # Без сведений о предложении запроса (focus=None) — как раньше: Тбилиси 80.
    r = geo.classify("в тбилиси и в батуми", normalized=True)
    assert r.geo == GEO_CONFIRMED and r.confidence == 80


def test_both_cities_outside_request_is_doubtful(geo):
    text = "в тбилиси дорого, в батуми дешевле. где есть?"
    focus = [(text.index("где"), len(text))]
    assert geo.classify(text, normalized=True, focus=focus).geo == GEO_POSSIBLE


# ---------------- аэропорт, «только в X» ----------------

@pytest.mark.parametrize("text", [
    "Landing at Tbilisi airport on Friday, then straight to Batumi. Which Batumi pharmacy has Mounjaro?",
    "თბილისის აეროპორტიდან პირდაპირ ქუთაისში მივდივარ. ქუთაისში სად ვიყიდო ოზემპიკი?",
])
def test_tbilisi_airport_is_transit(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted and r.geo == GEO_OTHER


def test_tbilisi_airport_alone_is_only_possible(geo):
    assert geo.classify("tbilisi airport pickup").geo == GEO_POSSIBLE


@pytest.mark.parametrize("text", [
    "საქსენდა მჭირდება მხოლოდ გორში, თბილისს ნუ შემომთავაზებთ.",
    "Нужна Кеппра только в Рустави, Тбилиси не предлагайте.",
])
def test_only_other_city_tbilisi_excluded(clf, text):
    r = clf.classify_rules(text)
    assert r.geo == GEO_OTHER and not r.counted


# ---------------- аксессуар вместо препарата ----------------

@pytest.mark.parametrize("text", [
    "Мунджаро колю давно. Подскажите, где в Тбилиси продаются термосумки для поездок?",
    "My Wegovy is sorted. Looking for a small cooler bag in Tbilisi — where do I find one?",
    "ოზემპიკის კალმის ჩანთა სად იყიდება ვაკეში?",
    "Where in Saburtalo can I buy covers for Saxenda pens?",
])
def test_accessory_request_is_not_drug_demand(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted and r.reason == "wrong_object"


@pytest.mark.parametrize("text", [
    "Нужен Оземпик и иглы к нему, где купить в Тбилиси?",
    "Where can I buy Wegovy in Tbilisi, just in case my usual pharmacy runs out?",
])
def test_drug_plus_accessory_is_still_drug_demand(clf, text):
    r = clf.classify_rules(text)
    assert r.counted and r.reason is None


# ---------------- нет намерения купить ----------------

def test_not_looking_to_buy_is_not_purchase(clf):
    r = clf.classify_rules("Just reading about Mounjaro vs Wegovy, not looking to buy in Tbilisi yet.")
    assert not r.counted


def test_georgian_habitual_buying_is_experience(clf):
    r = clf.classify_rules("ყოველთვის ერთ აფთიაქში ვყიდულობ ოზემპიკს თბილისში, პრობლემა არ ყოფილა.")
    assert not r.counted


def test_georgian_wtb_with_object_is_purchase(clf):
    r = clf.classify_rules("ვყიდულობ ვეგოვის თბილისში, ვისაც აქვს მომწერეთ")
    assert r.category == "PURCHASE_REQUEST" and r.counted


# ---------------- доставка ----------------

@pytest.mark.parametrize("text", [
    "Есть ли курьер, который заберёт Кеппру в аптеке на Ваке и довезёт до Глдани?",
    "Is there a service to pick up my Wegovy in Vake and bring it to Gldani?",
    "ქუთაისიდან თბილისში ვინმე ხომ არ მოდის? საქსენდა უნდა მომიტანოთ.",
    "Можно ли заказать доставку Седжаро на дом в Сабуртало?",
    "Is there a Tbilisi pharmacy that will deliver Ozempic to Isani?",
    "Anyone driving from Kutaisi to Tbilisi on Sunday? I need Keppra brought up to Tbilisi.",
])
def test_delivery_phrasings(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "DELIVERY_REQUEST" and r.counted


# ---------------- цена ----------------

@pytest.mark.parametrize("text", [
    "What do pharmacies in Tbilisi charge for Mounjaro now?",
    "Ozempic cost in Tbilisi?",
    "ვაკეში საქსენდა რა ფასად იყიდება?",
    "Saburtalo: what does Keppra cost these days?",
    "ოზემპიკი რა ღირს გლდანში? ვინც იცით, მომწერეთ.",
])
def test_price_phrasings(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "PRICE_REQUEST" and r.counted


def test_georgian_where_is_a_whole_word(clf):
    # «ფასად» (по какой цене) содержит буквы «სად» (где) — это не вопрос «где».
    r = clf.classify_rules("მუნჯარო რა ფასად არის თბილისში?")
    assert r.category == "PRICE_REQUEST"
    assert "AVAILABILITY_REQUEST" not in r.scores


# ---------------- эллиптические вопросы ----------------

@pytest.mark.parametrize("text", [
    "Saxenda. Vake. Anybody?",
    "კეპრა, საბურთალო — სადმე აქვთ?",
    "wegovy anywhere in tbilisi??",
    "Кеппра, Тбилиси, кто-нибудь?",
    "Has anyone had luck finding Mounjaro in Tbilisi?",
])
def test_elliptical_asks(clf, text):
    assert clf.classify_rules(text).counted


def test_anyone_interested_offer_is_not_elliptical_ask(clf):
    r = clf.classify_rules("Bringing Ozempic to Tbilisi next week. Anyone interested?")
    assert not r.counted


# ---------------- явная покупка важнее «где» ----------------

@pytest.mark.parametrize("text", [
    "Хочу купить Саксенду в Тбилиси. В какой аптеке она бывает?",
    "I want to buy Keppra in Vake — which pharmacy stocks it?",
])
def test_explicit_purchase_beats_where(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "PURCHASE_REQUEST" and r.counted
