"""«ФармМост | Тбилиси», клиентский сценарий и хранилище: выбор языка
(RU/KA/EN), анонимный опрос без контактов, отдельная заявка на связь с
согласием, кнопка «Использовать @username», отзыв заявки по коду из кнопки,
защита от повторного нажатия, отмена, отказ от свободного текста/медиа,
дневные лимиты, отделение от Threads, статусы и стирание контакта,
миграция БД v1 → v2."""

import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.pharmbridge import i18n
from reader.pharmbridge import storage as st
from reader.pharmbridge import survey as fm
from reader.pharmbridge.i18n import t
from reader.pharmbridge.storage import PharmBridgeStore

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
CHAT = 987654321


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def store(tmp_path):
    s = PharmBridgeStore(tmp_path / "fm.db")
    yield s
    s.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def flow(store, clock):
    return fm.PharmBridgeSurvey(store, clock=clock)


def _labels(reply):
    return [text for row in reply.rows for text, _ in row]


def _data(reply, label):
    for row in reply.rows:
        for text, data in row:
            if text == label:
                return data
    raise AssertionError(f"нет кнопки {label!r}: {_labels(reply)}")


def _press(flow, reply, label, chat=CHAT):
    return flow.press(chat, _data(reply, label))


def _walk_to_saved(flow, drug="Мунджаро", question="Доставка", *, lang="ru", chat=CHAT, username=None):
    r = flow.start(chat, username=username)
    r = _press(flow, r, dict(i18n.LANG_BUTTONS)[lang], chat)
    r = _press(flow, r, t("btn_start", lang), chat)
    r = _press(flow, r, t("btn_tbilisi", lang), chat)
    r = _press(flow, r, drug, chat)
    return _press(flow, r, question, chat)


def _walk_to_contact(flow, **kwargs):
    lang = kwargs.get("lang", "ru")
    r = _walk_to_saved(flow, **kwargs)
    r = _press(flow, r, t("btn_operator", lang), kwargs.get("chat", CHAT))
    return _press(flow, r, t("btn_agree", lang), kwargs.get("chat", CHAT))


def _db_values(store):
    conn = store._conn
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for row in conn.execute(f"SELECT * FROM {table}"):
            for v in row:
                yield table, v


# ---------------- язык ----------------

def test_language_choice_first_and_all_three_languages(flow, store):
    r = flow.start(CHAT)
    assert _labels(r) == ["🇷🇺 Русский", "🇬🇪 ქართული", "🇬🇧 English"]
    assert store.survey_count() == 0
    for lang, drug, question in (("ru", "Мунджаро", "Доставка"), ("ka", "მუნჯარო", "მიწოდება"),
                                 ("en", "Mounjaro", "Delivery")):
        r = _walk_to_saved(flow, drug, question, lang=lang)
        assert t("saved", lang, drug=drug, question=question.lower()) == r.text
    langs = [row[0] for row in store._conn.execute("SELECT lang FROM fm_survey ORDER BY id")]
    assert langs == ["ru", "ka", "en"]


def test_language_can_be_changed_from_intro(flow):
    r = flow.start(CHAT)
    r = _press(flow, r, "🇬🇧 English")
    assert r.text.startswith("💊 PharmBridge")
    r = _press(flow, r, t("btn_lang", "en"))
    assert _labels(r)[0] == "🇷🇺 Русский"
    r = _press(flow, r, "🇬🇪 ქართული")
    assert t("btn_start", "ka") in _labels(r)


def test_every_text_key_has_three_languages():
    for key in i18n.all_keys():
        texts = i18n._T[key]
        assert set(texts) == set(i18n.LANGS), key
        assert all(v.strip() for v in texts.values()), key
    for lang in i18n.LANGS:
        assert set(i18n.DRUG_LABELS[lang]) == set(fm.DEFAULT_DRUGS) | {fm.DRUG_OTHER}
        assert set(i18n.QUESTION_LABELS[lang]) == set(fm.QUESTION_KEYS)
    # Подстановки одинаковые во всех языках (иначе format() упадёт).
    for key in i18n.all_keys():
        fields = {lang: set(re.findall(r"{(\w+)}", i18n._T[key][lang])) for lang in i18n.LANGS}
        assert len({frozenset(v) for v in fields.values()}) == 1, (key, fields)


