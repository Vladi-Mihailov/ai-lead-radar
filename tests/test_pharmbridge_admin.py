"""Раздел «🌉 ФармМост | Тбилиси» в inviter_admin_bot: доступ на каждом входе,
сводка и рейтинг по раздельным источникам, динамика по завершённым дням,
очередь обращений (фильтры, карточка, ответственный, статусы, видимость
контакта), ручной ввод (шаги, двойное сохранение, своё число, удаление),
свой период, Excel без контактов, источник Threads (скрыт без доступа,
показан в демо), уведомления менеджерам, подключение в главное меню,
клиентский бот (адаптер, отказ запуска без включения/токена)."""

import asyncio
import io
import sys
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.inviter.repository import (
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import InviterRuntimeStateRepository
from reader.inviter_admin_bot import pharmbridge_callbacks as cb
from reader.inviter_admin_bot import texts as admin_texts
from reader.inviter_admin_bot.conversation import AdminBotController
from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
from reader.inviter_admin_bot.pharmbridge_controller import PharmBridgeController
from reader.inviter_admin_bot.service import InviterAdminService
from reader.pharmbridge import analytics as an
from reader.pharmbridge import storage as st
from reader.pharmbridge.config import Manager, load_pharmbridge_config
from reader.pharmbridge.factory import build_panel, build_survey
from reader.pharmbridge.notifier import PharmBridgeNotifier
from reader.pharmbridge.storage import PharmBridgeStore
from reader.pharmbridge_bot import handlers as bot_handlers
from reader.pharmbridge_bot import main as bot_main

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)      # 12:00 Тбилиси
MANAGER_A, MANAGER_B, ADMIN, STRANGER = 7001, 7002, 7003, 9999
TRUSTED = {MANAGER_A, MANAGER_B, ADMIN}
TITLE = "🌉 ФармМост | Тбилиси"


class _NoAuth:
    async def cancel(self, chat_id):
        return None


class Fx:
    def __init__(self, tmp_path, *, threads_cfg=None, threads_file=None):
        cfg = load_pharmbridge_config(PROJECT_ROOT / "config" / "pharmbridge.yaml", root=PROJECT_ROOT)
        self.cfg = replace(
            cfg, db_file=tmp_path / "fm.db", admin_panel_enabled=True, threads_config_file=threads_file,
            managers=(Manager(MANAGER_A, "Менеджер А"), Manager(MANAGER_B, "Менеджер Б"), Manager(STRANGER, "Чужой")),
        ).with_trusted(TRUSTED)
        self.store = PharmBridgeStore(self.cfg.db_file)
        self.now = NOW
        self.panel, self.closables = build_panel(self.cfg, store=self.store, clock=lambda: self.now,
                                                 threads_cfg=threads_cfg)
        self.states = AdminBotConversationStateRepository(":memory:")
        self.controller = PharmBridgeController(self.panel, self.states, is_trusted=lambda u: u in TRUSTED)
        self.survey = build_survey(self.cfg, self.store, clock=lambda: self.now)

    def close(self):
        for c in self.closables:
            c.close()
        self.store.close()

    def cb(self, data, user=MANAGER_A):
        return self.controller.handle_callback(data, chat_id=user, telegram_user_id=user)

    def answer(self, drug="mounjaro", question="delivery", *, at=None, lang="ru"):
        return self.store.add_survey(city="tbilisi", drug=drug, question=question, at=at or self.now, lang=lang)

    def request(self, drug="ozempic", question="availability", contact="@pharm_user1", *, at=None, lang="ru"):
        return self.store.add_contact(drug=drug, question=question, contact=contact, consent_version="v",
                                      at=at or self.now, retention_days=30, lang=lang)

    def observe(self, drug="mounjaro", kind="purchase", count=2, *, day=None, by=MANAGER_A):
        return self.store.add_observation(day=day or self.now.date(), drug=drug, demand_type=kind, count=count,
                                          channel="threads_manual", entered_by=by, at=self.now)


@pytest.fixture
def fx(tmp_path):
    f = Fx(tmp_path)
    yield f
    f.close()


def _labels(reply):
    return [label for row in (reply.inline_rows or []) for label, _ in row]


