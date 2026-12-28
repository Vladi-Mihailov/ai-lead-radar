"""«ФармМост»: анонимный опрос без контактов, отдельная заявка на связь с
согласием, защита от повторного нажатия, отмена, отказ от свободного
текста/медиа, отделение от Threads, агрегаты, срок хранения."""

import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.pharmbridge import survey as fm
from reader.pharmbridge.storage import PharmBridgeStore

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
CHAT = 987654321


@pytest.fixture
def store(tmp_path):
    s = PharmBridgeStore(tmp_path / "fm.db")
    yield s
    s.close()


@pytest.fixture
def flow(store):
    return fm.PharmBridgeSurvey(store, clock=lambda: NOW)


def _data(reply, label):
    for row in reply.rows:
        for text, data in row:
            if text == label:
                return data
    raise AssertionError(f"нет кнопки {label!r}: {[t for r in reply.rows for t, _ in r]}")


def _walk_to_saved(flow, drug="Мунджаро", question="Доставка"):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    r = flow.press(CHAT, _data(r, "Тбилиси"))
    r = flow.press(CHAT, _data(r, drug))
    return flow.press(CHAT, _data(r, question))


def _db_values(store):
    conn = store._conn
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for row in conn.execute(f"SELECT * FROM {table}"):
            for v in row:
                yield table, v


def test_survey_saved_anonymously_without_contact(flow, store):
    r = _walk_to_saved(flow)
    assert "записан анонимно" in r.text and "Мунджаро" in r.text and "доставка" in r.text
    assert r.survey_id is not None
    assert store.survey_rows(date(2026, 12, 28), date(2026, 12, 28)) == [("tbilisi", "mounjaro", "delivery")]
    assert store.contacts() == []
    assert not any(str(CHAT) in str(v) for _, v in _db_values(store))     # chat id не хранится
    assert [t for row in r.rows for t, _ in row] == [fm.BTN_OPERATOR, fm.BTN_FINISH]


def test_double_press_saves_once(flow, store):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    city = _data(r, "Тбилиси")
    r = flow.press(CHAT, city)
    assert flow.press(CHAT, city).ignored                   # второе нажатие той же кнопки
    q_screen = flow.press(CHAT, _data(r, "Оземпик"))
    price = _data(q_screen, "Цена")
    saved = flow.press(CHAT, price)
    again = flow.press(CHAT, price)
    assert saved.survey_id is not None and again.ignored
    assert store.survey_count() == 1


def test_contact_requires_explicit_action_consent_and_confirm_once(flow, store):
    r = _walk_to_saved(flow, "Кеппра", "Наличие")
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    assert "не продажа" in r.text and "Платежей нет" in r.text and "не связывается" in r.text
    r = flow.press(CHAT, _data(r, fm.BTN_AGREE))
    assert r.text == fm.ASK_CONTACT
    r = flow.text(CHAT, "+995 555 12 34 56")
    send = _data(r, fm.BTN_SEND)
    done = flow.press(CHAT, send)
    assert done.contact_id is not None and done.finished
    assert flow.press(CHAT, send).ignored                   # повторное «Отправить»
    (c,) = store.contacts()
    assert (c.drug, c.question, c.contact) == ("keppra", "availability", "+995 555 12 34 56")
    # анонимный ответ не связан с заявкой: в fm_survey нет ни контакта, ни id заявки
    assert store.survey_rows(date(2026, 12, 28), date(2026, 12, 28)) == [("tbilisi", "keppra", "availability")]


def test_decline_keeps_only_anonymous_answer(flow, store):
    r = _walk_to_saved(flow)
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    r = flow.press(CHAT, _data(r, fm.BTN_DECLINE))
    assert r.finished and "контакт не сохранён" in r.text
    assert store.survey_count() == 1 and store.contacts() == []


def test_cancel_before_answer_saves_nothing(flow, store):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    r = flow.press(CHAT, _data(r, "Тбилиси"))
    r = flow.press(CHAT, _data(r, fm.BTN_CANCEL))
    assert r.finished and "Ничего не сохранено" in r.text
    assert store.survey_count() == 0


def test_cancel_by_text_at_contact_step(flow, store):
    r = _walk_to_saved(flow)
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    flow.press(CHAT, _data(r, fm.BTN_AGREE))
    r = flow.text(CHAT, "Отмена")
    assert r.finished and "контакт не сохранён" in r.text
    assert store.contacts() == [] and store.survey_count() == 1


def test_back_navigation(flow):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    r = flow.press(CHAT, _data(r, "Тбилиси"))
    r = flow.press(CHAT, _data(r, "Саксенда"))
    r = flow.press(CHAT, _data(r, fm.BTN_BACK))
    assert r.text == fm.STEP_DRUG