def test_georgian_and_english_texts_are_not_russian():
    for key in i18n.all_keys():
        for lang in ("ka", "en"):
            assert not re.search("[а-яё]", i18n._T[key][lang], re.IGNORECASE), (key, lang)
        assert re.search("[ა-ჰ]", i18n._T[key]["ka"]) or key.startswith("btn_use") or "{" in i18n._T[key]["ka"], key


# ---------------- анонимный опрос ----------------

def test_survey_saved_anonymously_without_contact(flow, store):
    r = _walk_to_saved(flow)
    assert "записан анонимно" in r.text and "Мунджаро" in r.text and "доставка" in r.text
    assert store.survey_count() == 1 and store.contact_count(date(2026, 12, 1), date(2026, 12, 31)) == 0
    cols = {row[1] for row in store._conn.execute("PRAGMA table_info(fm_survey)")}
    # source — код канала из белого списка (survey.START_SOURCES), не данные человека
    assert cols == {"id", "at", "day", "city", "drug", "question", "is_test", "lang", "source"}
    assert all(str(CHAT) not in str(v) for _, v in _db_values(store))


def test_double_press_saves_once(flow, store):
    r = flow.start(CHAT)
    r = _press(flow, r, "🇷🇺 Русский")
    r = _press(flow, r, t("btn_start", "ru"))
    r = _press(flow, r, "Тбилиси")
    r = _press(flow, r, "Мунджаро")
    data = _data(r, "Доставка")
    first = flow.press(CHAT, data)
    second = flow.press(CHAT, data)
    assert not first.ignored and second.ignored and second.text == t("stale", "ru")
    assert store.survey_count() == 1


def test_cancel_before_answer_saves_nothing(flow, store):
    r = flow.start(CHAT)
    r = _press(flow, r, "🇷🇺 Русский")
    r = _press(flow, r, t("btn_start", "ru"))
    r = _press(flow, r, "Тбилиси")
    r = _press(flow, r, t("btn_cancel", "ru"))
    assert r.finished and t("cancelled_nothing", "ru") in r.text and store.survey_count() == 0


def test_back_navigation(flow):
    r = flow.start(CHAT)
    r = _press(flow, r, "🇷🇺 Русский")
    r = _press(flow, r, t("btn_start", "ru"))
    r = _press(flow, r, "Тбилиси")
    r = _press(flow, r, "Мунджаро")
    r = _press(flow, r, t("btn_back", "ru"))
    assert r.text == t("step_drug", "ru")
    r = _press(flow, r, "Кеппра")
    assert "Кеппра" in r.text


def test_other_city_counts_without_details(flow, store):
    r = flow.start(CHAT)
    r = _press(flow, r, "🇬🇧 English")
    r = _press(flow, r, t("btn_start", "en"))
    r = _press(flow, r, "Another city")
    assert r.finished and t("out_of_area", "en") in r.text
    assert store.survey_rows(date(2026, 12, 1), date(2026, 12, 31)) == [("other", None, None)]


def test_other_drug_is_a_button(flow, store):
    r = _walk_to_saved(flow, "Другого нет в списке", "Стоимость")
    assert "другой (нет в списке)" in r.text
    assert store.survey_rows(date(2026, 12, 1), date(2026, 12, 31)) == [("tbilisi", "other", "price")]


def test_configured_drug_list(store, clock):
    flow = fm.PharmBridgeSurvey(store, clock=clock, drugs=("keppra", "ozempic"))
    r = flow.start(CHAT, lang="ru")
    r = _press(flow, r, t("btn_start", "ru"))
    r = _press(flow, r, "Тбилиси")
    assert _labels(r)[:3] == ["Кеппра", "Оземпик", "Другого нет в списке"]
    forged = _data(r, "Кеппра").replace("keppra", "mounjaro")
    assert flow.press(CHAT, forged).ignored