def _data(reply, label):
    for row in reply.inline_rows or []:
        for text, data in row:
            if text == label:
                return data
    raise AssertionError(f"нет кнопки {label!r}: {_labels(reply)}")


def _find(reply, prefix):
    for row in reply.inline_rows or []:
        for text, data in row:
            if text.startswith(prefix):
                return data
    raise AssertionError(f"нет кнопки {prefix!r}…: {_labels(reply)}")


# ---------------- доступ ----------------

def test_access_checked_on_every_entry(fx):
    assert fx.controller.handle_text(TITLE, chat_id=STRANGER, telegram_user_id=STRANGER).text == admin_texts.ACCESS_DENIED_TEXT
    for data in (cb.home(), cb.view(cb.VIEW_SUMMARY), cb.queue("x"), cb.card(1), cb.manual()):
        assert fx.cb(data, STRANGER).text == admin_texts.ACCESS_DENIED_TEXT
    fx.cb(cb.manual_count("mounjaro", "delivery"))
    state = fx.states.get(MANAGER_A)
    assert fx.controller.handle_state_input(state, "3", chat_id=MANAGER_A, telegram_user_id=STRANGER).text \
        == admin_texts.ACCESS_DENIED_TEXT
    assert fx.controller.handle_text("💊 Медицина | Тбилиси", chat_id=MANAGER_A, telegram_user_id=MANAGER_A) is None
    assert fx.controller.handle_callback(b"thr_h:medicine_tbilisi", chat_id=1, telegram_user_id=MANAGER_A) is None


def test_garbage_callbacks_are_stale_not_errors(fx):
    for raw in (b"pbr_", b"pbr_q:z:0", b"pbr_s:1:zz", b"pbr_o:mounjaro:xx", b"pbr_O:mounjaro:av:1:tm:0:nothex!",
                b"pbr_c:abc", "pbr_o:мунджаро".encode("utf-8")):
        reply = fx.cb(raw)
        assert reply is not None and "устарела" in reply.text, raw


def test_callbacks_roundtrip_and_fit_limit():
    picked = {"drug": "sedzharo", "kind": "availability", "count": 500, "channel": "threads_manual",
              "day": date(2026, 12, 26)}
    for data in (cb.home(), cb.view(cb.VIEW_EXCEL, "c"), cb.queue("m", 12), cb.card(123456), cb.take(123456),
                 cb.assign(123456, 9_999_999_999), cb.status(123456, st.DECLINED), cb.manual(picked),
                 cb.manual_save(picked, "deadbeef"), cb.manual_count("sedzharo", "price"), cb.manual_list(),
                 cb.manual_delete(99999)):
        assert len(data) <= 64 and cb.decode(data) is not None, data
    assert cb.decode(cb.manual_save(picked, "deadbeef")).picked == picked
    assert cb.decode(cb.assign(5, 77)).manager_id == 77


# ---------------- главный экран и меню админ-бота ----------------

def test_home_and_admin_bot_integration(tmp_path, fx):
    fx.request()
    fx.answer()
    db = tmp_path / "users.db"
    service = InviterAdminService(
        TelegramAccountRepository(db), InviteCampaignRepository(db), UserCampaignInviteRepository(db),
        InviterRuntimeStateRepository(db), db_path=db, trusted_admin_user_ids=frozenset(TRUSTED),
    )
    bot = AdminBotController(service, _NoAuth(), fx.states, sync_client_factory=lambda a: None,
                             pharmbridge=fx.controller)
    assert TITLE in bot.main_menu_extra_labels()
    home = asyncio.run(bot.handle_text(TITLE, chat_id=MANAGER_A, telegram_user_id=MANAGER_A))
    assert "🆕 1 новых" in home.text and "Ответов опроса сегодня: 1" in home.text
    assert "Продажа, оплата и доставка не включены" in home.text
    assert _labels(home) == ["📊 Спрос по источникам", "🏆 Рейтинг препаратов", "📈 Динамика", "📥 Очередь обращений",
                             "✍️ Ручное наблюдение", "📤 Выгрузить Excel", "📡 Источники данных", "⚙️ Настройки"]
    queue = bot.handle_pharmbridge_callback(cb.queue("n"), chat_id=MANAGER_A, telegram_user_id=MANAGER_A)
    assert "#1" in queue.text
    # Без раздела — меню и цепочка прежние.
    plain = AdminBotController(service, _NoAuth(), fx.states, sync_client_factory=lambda a: None)
    assert plain.main_menu_extra_labels() == []
    assert plain.handle_pharmbridge_callback(cb.home(), chat_id=1, telegram_user_id=MANAGER_A) is None