def test_other_city_counts_without_details(flow, store):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    r = flow.press(CHAT, _data(r, "Другой город"))
    assert r.finished and r.text == fm.OUT_OF_AREA
    assert store.survey_rows(date(2026, 12, 28), date(2026, 12, 28)) == [("other", None, None)]


def test_free_text_and_bad_contact_never_stored(flow, store):
    r = flow.start(CHAT)
    r = flow.press(CHAT, _data(r, fm.BTN_START))
    reply = flow.text(CHAT, "у меня диабет, нужен рецепт")
    assert reply.text.startswith(fm.USE_BUTTONS)
    r = _walk_to_saved(flow)
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    flow.press(CHAT, _data(r, fm.BTN_AGREE))
    bad = flow.text(CHAT, "диабет 2 типа, звоните +995555123456")
    assert bad.text == fm.BAD_CONTACT
    assert not any(isinstance(v, str) and "диабет" in v for _, v in _db_values(store))


def test_media_rejected(flow, store):
    flow.start(CHAT)
    r = flow.media(CHAT)
    assert r.text == fm.NO_MEDIA and store.survey_count() == 0


def test_buttons_from_old_message_are_stale(flow, store):
    r = flow.start(CHAT)
    old_start = _data(r, fm.BTN_START)
    flow.start(CHAT)                                         # новый сеанс — новый nonce
    assert flow.press(CHAT, old_start).ignored


def test_foreign_callback_ignored(flow):
    assert flow.press(CHAT, "thr_v:medicine_tbilisi:st:7d") is None


@pytest.mark.parametrize("value, ok", [
    ("@pharm_user1", True), ("+995 555 12 34 56", True), ("555-123-456", True),
    ("@ab", False), ("привет", False), ("+1", False), ("звоните 555123456", False),
])
def test_contact_validation(value, ok):
    assert (fm.valid_contact(value) is not None) is ok


def test_all_texts_make_no_promises_and_no_payments():
    texts = [fm.INTRO, fm.SAVED, fm.TERMS, fm.DONE, fm.CONFIRM, fm.OUT_OF_AREA, fm.DECLINED, fm.FINISHED]
    joined = "\n".join(texts).lower()
    for bad in (r"\bдоставим\b", r"\bпродадим\b", r"\bгарантируем\b", r"\bоплатит", r"\bкупите у нас\b",
                r"\bрекомендуем\b", r"\bзамен"):
        assert not re.search(bad, joined), bad
    assert "не продаём" in joined and "платежей нет" in joined


def test_callback_data_fits_telegram_limit(flow):
    r = _walk_to_saved(flow)
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    for row in r.rows:
        for _, data in row:
            assert len(data.encode("utf-8")) <= 64


def test_separate_from_threads(store):
    tables = {t for (t,) in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables and all(t.startswith("fm_") for t in tables)
    for path in (PROJECT_ROOT / "reader" / "pharmbridge").glob("*.py"):
        assert "threads_monitor" not in path.read_text(encoding="utf-8"), path


def test_aggregates_and_operator_queue(flow, store):
    _walk_to_saved(flow, "Мунджаро", "Доставка")
    _walk_to_saved(flow, "Мунджаро", "Наличие")
    r = _walk_to_saved(flow, "Оземпик", "Цена")
    r = flow.press(CHAT, _data(r, fm.BTN_OPERATOR))
    r = flow.press(CHAT, _data(r, fm.BTN_AGREE))
    r = flow.text(CHAT, "@pharm_user1")
    flow.press(CHAT, _data(r, fm.BTN_SEND))
    a = fm.aggregates(store, date(2026, 12, 1), date(2026, 12, 31))
    assert a.tbilisi == 3 and a.by_drug["mounjaro"] == 2 and a.by_question["delivery"] == 1 and a.contact_requests == 1
    text = fm.format_aggregates(a)
    assert "Мунджаро — 2 (1 / 0 / 1)" in text and "@pharm_user1" not in text
    queue = fm.format_operator_queue(store)
    assert "@pharm_user1" not in queue and "@ph" in queue


def test_contacts_expire(store):
    store.add_contact(drug="ozempic", question="price", contact="@pharm_user1", consent_version="v",
                      at=NOW - timedelta(days=31), retention_days=30)
    store.add_contact(drug="ozempic", question="price", contact="@pharm_user2", consent_version="v",
                      at=NOW, retention_days=30)
    assert store.purge_expired(NOW) == 1
    assert [c.contact for c in store.contacts()] == ["@pharm_user2"]