# ---------------- заявка на связь ----------------

def test_contact_requires_explicit_action_consent_and_confirm_once(flow, store):
    r = _walk_to_saved(flow)
    assert t("btn_operator", "ru") in _labels(r)
    r = _press(flow, r, t("btn_operator", "ru"))
    assert "черновик" in r.text and "30 дней" in r.text
    r = _press(flow, r, t("btn_agree", "ru"))
    assert r.text == t("ask_contact", "ru")                 # без @username в профиле — без кнопки
    r = flow.text(CHAT, "+995 555 12 34 56")
    send = _data(r, t("btn_send", "ru"))
    done = flow.press(CHAT, send)
    assert done.finished and done.contact_id and flow.press(CHAT, send).ignored
    contacts = store.contacts()
    assert len(contacts) == 1 and contacts[0].contact == "+995 555 12 34 56" and contacts[0].lang == "ru"
    assert contacts[0].status == st.NEW
    # Анонимный ответ с заявкой не связан: в fm_contact нет ссылки на fm_survey.
    cols = {row[1] for row in store._conn.execute("PRAGMA table_info(fm_contact)")}
    assert not any("survey" in c for c in cols)


def test_use_my_username_button(flow, store):
    r = _walk_to_contact(flow, username="pharm_user1")
    assert t("ask_contact_me", "ru") in r.text
    r = _press(flow, r, "Использовать @pharm_user1")
    assert "@pharm_user1" in r.text
    _press(flow, r, t("btn_send", "ru"))
    assert store.contacts()[0].contact == "@pharm_user1"


def test_invalid_profile_username_is_not_offered(flow):
    r = _walk_to_contact(flow, username="ab")
    assert not any(label.startswith("Использовать") for label in _labels(r))


def test_decline_keeps_only_anonymous_answer(flow, store):
    r = _walk_to_saved(flow)
    r = _press(flow, r, t("btn_operator", "ru"))
    r = _press(flow, r, t("btn_decline", "ru"))
    assert r.finished and store.survey_count() == 1 and not store.contacts()


def test_cancel_by_text_at_contact_step(flow, store):
    _walk_to_contact(flow, lang="ka", drug="მუნჯარო", question="მიწოდება")
    r = flow.text(CHAT, "გაუქმება")
    assert r.finished and t("cancelled_saved", "ka") in r.text and not store.contacts()


def test_free_text_and_bad_contact_never_stored(flow, store):
    r = flow.start(CHAT, lang="ru")
    reply = flow.text(CHAT, "у меня диабет, нужен рецепт")
    assert reply.text.startswith(t("use_buttons", "ru"))
    _walk_to_contact(flow)
    bad = flow.text(CHAT, "диабет 2 типа, звоните +995555123456")
    assert bad.text == t("bad_contact", "ru")
    assert not any(isinstance(v, str) and "диабет" in v for _, v in _db_values(store))


def test_media_rejected(flow, store):
    flow.start(CHAT, lang="en")
    r = flow.media(CHAT)
    assert r.text == t("no_media", "en") and store.survey_count() == 0


def test_buttons_from_old_message_are_stale(flow):
    r = flow.start(CHAT)
    old = _data(r, "🇷🇺 Русский")
    flow.start(CHAT)                                         # новый сеанс — новый nonce
    assert flow.press(CHAT, old).ignored


def test_foreign_callback_ignored(flow):
    assert flow.press(CHAT, "thr_v:medicine_tbilisi:st:7d") is None
    assert flow.press(CHAT, "pbr_c:1") is None


@pytest.mark.parametrize("value, ok", [
    ("@pharm_user1", True), ("+995 555 12 34 56", True), ("555-123-456", True),
    ("@ab", False), ("привет", False), ("+1", False), ("звоните 555123456", False),
])
def test_contact_validation(value, ok):
    assert (fm.valid_contact(value) is not None) is ok