def test_default_config_keeps_admin_bot_unchanged():
    from reader.inviter_admin_bot import main as admin_main
    cfg = load_pharmbridge_config(admin_main.PHARMBRIDGE_CONFIG_PATH, root=PROJECT_ROOT)
    assert cfg.admin_panel_enabled is False and cfg.client_bot_enabled is False and cfg.test_mode is True
    controller, panel, closables = admin_main._build_pharmbridge_panel(None, lambda u: True, TRUSTED)
    assert (controller, panel, closables) == (None, None, [])


def test_managers_only_from_trusted(fx):
    assert [m.id for m in fx.panel.managers()] == [MANAGER_A, MANAGER_B]


# ---------------- сводка, рейтинг, динамика ----------------

def test_summary_keeps_sources_separate(fx):
    fx.answer("mounjaro", "delivery")
    fx.answer("mounjaro", "availability")
    fx.store.add_survey(city="other", drug=None, question=None, at=NOW)
    fx.request()
    fx.observe("keppra", "price", 4)
    text = fx.cb(cb.view(cb.VIEW_SUMMARY, "d")).text
    assert "🧵 Threads API · не подключён" in text
    assert "Ответов по Тбилиси: 2 (ещё «другой город»: 1)" in text
    assert "Заявок на связь с оператором: 1" in text
    assert "Наблюдений: 4 (записей 1, менеджеров 1)" in text
    assert "не суммируются" in text
    assert "@pharm_user1" not in text


def test_rating_orders_by_sources_then_total(fx):
    for _ in range(5):
        fx.answer("keppra", "price")                       # 5, но только в опросе
    fx.answer("mounjaro", "delivery")
    fx.observe("mounjaro", "purchase", 1)                  # 2, зато в двух источниках
    text = fx.cb(cb.view(cb.VIEW_RATING, "w")).text
    lines = [ln for ln in text.splitlines() if ln[:2] in ("1.", "2.")]
    assert lines == ["1. Мунджаро — 📝 1 · ✍️ 1", "2. Кеппра — 📝 5 · ✍️ 0"]
    assert "Threads API: не подключён — колонка не показывается" in text


def test_week_dynamics_compares_complete_days_only(fx):
    today = NOW.date()
    for offset, n in ((1, 3), (2, 1), (8, 2)):              # вчера 3, позавчера 1, 8 дней назад 2
        at = NOW - timedelta(days=offset)
        for _ in range(n):
            fx.answer(at=at)
    for _ in range(10):
        fx.answer()                                        # сегодня — не входит в сравнение
    text = fx.cb(cb.view(cb.VIEW_DYNAMICS, "w")).text
    assert f"{today:%d.%m}" in text and "(идёт)" in text
    assert "📝 Опрос в боте: 4 против 2 (+100%)" in text
    assert "Сегодняшний неполный день в сравнение не входит." in text
    day = fx.cb(cb.view(cb.VIEW_DYNAMICS, "d")).text
    assert "12–16   📝 10" in day and "📝 Опрос в боте: 3 против 1 (+200%)" in day
    month = fx.cb(cb.view(cb.VIEW_DYNAMICS, "m")).text
    assert "30 завершённых дней" in month and "📝 Опрос в боте: 6 против 0 (нов.)" in month


def test_manual_untimed_shown_in_day_view(fx):
    fx.observe("mounjaro", "delivery", 3)
    day = fx.cb(cb.view(cb.VIEW_DYNAMICS, "d")).text
    assert "Без времени (ручной ввод за день): ✍️ 3" in day


