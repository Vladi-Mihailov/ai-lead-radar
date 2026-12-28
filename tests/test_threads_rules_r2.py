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


# =====================================================================
# Третий раунд (ошибки holdout-4; holdout-4 после прогона — набор настройки)
# =====================================================================

@pytest.mark.parametrize("text", [
    "Саксенда у меня есть, а где в Тбилиси найти холодильник-сумку для ручек?",
    "ვეგოვი მაქვს, მაგრამ ჩანთა მჭირდება კალმისთვის. ვაკეში სად იყიდება?",
    "Already have my Ozempic, but I need a cooling pouch for the pen. Where in Tbilisi?",
])
def test_have_the_drug_want_an_accessory(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted and r.reason == "wrong_object"


def test_possession_without_accessory_is_not_an_exclusion(clf):
    # «у меня есть рецепт» — препарат не «есть», запрос остаётся
    r = clf.classify_rules("У меня есть рецепт на Оземпик, где купить в Тбилиси?")
    assert r.counted


@pytest.mark.parametrize("text", [
    "Сдаю комнату в Сабуртало, ищу соседку. Сама работаю в аптеке, дома бываю редко.",
    "Looking for a flatmate in Vake, I work at a pharmacy downtown, quiet and tidy.",
    "ვეძებ ბინის მეზობელს ისანში, აფთიაქში ვმუშაობ ღამის ცვლაში.",
])
def test_pharmacy_as_workplace_is_not_demand(clf, text):
    assert not clf.classify_rules(text).counted


@pytest.mark.parametrize("text", [
    "29-ში სტამბოლიდან თბილისში ჩამოვდივარ. თუ ვინმეს წამალი სჭირდება, მომწერეთ.",
    "Еду в Тбилиси из Еревана в пятницу. Если кому-то нужно привезти лекарства — пишите.",
    "Driving Yerevan to Tbilisi on Monday — if anyone needs meds brought over, DM me.",
])
def test_traveller_offer_is_seller(clf, text):
    r = clf.classify_rules(text)
    assert not r.counted


@pytest.mark.parametrize("text", [
    "შეიძლება ოზემპიკის შემოტანა საქართველოში ბარგით? თბილისში ვფრინავ.",
    "Можно ли ввезти Мунджаро в Грузию в ручной клади? Лечу в Тбилиси.",
    "Can I bring Wegovy into Georgia in hand luggage? Moving to Tbilisi.",
])
def test_customs_question_is_information(clf, text):
    assert not clf.classify_rules(text).counted


def test_past_tense_brought_me_is_not_a_request(clf):
    r = clf.classify_rules("მადლობა მეგობარს, ვინც ბათუმიდან თბილისში მუნჯარო ჩამომიტანა. საკითხი მოგვარებულია.")
    assert not r.counted


@pytest.mark.parametrize("text", [
    "Брала Оземпик в Тбилиси за 400 лари в ноябре. Сколько стоит сейчас — не знаю, просто делюсь.",
    "Bought Saxenda in Tbilisi for 380 GEL last month. No idea what it costs today, just sharing.",
    "გასულ კვირას კეპრა თბილისში 90 ლარად ვიყიდე. ახლა რა ღირს, არ ვიცი, უბრალოდ გიზიარებთ.",
])
def test_past_price_just_sharing_is_not_price_request(clf, text):
    assert not clf.classify_rules(text).counted


def test_price_question_with_sharing_word_in_question_is_still_counted(clf):
    r = clf.classify_rules("Just sharing my frustration — how much is Ozempic in Tbilisi now?")
    assert r.counted and r.category == "PRICE_REQUEST"


def test_georgian_latin_script_question(clf):
    r = clf.classify_rules("sad aris mounjaro tbilisshi?? saburtaloze tu ar aris")
    assert r.counted


def test_possessive_city_is_not_origin(geo):
    assert geo.classify("Is Wegovy gone from Tbilisi's pharmacies?").geo == GEO_CONFIRMED


def test_georgian_towards_tbilisi(geo):
    assert geo.classify("ბათუმიდან თბილისისკენ ვინმე მოდის?").geo == GEO_CONFIRMED


@pytest.mark.parametrize("text", [
    "Может кто-то забрать Мунджаро в аптеке на Ваке и подвезти мне в Сололаки?",
    "Кто поможет с доставкой Кеппры в Глдани?",
])
def test_more_delivery_phrasings(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "DELIVERY_REQUEST" and r.counted


def test_buyer_write_me_in_dm_is_not_seller(clf):
    r = clf.classify_rules("срочно куплю тирзетту тбилиси, кто знает где — пишите в лс")
    assert r.category == "PURCHASE_REQUEST" and r.counted


@pytest.mark.parametrize("text", [
    "Обзвонила, наверное, все аптеки Тбилиси — Седжаро нет нигде. Где ещё искать?",
    "А в Ваке хоть в одной аптеке бывает Мунджаро?",
    "Кеппру в Дидубе найти не могу, подскажите аптеку.",
])
def test_more_availability_phrasings(clf, text):
    r = clf.classify_rules(text)
    assert r.category == "AVAILABILITY_REQUEST" and r.counted


@pytest.mark.parametrize("token,canonical_hint", [
    ("ქეპრა", "Кеппра"),       # ქ вместо კ
    ("ოზემფიკი", "Оземпик"),   # ფ вместо პ
])
def test_georgian_aspirated_ejective_confusion(cfg, direction, token, canonical_hint):
    from reader.threads_monitor.factory import build_lexicon
    lex = build_lexicon(cfg, direction)
    assert lex.match_token(token) == canonical_hint


def test_georgian_folding_does_not_invent_drugs(cfg, direction):
    from reader.threads_monitor.factory import build_lexicon
    lex = build_lexicon(cfg, direction)
    for word in ("ქალაქი", "თბილისი", "ფასი", "ჩანთა", "ცოტა"):
        assert lex.match_token(word) is None


def test_no_drug_and_one_weak_signal_is_not_demand(clf):
    assert not clf.classify_rules("Ищу аптеку в Ваке, где удобно припарковаться.").counted