# ---------------- отзыв заявки клиентом ----------------

def _submit(flow, contact="@pharm_user1", lang="ru", chat=CHAT):
    r = _walk_to_contact(flow, lang=lang, chat=chat, drug=dict(ru="Оземпик", ka="ოზემპიკი", en="Ozempic")[lang],
                         question=dict(ru="Наличие", ka="ხელმისაწვდომობა", en="Availability")[lang])
    r = flow.text(chat, contact)
    return flow.press(chat, _data(r, t("btn_send", lang)))


def test_withdraw_erases_contact_without_session(flow, store, clock):
    done = _submit(flow, lang="en")
    withdraw = _data(done, t("btn_withdraw", "en"))
    assert re.fullmatch(r"fm:wen:\d+:[0-9a-f]{16}", withdraw)
    restarted = fm.PharmBridgeSurvey(store, clock=clock)    # перезапуск бота: сеансов нет
    r = restarted.press(CHAT, withdraw)
    assert r.finished and r.text == t("withdrawn", "en")
    c = store.contacts()[0]
    assert c.status == st.WITHDRAWN and c.contact == ""
    again = restarted.press(CHAT, withdraw)
    assert again.text == t("withdraw_gone", "en")
    # Код хранится только как sha256 и после отзыва стёрт.
    token = withdraw.rsplit(":", 1)[1]
    assert all(token not in str(v) for _, v in _db_values(store))
    assert store._conn.execute("SELECT cancel_hash FROM fm_contact").fetchone()[0] is None


def test_withdraw_with_wrong_code_is_ignored(flow, store):
    done = _submit(flow)
    data = _data(done, t("btn_withdraw", "ru"))
    forged = data[:-1] + ("0" if data[-1] != "0" else "1")
    assert flow.press(CHAT, forged).ignored
    other_id = re.sub(r":(\d+):", ":999:", data)
    assert flow.press(CHAT, other_id).ignored
    assert store.contacts()[0].status == st.NEW and store.contacts()[0].contact == "@pharm_user1"


def test_withdraw_after_staff_closed(flow, store):
    done = _submit(flow)
    cid = store.contacts()[0].id
    store.assign(cid, 7, by=7, at=NOW)
    store.set_status(cid, st.ANSWERED, by=7, at=NOW)
    store.set_status(cid, st.CLOSED, by=7, at=NOW)
    r = flow.press(CHAT, _data(done, t("btn_withdraw", "ru")))
    assert r.text == t("withdraw_gone", "ru")


# ---------------- лимиты ----------------

def test_daily_limits_per_chat_in_memory(store, clock):
    flow = fm.PharmBridgeSurvey(store, clock=clock, max_surveys_per_day=2, max_contacts_per_day=1)
    _walk_to_saved(flow)
    _submit(flow)                      # второй ответ + заявка
    assert flow.start(CHAT).text == t("limit_surveys", "ru")
    other = 111
    r = _walk_to_saved(flow, chat=other)
    assert not r.finished                                   # у другого чата свой лимит
    clock.now = NOW + timedelta(days=1)
    r = flow.start(CHAT)
    assert _labels(r)[0] == "🇷🇺 Русский"                    # новый день — снова можно
    # Лимит заявок: второй «Связаться» в тот же день — отказ.
    clock.now = NOW
    flow2 = fm.PharmBridgeSurvey(store, clock=clock, max_surveys_per_day=5, max_contacts_per_day=1)
    _submit(flow2, chat=222)
    r = _walk_to_saved(flow2, chat=222)
    r = _press(flow2, r, t("btn_operator", "ru"), chat=222)
    assert r.finished and r.text == t("limit_contacts", "ru")
    # Лимиты — только в памяти: в БД нет chat id.
    assert all(str(v) not in ("222", str(CHAT)) for _, v in _db_values(store))


# ---------------- тексты и формат кнопок ----------------