def test_custom_period_via_text(fx):
    fx.answer(at=NOW - timedelta(days=20))
    reply = fx.cb(cb.view(cb.VIEW_SUMMARY, "c"))
    assert reply.show_cancel_button
    state = fx.states.get(MANAGER_A)
    bad = fx.controller.handle_state_input(state, "завтра", chat_id=MANAGER_A, telegram_user_id=MANAGER_A)
    assert "Не понял даты" in bad.text
    future = fx.controller.handle_state_input(state, "01.12.2026-01.01.2027", chat_id=MANAGER_A,
                                              telegram_user_id=MANAGER_A)
    assert "в будущем" in future.text
    ok = fx.controller.handle_state_input(state, "01.12.2026-10.12.2026", chat_id=MANAGER_A,
                                          telegram_user_id=MANAGER_A)
    assert "01.12.2026–10.12.2026" in ok.text and "Ответов по Тбилиси: 1" in ok.text
    assert ok.text.count("10.12.2026") == 1          # даты своего периода не повторяются
    assert fx.states.get(MANAGER_A) is None


# ---------------- очередь и карточка ----------------

def test_queue_filters_pagination_and_no_contacts(fx):
    ids = [fx.request(contact=f"@pharm_user{i}x") for i in range(7)]
    fx.panel.take(ids[0], MANAGER_A)
    fx.panel.assign(ids[1], MANAGER_B, MANAGER_A)
    new = fx.cb(cb.queue("n"))
    assert "новые (5)" in new.text and "Страница 1 из 1" not in new.text
    assert all("@pharm_user" not in line for line in new.text.splitlines())
    active = fx.cb(cb.queue("a"))
    assert "активные (7)" in active.text and "Страница 1 из 2" in active.text and "▶️" in _labels(active)
    page2 = fx.cb(_data(active, "▶️"))
    assert "Страница 2 из 2" in page2.text and "◀️" in _labels(page2)
    mine = fx.cb(cb.queue("m"))
    assert "мои (1)" in mine.text and f"#{ids[0]}" in mine.text and f"#{ids[1]} " not in mine.text


def test_contact_visible_only_to_assignee(fx):
    cid = fx.request(contact="+995 555 12 34 56")
    card = fx.cb(cb.card(cid), MANAGER_A)
    assert "+995 555 12 34 56" not in card.text and "тел. ••56" in card.text
    assert "🙋 Взять себе" in _labels(card) and "👤 Назначить" in _labels(card)
    taken = fx.cb(cb.take(cid), MANAGER_A)
    assert "Обращение за вами" in taken.text and "Контакт: +995 555 12 34 56" in taken.text
    assert "🙋 Взять себе" not in _labels(taken)
    other = fx.cb(cb.card(cid), MANAGER_B)
    assert "+995 555 12 34 56" not in other.text and "виден только ответственному" in other.text


def test_assign_status_flow_and_erasure(fx):
    cid = fx.request()
    menu = fx.cb(cb.assign_menu(cid))
    assert _labels(menu) == ["Менеджер А", "Менеджер Б", "⬅️ К обращению"]
    card = fx.cb(_data(menu, "Менеджер Б"))
    assert "Ответственный — Менеджер Б" in card.text and "🔄 в работе" in card.text
    # Нельзя назначить того, кого нет среди доверенных менеджеров (подделанный callback).
    assert "устарела" in fx.cb(cb.assign(cid, STRANGER)).text
    answered = fx.cb(_data(card, "💬 Ответили"))
    assert "💬 ответили" in answered.text and "🗂 Закрыть" in _labels(answered)
    closed = fx.cb(_data(answered, "🗂 Закрыть"))
    assert "Контакт стёрт" in closed.text and "Контакт: стёрт" in closed.text
    assert fx.store.get_contact(cid).contact == ""
    assert "устарела" in fx.cb(cb.status(cid, st.IN_PROGRESS)).text   # из закрытой обратно нельзя
    history = closed.text.split("История:")[1]
    assert "создана клиентом" in history and "Менеджер А: ответственный — Менеджер Б" in history


def test_decline_and_delete_from_new(fx):
    a, b = fx.request(contact="@pharm_userA"), fx.request(contact="@pharm_userB")
    assert "✖ отклонена" in fx.cb(cb.status(a, st.DECLINED)).text
    assert "🗑 удалена по просьбе" in fx.cb(cb.status(b, st.DELETED)).text
    assert {fx.store.get_contact(a).contact, fx.store.get_contact(b).contact} == {""}


