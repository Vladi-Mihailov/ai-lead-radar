"""Раздел Threads-аналитики в inviter_admin_bot («💊 Медицина | Тбилиси»):
доступ, экраны, callback_data, «свой период», переключение сбора, новые
названия, заявки, отправка Excel, главное меню. Реальный Telethon не
используется; БД — временные."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.inviter.repository import (
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import InviterRuntimeStateRepository
from reader.inviter_admin_bot import conversation, handlers
from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot import threads_controller
from reader.inviter_admin_bot import texts
from reader.inviter_admin_bot.conversation import AdminBotController, BotReply
from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
from reader.inviter_admin_bot.keyboards import main_menu_keyboard
from reader.inviter_admin_bot.service import InviterAdminService
from reader.inviter_admin_bot.threads_controller import ThreadsController
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.factory import build_classifier
from reader.threads_monitor.panel import ThreadsPanelService
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost
from reader.threads_monitor.storage import ThreadsRepository
from reader.threads_monitor import texts as texts_mod

_TRUSTED = 111222333
_OTHER = 999888777
_CHAT = 111222333
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
TITLE = "💊 Медицина | Тбилиси"


class _NoAuth:
    async def cancel(self, chat_id):
        return None


class _Fixture:
    def __init__(self, tmp_path):
        self.cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
        db = tmp_path / "users.db"
        self.accounts = TelegramAccountRepository(db)
        self.campaigns = InviteCampaignRepository(db)
        self.invites = UserCampaignInviteRepository(db)
        self.runtime_state = InviterRuntimeStateRepository(db)
        self.states = AdminBotConversationStateRepository(":memory:")
        self.service = InviterAdminService(
            self.accounts, self.campaigns, self.invites, self.runtime_state,
            db_path=db, trusted_admin_user_ids=frozenset({_TRUSTED}),
        )
        self.repo = ThreadsRepository(tmp_path / "threads.db", timezone_name=self.cfg.timezone)
        # токен — во временной папке, не data/threads/token.json
        from dataclasses import replace
        token_cfg = replace(self.cfg.api.token, file=tmp_path / "token.json", env_var="THREADS_TEST_UNSET")
        # admin_panel по умолчанию выключен в YAML (деплой не меняет бота сам) —
        # в тестах раздела включаем явно.
        self.cfg = replace(self.cfg, api=replace(self.cfg.api, token=token_cfg), admin_panel_enabled=True)
        self.panel = ThreadsPanelService(self.cfg, self.repo, clock=lambda: NOW)
        self.threads = ThreadsController(self.panel, self.states, is_trusted=self.service.is_trusted)
        self.controller = AdminBotController(
            self.service, _NoAuth(), self.states, sync_client_factory=lambda a: None, threads=self.threads,
        )
        self.direction = self.cfg.direction("medicine_tbilisi")

    async def ingest(self, texts_and_ids):
        processor = DirectionProcessor(
            "medicine_tbilisi", build_classifier(self.cfg, self.direction), self.repo, b"salt",
        )
        posts = [ThreadsPost(id=i, text=t, timestamp=NOW - timedelta(minutes=5)) for i, t in texts_and_ids]
        await processor.process(posts, query_key="q", now=NOW)

    def grant_public_access(self, tmp_path, *, ok_checks=None):
        """Источник «публичный поиск подтверждён»: действующий токен, чужие
        публикации в выдаче, наблюдение с начала суток и выполненные проверки."""
        from reader.threads_monitor import coverage as cov
        from reader.threads_monitor.storage import format_time
        from reader.threads_monitor.token_store import TokenRecord, TokenStore
        TokenStore(tmp_path / "token.json").save(TokenRecord("TEST-TOKEN-000000000", NOW, NOW + timedelta(days=40)))
        self.repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_PUBLIC)
        self.repo.set_state(cov.STATE_PUBLIC_SEEN_AT, format_time(NOW - timedelta(hours=1)))
        self.repo.set_state(cov.STATE_OBSERVATION_START, format_time(NOW - timedelta(days=60)))
        self.repo.set_state(cov.STATE_LAST_SUCCESS, format_time(NOW - timedelta(minutes=10)))
        today = self.panel.period("today")
        for i in range(61):
            day = today.start - timedelta(days=60 - i)
            if ok_checks is None:  # выполнены все плановые проверки дня (сегодня — к NOW)
                n = cov.coverage(self.repo, day, day, per_day=self.panel._per_day, now=NOW).planned
            else:
                n = ok_checks
            self.repo.incr(day.isoformat(), "", cov.C_OK, n)

    def click(self, data, user=_TRUSTED):
        return self.controller.handle_threads_callback(data, chat_id=_CHAT, telegram_user_id=user)

    async def say(self, text, user=_TRUSTED):
        return await self.controller.handle_text(text, chat_id=_CHAT, telegram_user_id=user)

    def close(self):
        for r in (self.accounts, self.campaigns, self.invites, self.runtime_state, self.states, self.repo):
            r.close()


@pytest.fixture
def fx(tmp_path):
    f = _Fixture(tmp_path)
    yield f
    f.close()


def _buttons(reply):
    return [(label, data) for row in (reply.inline_rows or []) for label, data in row]


def _labels(reply):
    return [label for label, _ in _buttons(reply)]


def _data_for(reply, label):
    for text, data in _buttons(reply):
        if text == label or text.endswith(label):
            return data
    raise AssertionError(f"нет кнопки {label!r} среди {_labels(reply)}")


# ---------------- меню и доступ ----------------

def test_steps_duplicated_consistently():
    assert conversation.THREADS_STEPS == threads_controller.THREADS_STEPS


def test_menu_label_from_config(fx):
    assert fx.controller.main_menu_extra_labels() == [TITLE]


def test_admin_panel_enabled_in_committed_config(monkeypatch):
    """Решение владельца 29.12: раздел и демо включены в production-боте;
    рабочая очередь — нет (test_committed_config_has_owner_roles)."""
    from reader.inviter_admin_bot import main as bot_main
    from reader.threads_monitor import storage

    opened = []

    class _Repo:
        def __init__(self, path, **kwargs):
            opened.append(path)

    monkeypatch.setattr(storage, "ThreadsRepository", _Repo)   # БД проекта не создаётся и не меняется
    controller, repository = bot_main._build_threads_panel(None, lambda uid: True)
    assert controller is not None and isinstance(repository, _Repo)
    assert opened == [bot_main.PROJECT_ROOT / "data" / "threads_monitor.db"]
    assert controller.panel.cfg.admin_panel_demo is True and controller.panel.cfg.operator_queue.enabled is False


def test_settings_screen_does_not_write_token_file(fx, tmp_path, monkeypatch):
    monkeypatch.setenv("THREADS_TEST_UNSET", "ENV-TOKEN-1234567890")
    monkeypatch.setenv(fx.cfg.api.token.expires_at_env_var, "2027-02-01T00:00:00+00:00")
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_SETTINGS))
    assert "не настроен" in reply.text
    assert not (tmp_path / "token.json").exists()


def test_main_menu_keyboard_default_unchanged_and_extended():
    def labels(rows):
        return [getattr(b, "button", b).text for row in rows for b in row]

    default = labels(main_menu_keyboard())
    assert TITLE not in default and default[-1] == texts.HELP_LABEL
    extended = labels(main_menu_keyboard([TITLE]))
    assert extended[:-2] == default[:-1] and extended[-2] == TITLE and extended[-1] == texts.HELP_LABEL


async def test_section_button_opens_menu_with_all_items(fx):
    reply = await fx.say(TITLE)
    assert reply.text.startswith(TITLE)
    assert _labels(reply) == [
        "🔥 Новые обсуждения", "🙋 В работе", "✅ Обработанные", "📋 История",
        "📊 Статистика", "💊 Словарь препаратов", "👥 Операторы", "⚙️ Настройки",
    ]
    assert "Роль: администратор" in reply.text  # доверенный администратор бота вне списка операторов
    stats = fx.click(_data_for(reply, "📊 Статистика"))
    for label in ("📊 Спрос сегодня", "📈 Динамика спроса", "💊 Спрос по препаратам", "🚚 Спрос на доставку",
                  "📋 Подробная статистика", "📡 Источник данных", "🙋 Работа операторов", "📥 Входящие заявки",
                  "📤 Выгрузить Excel"):
        assert label in _labels(stats), label


async def test_untrusted_user_gets_access_denied_everywhere(fx):
    assert (await fx.say(TITLE, user=_OTHER)).text == texts.ACCESS_DENIED_TEXT
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS), user=_OTHER)
    assert reply.text == texts.ACCESS_DENIED_TEXT and reply.inline_rows is None
    assert fx.click(cb.toggle("medicine_tbilisi", False), user=_OTHER).text == texts.ACCESS_DENIED_TEXT
    assert fx.repo.direction_override("medicine_tbilisi") is None


def test_foreign_callbacks_are_ignored(fx):
    assert fx.click(b"dmc_list") is None
    assert fx.click(b"acc_open:1") is None


def test_disabled_or_unknown_direction_is_stale(fx):
    # insurance_georgia выключено в YAML — в админке его нет
    assert fx.click(cb.view("insurance_georgia", cb.VIEW_STATS)).text == threads_controller.STALE_TEXT
    assert fx.click(b"thr_v:medicine_tbilisi:zz:7d").text == threads_controller.STALE_TEXT


def test_all_callback_data_fit_telegram_limit():
    longest = "real_estate_tbilisi"
    for view in cb.VIEWS:
        for period in (*cb.PERIOD_KEYS, cb.PERIOD_CUSTOM):
            assert len(cb.view(longest, view, period)) <= 64
    assert len(cb.term(longest, "0123456789", True)) <= 64
    assert len(cb.intake(longest, 10**9, "del")) <= 64
    assert cb.decode(cb.view(longest, cb.VIEW_TREND, "90d")).period == "90d"


# ---------------- экраны ----------------

async def test_today_products_stats_show_aggregates_only(fx, tmp_path):
    fx.grant_public_access(tmp_path)
    secret = "Пишите @buyer_handle, ищу в Тбилиси Оземпик и Мунджаро, где есть?"
    await fx.ingest([("1", secret), ("2", "Сколько стоит Оземпик в Тбилиси?"), ("3", "Продаю Оземпик, Тбилиси, пишите в лс")])
    today = fx.click(cb.view("medicine_tbilisi", cb.VIEW_TODAY))
    assert "Всего запросов — 2" in today.text
    products = fx.click(cb.view("medicine_tbilisi", cb.VIEW_PRODUCTS, "today"))
    assert "Оземпик — 2" in products.text and "Мунджаро — 1" in products.text
    stats = fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS, "7d"))
    assert "Реклама продавцов — 1" in stats.text
    for reply in (today, products, stats):
        assert "@buyer_handle" not in reply.text and "где есть" not in reply.text
        assert "🟢 публичный поиск подтверждён" in reply.text


async def test_market_screens_blocked_without_confirmed_access(fx):
    """Нет токена / права не подтверждены — статистики рынка нет, есть статус."""
    await fx.ingest([("2", "Сколько стоит Оземпик в Тбилиси?")])
    for view in (cb.VIEW_TODAY, cb.VIEW_PRODUCTS, cb.VIEW_STATS, cb.VIEW_TREND, cb.VIEW_DELIVERY):
        reply = fx.click(cb.view("medicine_tbilisi", view, "7d"))
        assert "⛔ нет доступа" in reply.text, view
        assert "Оземпик" not in reply.text and "Всего запросов" not in reply.text, view


async def test_token_alone_does_not_unlock_market(fx, tmp_path):
    """HTTP 200 и токен ничего не доказывают: без чужих публикаций в выдаче
    права неизвестны, а при выдаче только своих — «только свои посты»."""
    from reader.threads_monitor import coverage as cov
    from reader.threads_monitor.token_store import TokenRecord, TokenStore
    TokenStore(tmp_path / "token.json").save(TokenRecord("TEST-TOKEN-000000000", NOW, NOW + timedelta(days=40)))
    await fx.ingest([("2", "Сколько стоит Оземпик в Тбилиси?")])
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_TODAY))
    assert "⛔ нет доступа" in reply.text and "Оземпик" not in reply.text
    fx.repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_OWN)
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_TODAY))
    assert "🟡 только свои посты" in reply.text and "Всего запросов" not in reply.text


async def test_partial_coverage_marks_numbers_and_hides_dynamics(fx, tmp_path):
    fx.grant_public_access(tmp_path, ok_checks=1)
    await fx.ingest([("2", "Сколько стоит Оземпик в Тбилиси?")])
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS, "7d"))
    assert "🟠 частичные данные" in reply.text
    assert "Релевантных запросов (Тбилиси) — 1" in reply.text
    assert texts_mod.NOT_COMPARABLE in reply.text
    assert "Релевантных запросов (Тбилиси) — 1 (" not in reply.text


def test_source_screen_shows_status_without_secrets(fx, tmp_path):
    fx.grant_public_access(tmp_path)
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_SOURCE))
    assert "📡" in reply.text and "🟢 публичный поиск подтверждён" in reply.text
    assert "TEST-TOKEN" not in reply.text and "0000" not in reply.text
    assert "🔄 Обновить" in _labels(reply)


def test_source_screen_no_access_by_default(fx):
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_SOURCE))
    assert "⛔ нет доступа" in reply.text


def test_period_buttons_mark_current_and_switch(fx):
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_TREND))
    assert "• 30 дн" in _labels(reply)
    reply = fx.click(_data_for(reply, "7 дн"))
    assert "• 7 дн" in _labels(reply) and "7 дней" in reply.text


def _sheet_names(content):
    import io
    import re
    import zipfile
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        return re.findall(r'<sheet name="([^"]+)"', z.read("xl/workbook.xml").decode("utf-8"))


def test_excel_reply_carries_xlsx_document(fx, tmp_path):
    fx.grant_public_access(tmp_path)
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_EXCEL, "30d"))
    filename, content = reply.document
    assert filename.startswith("threads_medicine_tbilisi_") and filename.endswith(".xlsx")
    assert content[:2] == b"PK"
    names = _sheet_names(content)
    assert "Источник" in names and len(names) > 1


def test_excel_without_access_has_only_source_sheet(fx):
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_EXCEL, "30d"))
    _, content = reply.document
    assert _sheet_names(content) == ["Источник"]


async def test_custom_period_flow(fx):
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS, cb.PERIOD_CUSTOM))
    assert reply.show_cancel_button
    bad = await fx.say("вчера")
    assert "Не понял" in bad.text
    future = await fx.say("01.12.2026-31.12.2027")
    assert "в будущем" in future.text
    ok = await fx.say("01.12.2026-15.12.2026")
    assert "01.12.2026–15.12.2026" in ok.text and "📋 Статистика" in ok.text
    assert fx.states.get(_CHAT) is None


async def test_cancel_leaves_custom_period_step(fx):
    fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS, cb.PERIOD_CUSTOM))
    reply = await fx.say(texts.CANCEL_BUTTON_LABEL)
    assert reply.show_main_menu and fx.states.get(_CHAT) is None


def test_settings_toggle_writes_override_and_hides_token(fx, tmp_path):
    from reader.threads_monitor.token_store import TokenRecord, TokenStore
    TokenStore(tmp_path / "token.json").save(TokenRecord("SECRET-TOKEN-123456789", NOW, NOW + timedelta(days=40)))
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_SETTINGS))
    assert "🟢 включено" in reply.text and "действует ещё 40 дн." in reply.text
    assert "SECRET" not in reply.text and "6789" not in reply.text
    reply = fx.click(_data_for(reply, "⚪ Выключить сбор"))
    assert fx.repo.direction_override("medicine_tbilisi") is False
    assert "⚪ выключено" in reply.text and "🟢 Включить сбор" in _labels(reply)


def test_settings_shows_stop_reason(fx):
    fx.repo.set_state("collector_stop_reason", "token_invalid")
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_SETTINGS))
    assert "токен недействителен" in reply.text


async def test_new_terms_approve_and_reject(fx):
    def add(*terms):
        fx.repo.add_unknown_terms("medicine_tbilisi", [(f"k-{t}", t) for t in terms], "2026-12-20", reveal_at=2)

    add("трулисити")
    add("трулисити", "креон")
    add("креон")
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_NEW_TERMS))
    assert "трулисити — 2 публ." in reply.text
    reply = fx.click(_data_for(reply, "✅ трулисити"))
    assert "Отмечено для добавления" in reply.text
    assert fx.repo.unknown_terms("medicine_tbilisi", min_occurrences=1, status="approved")[0].term == "трулисити"
    stale = fx.click(cb.term("medicine_tbilisi", "0000000000", False))
    assert threads_controller.STALE_TEXT in stale.text


def test_intake_status_and_delete(fx):
    intake_id = fx.repo.add_intake(
        direction="medicine_tbilisi", request_text="Оземпик 1 мг", city="Тбилиси", contact="@client",
        consent_version="v", at=NOW, retention_days=90,
    )
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_INTAKE))
    assert f"#{intake_id}" in reply.text
    reply = fx.click(cb.intake("medicine_tbilisi", intake_id, "d"))
    assert "обработана" in reply.text
    assert fx.repo.list_intake("medicine_tbilisi")[0].status == "done"
    fx.click(cb.intake("medicine_tbilisi", intake_id, "del"))
    assert fx.repo.count_intake("medicine_tbilisi") == 0
    assert threads_controller.STALE_TEXT in fx.click(cb.intake("medicine_tbilisi", intake_id, "d")).text


def test_db_error_does_not_crash_bot(fx):
    fx.repo.close()
    reply = fx.click(cb.view("medicine_tbilisi", cb.VIEW_STATS))
    assert reply.text == threads_controller.ERROR_TEXT
    fx.repo = ThreadsRepository(":memory:")  # для close() в фикстуре


# ---------------- без раздела поведение прежнее ----------------

async def test_controller_without_threads_unchanged(fx):
    plain = AdminBotController(fx.service, _NoAuth(), fx.states, sync_client_factory=lambda a: None)
    assert plain.handle_threads_callback(cb.home("medicine_tbilisi"), chat_id=_CHAT, telegram_user_id=_TRUSTED) is None
    assert plain.main_menu_extra_labels() == []
    reply = await plain.handle_text(TITLE, chat_id=_CHAT, telegram_user_id=_TRUSTED)
    assert reply.text == texts.MAIN_MENU_TEXT


def test_build_threads_panel_without_config(tmp_path, monkeypatch):
    from reader.inviter_admin_bot import main as bot_main
    monkeypatch.setattr(bot_main, "THREADS_CONFIG_PATH", tmp_path / "missing.yaml")
    assert bot_main._build_threads_panel(None, lambda uid: True) == (None, None)


def test_build_threads_panel_with_broken_config(tmp_path, monkeypatch):
    from reader.inviter_admin_bot import main as bot_main
    broken = tmp_path / "threads.yaml"
    broken.write_text("version: 1\napi: [", encoding="utf-8")
    monkeypatch.setattr(bot_main, "THREADS_CONFIG_PATH", broken)
    assert bot_main._build_threads_panel(None, lambda uid: True) == (None, None)


# ---------------- handlers: отправка файла ----------------

class _FakeEvent:
    def __init__(self):
        self.calls = []

    async def respond(self, text, *, buttons=None, file=None, force_document=False):
        self.calls.append({"kind": "respond", "text": text, "buttons": buttons, "file": file, "force": force_document})

    async def edit(self, text, *, buttons=None):
        self.calls.append({"kind": "edit", "text": text, "buttons": buttons})


async def test_send_reply_sends_document_as_new_message():
    reply = BotReply(text="📤 Выгрузка", inline_rows=[[("⬅️ Назад", b"thr_h:medicine_tbilisi")]],
                     document=("report.xlsx", b"PK\x03\x04data"))
    event = _FakeEvent()
    await handlers._send_reply(event, reply, prefer_edit=True)
    assert len(event.calls) == 1 and event.calls[0]["kind"] == "respond"
    assert event.calls[0]["file"].name == "report.xlsx" and event.calls[0]["force"] is True
    assert event.calls[0]["file"].getvalue() == b"PK\x03\x04data"


async def test_main_menu_includes_section_after_register(fx, monkeypatch):
    monkeypatch.setattr(handlers, "_MAIN_MENU_EXTRA", (TITLE,))
    event = _FakeEvent()
    await handlers._send_reply(event, BotReply(text=texts.MAIN_MENU_TEXT, show_main_menu=True))
    labels = [getattr(b, "button", b).text for row in event.calls[0]["buttons"] for b in row]
    assert TITLE in labels