def test_all_texts_make_no_promises_and_no_payments():
    joined = "\n".join(i18n._T[k]["ru"] for k in i18n.all_keys()).lower()
    for bad in (r"\bдоставим\b", r"\bпродадим\b", r"\bгарантируем\b", r"\bоплатит", r"\bкупите у нас\b",
                r"\bрекомендуем\b", r"\bзамен"):
        assert not re.search(bad, joined), bad
    assert "не продаём" in joined and "платежей нет" in joined
    en = "\n".join(i18n._T[k]["en"] for k in i18n.all_keys()).lower()
    assert "we sell nothing" in en and "no payments" in en
    for bad in (r"\bwe will deliver\b", r"\bbuy from us\b", r"\bwe recommend\b", r"\bguarantee you\b"):
        assert not re.search(bad, en), bad


def test_callback_data_fits_telegram_limit(flow):
    long_name = "abcdefghijklmnopqrstuvwxyz_12345"          # 32 символа — максимум Telegram
    for i, lang in enumerate(i18n.LANGS):
        chat = 5000 + i
        r = _walk_to_contact(flow, lang=lang, username=long_name, chat=chat,
                             drug=i18n.drug_label("sedzharo", lang), question=i18n.question_label("availability", lang))
        for row in r.rows:
            for _, data in row:
                assert len(data.encode("utf-8")) <= 64
        r = flow.press(chat, _data(r, t("btn_use_me", lang, username="@" + long_name)))
        done = flow.press(chat, _data(r, t("btn_send", lang)))
        assert all(len(d.encode("ascii")) <= 64 for row in done.rows for _, d in row)


# ---------------- хранилище ----------------