def test_withdrawn_by_client_shown_in_queue(fx):
    r = fx.survey.start(1, lang="ru")
    for label in ("▶️ Начать опрос", "Тбилиси", "Оземпик", "Наличие", "💬 Связаться с оператором",
                  "✅ Согласен, оставить контакт"):
        r = fx.survey.press(1, next(d for row in r.rows for t, d in row if t == label))
    r = fx.survey.text(1, "@pharm_user9")
    done = fx.survey.press(1, next(d for row in r.rows for t, d in row if t == "📨 Отправить"))
    fx.survey.press(1, done.rows[0][0][1])
    text = fx.cb(cb.queue("x")).text
    assert "↩️ отозвана клиентом" in text
    card = fx.cb(cb.card(done.contact_id))
    assert "Контакт: стёрт" in card.text and "клиент: ↩️ отозвана клиентом" in card.text
    assert "🙋 Взять себе" not in _labels(card)


def test_expired_contacts_purged_when_queue_opens(fx):
    cid = fx.request(at=NOW - timedelta(days=31))
    text = fx.cb(cb.queue("x")).text
    assert "⌛ срок хранения истёк" in text and fx.store.get_contact(cid).contact == ""


# ---------------- ручной ввод ----------------

def test_manual_entry_wizard_saves_once(fx):
    r = fx.cb(cb.manual())
    assert "без имён" in r.text and "Мунджаро" in _labels(r)
    r = fx.cb(_data(r, "Мунджаро"))
    r = fx.cb(_data(r, "Доставка"))
    r = fx.cb(_data(r, "3"))
    r = fx.cb(_data(r, "Threads вручную"))
    assert "Выбрано: Мунджаро · доставка · 3 · Threads вручную" in r.text
    r = fx.cb(_data(r, "Вчера"))
    assert "27.12.2026" in r.text
    save = _data(r, "💾 Сохранить")
    first = fx.cb(save)
    assert first.text.startswith("✅ Наблюдение #")
    again = fx.cb(save)
    assert "уже сохранено" in again.text
    obs = fx.store.observations(date(2026, 12, 27), date(2026, 12, 27))
    assert [(o.drug, o.demand_type, o.count, o.channel, o.entered_by) for o in obs] == \
        [("mounjaro", "delivery", 3, "threads_manual", MANAGER_A)]


def test_manual_save_after_midnight_keeps_confirmed_day(fx):
    fx.now = datetime(2026, 12, 28, 19, 59, tzinfo=timezone.utc)          # 23:59 Тбилиси
    r = fx.cb(cb.manual({"drug": "keppra", "kind": "price", "count": 2, "channel": "offline"}))
    r = fx.cb(_data(r, "Сегодня"))
    assert "28.12.2026" in r.text
    save = _data(r, "💾 Сохранить")
    fx.now = datetime(2026, 12, 28, 20, 1, tzinfo=timezone.utc)           # 00:01 следующего дня
    assert fx.cb(save).text.startswith("✅")
    assert [o.day for o in fx.store.observations(date(2026, 12, 1), date(2026, 12, 31))] == ["2026-12-28"]
    # Кнопка, выданная слишком давно (дата вне окна 7 дней), — устарела.
    fx.now = datetime(2027, 1, 10, 8, 0, tzinfo=timezone.utc)
    stale = fx.cb(cb.manual_save({"drug": "keppra", "kind": "price", "count": 1, "channel": "offline",
                                  "day": date(2026, 12, 28)}, "cafebabe"))
    assert "устарела" in stale.text


def test_manual_back_and_forged_drug(fx):
    r = fx.cb(cb.manual({"drug": "keppra", "kind": "price"}))
    back = fx.cb(_data(r, "⬅️ Назад"))
    assert "шаг 2 из 5" in back.text
    assert "устарела" in fx.cb(cb.manual({"drug": "aspirin"})).text
    assert "устарела" in fx.cb(cb.manual_save({"drug": "aspirin", "kind": "price", "count": 1,
                                               "channel": "offline", "day": date(2026, 12, 28)}, "deadbeef")).text
    assert fx.store.observations(date(2026, 1, 1), date(2027, 1, 1)) == []