def test_client_path_is_separate_from_threads(store):
    tables = {t for (t,) in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables and all(t.startswith("fm_") for t in tables)
    # Опрос, тексты и хранилище не знают о Threads; Threads читает только
    # адаптер аналитики (агрегаты для админки).
    for name in ("survey.py", "storage.py", "i18n.py", "config.py", "notifier.py"):
        assert "threads_monitor" not in (PROJECT_ROOT / "reader" / "pharmbridge" / name).read_text(encoding="utf-8")
    for path in (PROJECT_ROOT / "reader" / "pharmbridge_bot").glob("*.py"):
        assert "threads_monitor" not in path.read_text(encoding="utf-8"), path


def test_status_transitions_and_contact_erasure(store):
    cid = store.add_contact(drug="ozempic", question="price", contact="@pharm_user1", consent_version="v",
                            at=NOW, retention_days=30)
    assert not store.set_status(cid, st.CLOSED, by=7, at=NOW)           # из «новой» сразу не закрыть
    assert store.assign(cid, 7, by=8, at=NOW)
    c = store.get_contact(cid)
    assert c.status == st.IN_PROGRESS and c.manager_id == 7
    assert store.set_status(cid, st.ANSWERED, by=7, at=NOW)
    assert store.get_contact(cid).contact == "@pharm_user1"
    assert store.set_status(cid, st.CLOSED, by=7, at=NOW)
    c = store.get_contact(cid)
    assert c.status == st.CLOSED and c.contact == ""
    assert not store.assign(cid, 7, by=7, at=NOW) and not store.set_status(cid, st.IN_PROGRESS, by=7, at=NOW)
    actions = [(e.actor, e.action, e.value) for e in reversed(store.log(cid))]
    assert actions == [("client", "created", None), ("staff:8", "assigned", "7"), ("staff:8", "status", "in_progress"),
                       ("staff:7", "status", "answered"), ("staff:7", "status", "closed")]
    assert all("@pharm" not in str(v) for _, v in _db_values(store))


def test_back_to_new_unassigns(store):
    cid = store.add_contact(drug="ozempic", question="price", contact="@pharm_user1", consent_version="v",
                            at=NOW, retention_days=30)
    store.assign(cid, 7, by=7, at=NOW)
    assert store.set_status(cid, st.NEW, by=7, at=NOW)
    c = store.get_contact(cid)
    assert c.status == st.NEW and c.manager_id is None and c.contact == "@pharm_user1"


def test_contacts_expire_and_rows_kept_without_contact(store):
    store.add_contact(drug="ozempic", question="price", contact="@pharm_user1", consent_version="v",
                      at=NOW - timedelta(days=31), retention_days=30)
    store.add_contact(drug="ozempic", question="price", contact="@pharm_user2", consent_version="v",
                      at=NOW, retention_days=30)
    assert store.purge_expired(NOW) == 1
    assert store.purge_expired(NOW) == 0
    rows = {c.contact: c.status for c in store.contacts(limit=10)}
    assert rows == {"": st.EXPIRED, "@pharm_user2": st.NEW}


def test_delete_on_request(store):
    cid = store.add_contact(drug="ozempic", question="price", contact="+995555123456", consent_version="v",
                            at=NOW, retention_days=30)
    assert store.delete_contact(cid, by=7, at=NOW)
    c = store.get_contact(cid)
    assert c.status == st.DELETED and c.contact == ""
    assert not store.delete_contact(cid, by=7, at=NOW)


def test_observations_nonce_and_own_delete(store):
    first = store.add_observation(day=date(2026, 12, 28), drug="mounjaro", demand_type="delivery", count=3,
                                  channel="threads_manual", entered_by=7, at=NOW, nonce="abcd1234")
    assert first is not None
    assert store.add_observation(day=date(2026, 12, 28), drug="mounjaro", demand_type="delivery", count=3,
                                 channel="threads_manual", entered_by=7, at=NOW, nonce="abcd1234") is None
    with pytest.raises(ValueError):
        store.add_observation(day=date(2026, 12, 28), drug="mounjaro", demand_type="sale", count=1,
                              channel="threads_manual", entered_by=7, at=NOW)
    with pytest.raises(ValueError):
        store.add_observation(day=date(2026, 12, 28), drug="mounjaro", demand_type="price", count=0,
                              channel="threads_manual", entered_by=7, at=NOW)
    assert not store.delete_observation(first, by=8, now=NOW)              # чужое
    assert not store.delete_observation(first, by=7, now=NOW + timedelta(days=8))   # старше 7 дней
    assert store.delete_observation(first, by=7, now=NOW)
    assert store.observations(date(2026, 12, 1), date(2026, 12, 31)) == []


def test_migration_from_v1_keeps_data(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE fm_survey (id INTEGER PRIMARY KEY, at TEXT NOT NULL, day TEXT NOT NULL, city TEXT NOT NULL,
            drug TEXT, question TEXT, is_test INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE fm_contact (id INTEGER PRIMARY KEY, at TEXT NOT NULL, drug TEXT NOT NULL, question TEXT NOT NULL,
            contact TEXT NOT NULL, consent_version TEXT NOT NULL, expires_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new', is_test INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE fm_state (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO fm_survey (at, day, city, drug, question) VALUES ('2026-12-28T08:00:00', '2026-12-28', 'tbilisi', 'keppra', 'price');
        INSERT INTO fm_contact (at, drug, question, contact, consent_version, expires_at)
            VALUES ('2026-12-28T08:00:00', 'keppra', 'price', '@pharm_user1', 'v1', '2027-01-27T08:00:00');
    """)
    conn.commit()
    conn.close()
    s = PharmBridgeStore(db)
    try:
        assert s.get_state("schema_version") == str(st.SCHEMA_VERSION)
        c = s.contacts()[0]
        assert c.contact == "@pharm_user1" and c.updated_at == "2026-12-28T08:00:00" and c.lang is None
        assert s.contact_count(date(2026, 12, 28), date(2026, 12, 28)) == 1
        assert s.assign(c.id, 7, by=7, at=NOW)
        assert s.survey_rows(date(2026, 12, 1), date(2026, 12, 31)) == [("tbilisi", "keppra", "price")]
    finally:
        s.close()


def test_aggregates_by_language(flow, store):
    _walk_to_saved(flow, "Мунджаро", "Доставка")
    _walk_to_saved(flow, "Мунджаро", "Наличие")
    _walk_to_saved(flow, "ოზემპიკი", "ფასი", lang="ka")
    a = fm.aggregates(store, date(2026, 12, 1), date(2026, 12, 31))
    assert a.tbilisi == 3 and a.by_drug["mounjaro"] == 2 and a.by_lang == {"ru": 2, "ka": 1}
    assert "Мунджаро — 2 (1 / 0 / 1)" in fm.format_aggregates(a)


def test_mask_contact():
    assert fm.mask_contact("@pharm_user1") == "@p•••"
    assert fm.mask_contact("@abcde") == "@a•••"                 # короткий username не угадать
    assert fm.mask_contact("+995 555 12 34 56") == "тел. ••56"
    assert fm.mask_contact("555123456") == "тел. ••56"
    assert fm.mask_contact("") == "стёрт"


def test_erased_contacts_do_not_remain_in_db_files(tmp_path):
    store = PharmBridgeStore(tmp_path / "fm.db")
    try:
        ids = [store.add_contact(drug="keppra", question="price", contact=f"@secret_contact_{n}", consent_version="v",
                                 at=NOW, retention_days=30) for n in range(4)]
        store.delete_contact(ids[0], by=1, at=NOW)
        store.set_status(ids[1], st.DECLINED, by=1, at=NOW)
        store.withdraw(ids[2], "nohash", at=NOW)                        # неверный код — ничего не стирает
        store.purge_expired(NOW + timedelta(days=31))                   # стирает оставшиеся
        raw = b"".join(p.read_bytes() for p in tmp_path.iterdir() if p.is_file())
        assert b"secret_contact" not in raw
        assert all(store.get_contact(i).contact == "" for i in ids)
    finally:
        store.close()


# ---------------- канал привлечения по коду /start ----------------

def test_start_source_whitelisted_and_counted_in_funnel(flow, store, clock):
    from reader.pharmbridge_bot.handlers import route_message
    # «/start threads» из ссылки t.me/<бот>?start=threads
    r = route_message(flow, chat_id=CHAT, text="/start threads", has_media=False, username=None)
    r = _press(flow, r, dict(i18n.LANG_BUTTONS)["ru"])
    r = _press(flow, r, t("btn_start", "ru"))
    r = _press(flow, r, t("btn_tbilisi", "ru"))
    r = _press(flow, r, "Мунджаро")
    r = _press(flow, r, "Доставка")
    r = _press(flow, r, t("btn_operator", "ru"))
    r = _press(flow, r, t("btn_agree", "ru"))
    r = flow.text(CHAT, "+995 555 12 34 56")
    _press(flow, r, t("btn_send", "ru"))
    # неизвестный код и его отсутствие — «без кода», произвольная строка в БД не попадает
    _walk_to_saved(flow, chat=CHAT + 1)
    route_message(flow, chat_id=CHAT + 2, text="/start post_DAbc123_ivan", has_media=False, username=None)
    assert flow._sessions[CHAT + 2].source is None
    day = NOW.date()
    funnel = store.source_funnel(day, day)
    assert funnel["threads"] == {"surveys": 1, "contacts": 1, "answered": 0}
    assert funnel["direct"]["surveys"] == 1
    values = {v for _t, v in _db_values(store) if isinstance(v, str)}
    assert "post_DAbc123_ivan" not in values
    contact = store.contacts()[0]
    assert store.set_status(contact.id, st.IN_PROGRESS, by=1, at=NOW)
    assert store.set_status(contact.id, st.ANSWERED, by=1, at=NOW)
    assert store.source_funnel(day, day)["threads"]["answered"] == 1


def test_parse_start_source():
    assert fm.parse_start_source("Threads") == "threads"
    for bad in (None, "", "threads2", "post_123", "../x", "threads instagram"):
        assert fm.parse_start_source(bad) is None