def test_manual_custom_count(fx):
    r = fx.cb(cb.manual({"drug": "ozempic", "kind": "availability"}))
    ask = fx.cb(_data(r, "✏️ Другое число"))
    assert ask.show_cancel_button
    state = fx.states.get(MANAGER_A)
    assert "целое число" in fx.controller.handle_state_input(state, "много", chat_id=MANAGER_A,
                                                             telegram_user_id=MANAGER_A).text
    assert "целое число" in fx.controller.handle_state_input(state, "501", chat_id=MANAGER_A,
                                                             telegram_user_id=MANAGER_A).text
    nxt = fx.controller.handle_state_input(state, "17", chat_id=MANAGER_A, telegram_user_id=MANAGER_A)
    assert "шаг 4 из 5" in nxt.text and "Оземпик · наличие · 17" in nxt.text


def test_my_observations_and_delete_own_only(fx):
    mine = fx.observe(by=MANAGER_A)
    theirs = fx.observe(by=MANAGER_B)
    r = fx.cb(cb.manual_list())
    assert f"#{mine}" in r.text and f"#{theirs}" not in r.text
    assert "устарела" in fx.cb(cb.manual_delete(theirs)).text
    assert "удалена" in fx.cb(_data(r, f"🗑 #{mine}")).text
    assert len(fx.store.observations(date(2026, 1, 1), date(2027, 1, 1))) == 1


# ---------------- источники, настройки, Excel ----------------

def test_sources_and_settings(fx):
    fx.answer()
    fx.observe()
    src = fx.cb(cb.view(cb.VIEW_SOURCES)).text
    assert "🧵 Threads API: не подключён" in src and "ответов всего 1" in src and "записей за 7 дней 1" in src
    settings = fx.cb(cb.view(cb.VIEW_SETTINGS)).text
    assert "Менеджеры: Менеджер А, Менеджер Б" in settings and "Чужой" not in settings
    assert "Продажа, оплата и доставка: не реализованы" in settings and "черновик" in settings


def _xlsx_text(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        return "\n".join(z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".xml"))


def test_excel_has_sources_and_no_contacts(fx):
    fx.answer("mounjaro", "delivery", lang="ka")
    cid = fx.request(contact="@pharm_secret1")
    fx.panel.take(cid, MANAGER_A)
    fx.observe("keppra", "price", 4)
    reply = fx.cb(cb.view(cb.VIEW_EXCEL, "w"))
    name, content = reply.document
    assert name == "pharmbridge_20261222_20261228.xlsx" and "контактов в файле нет" in reply.text
    xml = _xlsx_text(content)
    for sheet in ("Сводка", "Рейтинг", "По дням", "Типы спроса", "Опрос", "Обращения", "Ручной ввод", "Источники"):
        assert f'name="{sheet}"' in xml
    assert "@pharm_secret1" not in xml and "pharm_secret" not in xml
    assert "Менеджер А" in xml and "Опрос в боте" in xml and "Ручной ввод" in xml


# ---------------- источник Threads ----------------

def _threads_fx(tmp_path, *, demo: bool):
    from reader.threads_monitor import coverage as cov
    from reader.threads_monitor.config import load_threads_config
    from reader.threads_monitor.storage import ThreadsRepository
    tcfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    tcfg = replace(tcfg, storage=replace(tcfg.storage, db_file=tmp_path / "threads.db"),
                   api=replace(tcfg.api, token=replace(tcfg.api.token, file=tmp_path / "token.json",
                                                       env_var="THREADS_TEST_UNSET")))
    repo = ThreadsRepository(tmp_path / "threads.db", timezone_name=tcfg.timezone)
    if demo:
        repo.set_state(cov.STATE_DEMO, "1")
    for products, kind in ((("Мунджаро",), "delivery"), (("Мунджаро", "Оземпик"), "availability"), ((), "price")):
        result = SimpleNamespace(category="DEMAND", demand_type=kind, relevance_score=90, geo="TBILISI_CONFIRMED",
                                 geo_confidence=90, language="ru", stage="rules", counted=True, products=products)
        repo.record_event("medicine_tbilisi", result, posted_at=NOW - timedelta(hours=1), query_key="q")
    repo.close()
    return Fx(tmp_path, threads_cfg=tcfg)


def test_threads_hidden_without_access(tmp_path):
    f = _threads_fx(tmp_path, demo=False)
    try:
        f.answer("mounjaro")
        text = f.cb(cb.view(cb.VIEW_SUMMARY, "d")).text
        assert "🧵 Threads API · ⛔" in text and "не показываются" in text
        assert "Запросов в публикациях" not in text and "Ответов по Тбилиси: 1" in text
        rating = f.cb(cb.view(cb.VIEW_RATING, "d")).text
        assert "🧵" not in rating.split("Колонки:")[1].splitlines()[0]
        xml = _xlsx_text(f.cb(cb.view(cb.VIEW_EXCEL, "d")).document[1])
        assert "Threads API" in xml
    finally:
        f.close()


def test_threads_shown_in_demo_as_separate_column(tmp_path):
    f = _threads_fx(tmp_path, demo=True)
    try:
        f.answer("mounjaro")
        text = f.cb(cb.view(cb.VIEW_SUMMARY, "d")).text
        assert "Запросов в публикациях: 3" in text and "Топ: Мунджаро 2 · Оземпик 1" in text
        rating = f.cb(cb.view(cb.VIEW_RATING, "d")).text
        assert "1. Мунджаро — 🧵 2 · 📝 1 · ✍️ 0" in rating and "Без названия препарата: 🧵 1" in rating
        week = f.cb(cb.view(cb.VIEW_DYNAMICS, "w")).text
        assert "🧵" in week
    finally:
        f.close()


# ---------------- уведомления ----------------

def test_notifier_sends_without_contact_and_once(fx):
    fx.request(contact="@pharm_old1")                       # было до первого запуска — не рассылается
    sent = []

    async def send(recipient, reply):
        sent.append((recipient, reply))

    notifier = PharmBridgeNotifier(fx.store, send, [MANAGER_A, MANAGER_B], title=TITLE, drug_name=fx.panel.drug_name,
                                   card_callback=cb.card, clock=lambda: fx.now)
    assert asyncio.run(notifier.check_once()) == 0 and sent == []
    cid = fx.request(contact="@pharm_new1", lang="ka")
    assert asyncio.run(notifier.check_once()) == 1
    assert [r for r, _ in sent] == [MANAGER_A, MANAGER_B]
    text = sent[0][1].text
    assert f"#{cid}" in text and "Оземпик" in text and "язык KA" in text and "@pharm" not in text
    assert sent[0][1].inline_rows == [[("📇 Открыть", cb.card(cid))]]
    restarted = PharmBridgeNotifier(fx.store, send, [MANAGER_A], title=TITLE, drug_name=fx.panel.drug_name,
                                    card_callback=cb.card, clock=lambda: fx.now)
    assert asyncio.run(restarted.check_once()) == 0


def test_notifier_survives_failed_recipient(fx):
    calls = []

    async def send(recipient, reply):
        calls.append(recipient)
        if recipient == MANAGER_A:
            raise RuntimeError("blocked")

    notifier = PharmBridgeNotifier(fx.store, send, [MANAGER_A, MANAGER_B], title=TITLE,
                                   drug_name=fx.panel.drug_name, card_callback=cb.card, clock=lambda: fx.now)
    asyncio.run(notifier.check_once())
    fx.request()
    assert asyncio.run(notifier.check_once()) == 1 and calls == [MANAGER_A, MANAGER_B]


def test_notifier_purges_expired_and_skips_withdrawn(fx):
    sent = []

    async def send(recipient, reply):
        sent.append(reply.text)

    notifier = PharmBridgeNotifier(fx.store, send, [MANAGER_A], title=TITLE, drug_name=fx.panel.drug_name,
                                   card_callback=cb.card, clock=lambda: fx.now)
    asyncio.run(notifier.check_once())                       # первый запуск: точка отсчёта
    old = fx.request(contact="@pharm_old2", at=fx.now - timedelta(days=31))
    gone = fx.request(contact="@pharm_gone")
    fx.store.set_status(gone, st.DECLINED, by=MANAGER_A, at=fx.now)
    fresh = fx.request(contact="@pharm_fresh")
    assert asyncio.run(notifier.check_once()) == 1
    assert len(sent) == 1 and f"#{fresh}" in sent[0]
    expired = fx.store.get_contact(old)
    assert expired.status == st.EXPIRED and expired.contact == ""     # стёрт без клиентского бота


# ---------------- клиентский бот ----------------

def test_bot_routes_commands_text_media_and_callbacks(fx):
    survey = fx.survey
    start = bot_handlers.route_message(survey, chat_id=5, text="/start", has_media=False, username="pharm_user5")
    assert [label for row in start.rows for label, _ in row][0] == "🇷🇺 Русский"
    assert bot_handlers.route_message(survey, chat_id=5, text="  ", has_media=False, username=None) is None
    media = bot_handlers.route_message(survey, chat_id=5, text="", has_media=True, username=None)
    assert "не принимаем" in media.text
    help_text = bot_handlers.route_message(survey, chat_id=6, text="/help", has_media=False, username=None).text
    assert "/start — пройти опрос" in help_text and "не принимаем оплату" in help_text
    reply = bot_handlers.route_callback(survey, chat_id=5, data=start.rows[0][2][1].encode("ascii"))
    assert reply.text.startswith("💊 PharmBridge")
    assert bot_handlers.route_callback(survey, chat_id=5, data=b"thr_x") is None
    assert bot_handlers.route_callback(survey, chat_id=5, data="fm:é".encode("utf-8")) is None
    cancel = bot_handlers.route_message(survey, chat_id=5, text="/cancel@PharmBridgeBot", has_media=False, username=None)
    assert cancel.finished and "Cancelled" in cancel.text
    buttons = bot_handlers.buttons_for(start)
    assert len(buttons) == 1 and len(buttons[0]) == 3


def test_bot_refuses_to_start_without_enable_or_token(fx):
    with pytest.raises(bot_main.StartupError, match="enabled: false"):
        bot_main.check_startup(fx.cfg, {})
    enabled = replace(fx.cfg, client_bot_enabled=True)
    with pytest.raises(bot_main.StartupError, match="PHARMBRIDGE_BOT_TOKEN"):
        bot_main.check_startup(enabled, {})
    with pytest.raises(bot_main.StartupError, match="TELEGRAM_API_ID"):
        bot_main.check_startup(enabled, {"PHARMBRIDGE_BOT_TOKEN": "x"})
    token, api_id, api_hash = bot_main.check_startup(
        enabled, {"PHARMBRIDGE_BOT_TOKEN": "x", "TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": "h"})
    assert (token, api_id, api_hash) == ("x", 123, "h")


def test_console_mode_refuses_production_db(fx):
    with pytest.raises(bot_main.StartupError, match="не в боевую"):
        bot_main.run_console(fx.cfg, fx.cfg.db_file)


def test_after_launch_test_answers_leave_statistics(tmp_path):
    cfg = load_pharmbridge_config(PROJECT_ROOT / "config" / "pharmbridge.yaml", root=PROJECT_ROOT)
    store = PharmBridgeStore(tmp_path / "fm.db")
    try:
        store.add_survey(city="tbilisi", drug="keppra", question="price", at=NOW, is_test=True)
        store.add_survey(city="tbilisi", drug="keppra", question="price", at=NOW, is_test=False)
        store.add_observation(day=NOW.date(), drug="keppra", demand_type="price", count=4, channel="offline",
                              entered_by=MANAGER_A, at=NOW, is_test=True)
        day = NOW.date()
        for test_mode, survey_n, manual_n in ((True, 2, 4), (False, 1, 0)):
            panel, closables = build_panel(replace(cfg, db_file=tmp_path / "fm.db", test_mode=test_mode),
                                           store=store, clock=lambda: NOW)
            data = panel._an.fetch_all(day, day)
            assert data[an.SURVEY].total == survey_n and data[an.MANUAL].total == manual_n, test_mode
            for c in closables:
                c.close()
    finally:
        store.close()
