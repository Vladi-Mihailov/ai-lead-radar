"""
Тесты ConversationController — /start, главное меню, полный Add Car flow и
"Мои авто" @GEShtrafbot (reader/public_bot/conversation.py). Repository —
настоящие (SQLite/tmp_path), FineProvider — фейковый. Ничего не знает про
реальный Telethon — вызывает controller напрямую с уже "извлечёнными"
значениями (тот же приём, что и CommandContext в tests/test_fine_command.py).
"""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from telethon.errors import UsernameNotOccupiedError  # noqa: E402
from telethon.tl.types import User as TelethonUser  # noqa: E402

from reader.fines.check_service import FineCheckService  # noqa: E402
from reader.fines.detected_fine_repository import DetectedFineRepository  # noqa: E402
from reader.fines.models import UNLIMITED_END_DATE, ParsedFineRecord  # noqa: E402
from reader.fines.provider import FineProvider, PoliceGeUnavailableError  # noqa: E402
from reader.fines.task_repository import FineMonitoringTaskRepository  # noqa: E402
from reader.plate_display import format_plate_for_telegram  # noqa: E402
from reader.public_bot import texts  # noqa: E402
from reader.public_bot.conversation import (  # noqa: E402
    STEP_AWAITING_CAR_NUMBER,
    STEP_AWAITING_CLIENT_DECISION,
    STEP_AWAITING_ADD_CONFIRM,
    STEP_AWAITING_OWNER_USERNAME,
    STEP_AWAITING_TRUSTED_CHECK_NOW_CAR_NUMBER,
    ConversationController,
)
from reader.public_bot.conversation_state_repository import BotConversationStateRepository  # noqa: E402
from reader.public_bot.keyboards import (  # noqa: E402
    decode_trusted_task_continue_callback,
    decode_trusted_task_open_callback,
    encode_trusted_task_open_callback,
    trusted_tasks_page_keyboard,
)
from reader.public_bot.known_users_repository import BotKnownUsersRepository  # noqa: E402
from reader.public_bot.statistics_service import BotStatisticsService  # noqa: E402
from reader.public_bot.subscription_repository import FineSubscriptionRepository  # noqa: E402
from reader.public_bot.subscription_service import SubscriptionService  # noqa: E402
from reader.users.models import TelegramUserInfo  # noqa: E402
from reader.users.repository import UserRepository  # noqa: E402

_TBILISI = ZoneInfo("Asia/Tbilisi")
_TRUSTED_ID = 5712994689
_TRUSTED_CHAT_ID = 5712994689


class _FakeProvider(FineProvider):
    def __init__(self, records_by_car=None, error: Exception | None = None):
        self._records_by_car = records_by_car or {}
        self._error = error

    async def search_by_plate(self, plate: str):
        if self._error is not None:
            raise self._error
        return self._records_by_car.get(plate, [])


class _FakeTelegramClient:
    def __init__(self, *, entities=None):
        self._entities = {k.lower(): v for k, v in (entities or {}).items()}
        self.get_entity_calls: list[str] = []

    async def get_entity(self, entity):
        username = str(entity).lstrip("@").lower()
        self.get_entity_calls.append(username)
        if username in self._entities:
            return self._entities[username]
        raise UsernameNotOccupiedError(request=None)


def _telethon_user(user_id: int, username: str) -> TelethonUser:
    return TelethonUser(
        id=user_id, is_self=False, contact=False, mutual_contact=False, deleted=False,
        bot=False, bot_chat_history=False, bot_nochats=False, verified=False, restricted=False,
        min=False, bot_inline_geo=False, support=False, scam=False, apply_min_photo=False,
        fake=False, bot_attach_menu=False, premium=False, attach_menu_enabled=False,
        bot_can_edit=False, close_friend=False, stories_hidden=False, stories_unavailable=False,
        access_hash=999,
        first_name="Real", last_name="Owner", username=username, phone=None, photo=None,
        status=None, bot_info_version=None, restriction_reason=None, bot_inline_placeholder=None,
        lang_code=None,
    )


def _record(car_number="M295YB196", fingerprint="fp-1") -> ParsedFineRecord:
    return ParsedFineRecord(
        car_number=car_number, external_fine_id="AB123456",
        penalty_date=date(2026, 8, 6), due_date=date(2026, 8, 20),
        delivered_status="Не вручено", fingerprint=fingerprint,
        raw_data={"protocolNo": "AB123456"},
    )


def _today() -> date:
    return datetime.now(timezone.utc).astimezone(_TBILISI).date()


class _Fixture:
    def __init__(
        self, tmp_path, records_by_car=None,
        trusted_operator_user_ids=frozenset(), owner_resolver_client=None,
        provider_error=None,
    ):
        self.db_path = tmp_path / "users.db"
        self.task_repository = FineMonitoringTaskRepository(self.db_path)
        self.detected_fine_repository = DetectedFineRepository(self.db_path)
        self.subscription_repository = FineSubscriptionRepository(self.db_path)
        self.user_repository = UserRepository(self.db_path)
        self.conversation_state_repository = BotConversationStateRepository(self.db_path)
        self.known_users_repository = BotKnownUsersRepository(self.db_path)
        # Пауза перед подтверждающим запросом (false-zero guard и разовая
        # проверка без сохранения) — без реального ожидания 5 с.
        self.sleep_calls: list[float] = []
        self.check_service = FineCheckService(
            _FakeProvider(records_by_car, error=provider_error),
            self.task_repository, self.detected_fine_repository,
            sleep=self._record_sleep,
        )
        self.service = SubscriptionService(
            self.task_repository, self.subscription_repository,
            self.user_repository, self.check_service,
            owner_resolver_client=owner_resolver_client,
        )
        self.statistics_service = BotStatisticsService(
            self.known_users_repository, self.subscription_repository, self.detected_fine_repository,
        )
        self.controller = ConversationController(
            self.conversation_state_repository, self.service, self.statistics_service,
            self.known_users_repository, tz=_TBILISI,
            trusted_operator_user_ids=frozenset(trusted_operator_user_ids),
        )

    async def _record_sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)

    def close(self):
        self.task_repository.close()
        self.detected_fine_repository.close()
        self.subscription_repository.close()
        self.user_repository.close()
        self.conversation_state_repository.close()
        self.known_users_repository.close()


@pytest.fixture
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


@pytest.fixture
def trusted_fx(tmp_path):
    fixture = _Fixture(tmp_path, trusted_operator_user_ids={_TRUSTED_ID})
    yield fixture
    fixture.close()


# ---- /start / главное меню ----


async def test_start_shows_main_menu_and_clears_state(fx):
    """Invokes the ACTUAL /start handler path (ConversationController.
    handle_text -> _handle_start_command -> start()), not a bare text
    constant in isolation -- asserts the produced message contains BOTH
    the title and the explanation (see also test_protocol_support.py::
    test_georgia_main_menu_exit_shows_full_start_greeting for the OTHER,
    independent /start path through handle_private_support())."""
    fx.conversation_state_repository.set(chat_id=1, telegram_user_id=1, step=STEP_AWAITING_CAR_NUMBER)

    reply = await fx.controller.handle_text("/start", chat_id=1, telegram_user_id=1, username=None)

    assert texts.MAIN_MENU_TEXT in reply.text
    assert texts.START_WELCOME_EXPLANATION_TEXT in reply.text
    assert reply.text == texts.START_GREETING_TEXT
    assert reply.show_main_menu is True
    assert fx.conversation_state_repository.get(1) is None


def test_start_welcome_explanation_exact_wording():
    assert texts.START_WELCOME_EXPLANATION_TEXT == (
        "🚗 Добавьте номер авто — я проверю неоплаченные штрафы, которые уже есть, "
        "и сообщу о новых, как только они появятся.\n\n"
        "Просто отправьте номер авто сообщением."
    )


async def test_other_main_menu_returns_do_not_repeat_start_explanation(fx):
    """Only the genuine /start command shows the welcome explanation --
    see texts.START_WELCOME_EXPLANATION_TEXT's own docstring: repeating it
    on every other "back to main menu" path (cancel/error/STOP_LABEL
    fallback/etc.) would be noisy, not what was asked."""
    reply = await fx.controller.handle_text(texts.STOP_LABEL, chat_id=1, telegram_user_id=1, username=None)
    assert reply.text == texts.MAIN_MENU_TEXT
    assert texts.START_WELCOME_EXPLANATION_TEXT not in reply.text


async def test_my_cars_button_with_no_subscriptions(fx):
    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None)

    assert reply.text == texts.NO_CARS_TEXT


async def test_check_now_with_no_cars_shows_empty_message(fx):
    reply = await fx.controller.handle_text(texts.CHECK_NOW_LABEL, chat_id=1, telegram_user_id=1, username=None)
    assert reply.text == texts.NO_ACTIONABLE_CARS_TEXT


async def test_stop_label_for_ordinary_user_is_safe_fallback(fx):
    """Старая кнопка "⛔ Остановить мониторинг" убрана из главного меню
    ОБЫЧНОГО пользователя (см. design report п.8, car-centric ON/OFF её
    заменяет) — текст, отправленный вручную (например, из старого чата),
    получает безопасный отказ (главное меню), а не picker/ошибку."""
    reply = await fx.controller.handle_text(texts.STOP_LABEL, chat_id=1, telegram_user_id=1, username=None)
    assert reply.text == texts.MAIN_MENU_TEXT
    assert reply.show_main_menu is True


# ---- Add Car: username уже известен Telegram'у ----


async def test_add_car_with_known_username_skips_username_step(fx):
    reply = await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    assert reply.text == texts.CAR_NUMBER_PROMPT

    reply = await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")

    # Срок больше не выбирается (см. задачу "убрать выбор срока
    # мониторинга") — номер ведёт сразу к подтверждению.
    assert reply.add_car_confirm_plate == "M295YB196"
    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")

    state = fx.conversation_state_repository.get(1)
    assert state.step == STEP_AWAITING_ADD_CONFIRM
    assert state.payload == {"car_number": "M295YB196", "username": "alice"}


async def test_add_car_accepts_cyrillic_plate_and_normalizes_to_latin(fx):
    """См. design report "исправить Georgian bot: госномер кириллицей не
    проходит validation" — О687КЕ761 (реальный пример из задачи)
    нормализуется в O687KE761 ДО валидации формата, тем же способом, что и
    в reader/turkey_bot/validation.py::normalize_plate."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")

    reply = await fx.controller.handle_text("О687КЕ761", chat_id=1, telegram_user_id=1, username="alice")

    assert reply.add_car_confirm_plate == "O687KE761"
    state = fx.conversation_state_repository.get(1)
    assert state.payload == {"car_number": "O687KE761", "username": "alice"}


async def test_add_car_rejects_overlong_plate_and_stays_on_same_step(fx):
    """normalize_car_number() длину не ограничивает, а номер едет в
    callback_data кнопок подтверждения (у Telegram лимит 64 байта) —
    слишком длинный ввод получает понятную ошибку вместо падения экрана."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username=None)

    reply = await fx.controller.handle_text("A1" * 30, chat_id=1, telegram_user_id=1, username=None)

    assert reply.text.startswith(texts.CAR_NUMBER_TOO_LONG_TEXT)
    assert reply.add_car_confirm_plate is None
    assert fx.conversation_state_repository.get(1).step == STEP_AWAITING_CAR_NUMBER


async def test_add_car_invalid_car_number_stays_on_same_step(fx):
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")

    reply = await fx.controller.handle_text("!!!", chat_id=1, telegram_user_id=1, username="alice")

    assert "❌" in reply.text
    state = fx.conversation_state_repository.get(1)
    assert state.step == STEP_AWAITING_CAR_NUMBER  # диалог не сброшен, можно ввести заново


# ---- "Improve the /start UX... Allow direct plate input after /start" --
# typing a plate from the home/start state (NO "➕ Добавить авто" press
# first) must behave IDENTICALLY to the button-first flow above — same
# _handle_car_number_input(), no second implementation. ----


async def test_direct_plate_input_from_home_state_starts_add_car_flow(fx):
    """No state at all for this chat_id/user (fresh fx, never pressed
    "➕ Добавить авто") -- sending a plate-shaped message directly must
    reach the SAME outcome as test_add_car_with_known_username_skips_
    username_step above."""
    reply = await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")

    assert reply.add_car_confirm_plate == "M295YB196"
    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")
    state = fx.conversation_state_repository.get(1)
    assert state.step == STEP_AWAITING_ADD_CONFIRM
    assert state.payload == {"car_number": "M295YB196", "username": "alice"}


async def test_direct_plate_input_reuses_cyrillic_normalization(fx):
    """Same normalize_car_number() call as the button-first flow (see
    test_add_car_accepts_cyrillic_plate_and_normalizes_to_latin) -- no
    second, independent plate-processing implementation."""
    reply = await fx.controller.handle_text("О687КЕ761", chat_id=1, telegram_user_id=1, username="alice")

    assert reply.add_car_confirm_plate == "O687KE761"
    state = fx.conversation_state_repository.get(1)
    assert state.payload == {"car_number": "O687KE761", "username": "alice"}


async def test_direct_plate_input_completes_full_add_car_flow(fx):
    """End to end: home state -> type a plate -> confirm ->
    subscription actually created, exactly like the button-first flow."""
    reply = await fx.controller.handle_text("M295YB196", chat_id=5, telegram_user_id=5, username="bob")
    assert reply.add_car_confirm_plate == "M295YB196"

    confirm_reply = await fx.controller.handle_add_car_confirm(
        chat_id=5, telegram_user_id=5, first_name=None, last_name=None,
    )

    assert confirm_reply is not None
    assert "M295YB196" in confirm_reply.text.replace("*", "")  # bold-markup asterisks stripped
    [subscription] = fx.subscription_repository.list_by_user(5)
    assert subscription.car_number == "M295YB196"


async def test_start_command_from_home_state_is_not_treated_as_plate(fx):
    reply = await fx.controller.handle_text("/start", chat_id=1, telegram_user_id=1, username=None)
    assert reply.text == texts.START_GREETING_TEXT
    assert fx.conversation_state_repository.get(1) is None  # no add-car flow was started


@pytest.mark.parametrize("label", [
    texts.MY_CARS_LABEL, texts.CHECK_NOW_LABEL, texts.HELP_LABEL, texts.TURKEY_BOT_LINK_LABEL, texts.OSAGO_LABEL,
])
async def test_menu_labels_from_home_state_are_not_treated_as_plates(fx, label):
    """Menu button labels never contain a digit, so they can never match
    looks_like_car_number() -- but _handle_menu_label() is also checked
    strictly BEFORE the new direct-input branch, so this holds even if a
    label's wording ever changed to include one."""
    reply = await fx.controller.handle_text(label, chat_id=1, telegram_user_id=1, username="alice")
    assert fx.conversation_state_repository.get(1) is None or fx.conversation_state_repository.get(1).step not in (
        STEP_AWAITING_ADD_CONFIRM, STEP_AWAITING_CLIENT_DECISION,
    )


@pytest.mark.parametrize("text", [
    "привет", "спасибо", "как дела?", "куплю гараж за 100000", "hello", "ok", "да", "нет",
])
async def test_ordinary_text_from_home_state_is_not_treated_as_plate(fx, text):
    reply = await fx.controller.handle_text(text, chat_id=1, telegram_user_id=1, username="alice")
    assert reply.text == texts.MAIN_MENU_TEXT
    assert reply.show_main_menu is True
    assert fx.conversation_state_repository.get(1) is None


async def test_plate_like_text_during_another_active_flow_is_not_hijacked(fx):
    """A plate-shaped message sent while the user is mid-flow on a
    DIFFERENT step (here: STEP_AWAITING_OWNER_USERNAME, trusted delegated
    flow) must be handled by THAT step's own handler
    (_handle_owner_username_input()), not re-routed into a fresh add-car
    attempt -- the new direct-input branch only fires when state is None
    (see handle_text()). "M295YB196" is deliberately used as BOTH the
    pre-existing car_number in state AND the message sent, so the two
    possible handlers are distinguishable by their OTHER effect on the
    payload: _handle_owner_username_input() keeps car_number unchanged and
    adds a NEW "owner_username" key; _handle_car_number_input() (what
    would run if this were wrongly hijacked) would instead overwrite
    car_number itself and never add "owner_username" at all."""
    fx.conversation_state_repository.set(
        chat_id=1, telegram_user_id=_TRUSTED_ID, step=STEP_AWAITING_OWNER_USERNAME,
        payload={"car_number": "E911EE95"},
    )

    reply = await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=_TRUSTED_ID, username=None)

    assert reply.add_car_confirm_plate == "E911EE95"  # both handlers would reach this same next step
    state = fx.conversation_state_repository.get(1)
    assert state is not None and state.step == STEP_AWAITING_ADD_CONFIRM
    assert state.payload == {"car_number": "E911EE95", "owner_username": "M295YB196"}


# ---- Add Car: self-service — username больше НИКОГДА не запрашивается
# вручную (см. задачу "Georgia должен работать с Telegram identity так же,
# как Turkey") ----


async def test_add_car_without_username_skips_prompt_straight_to_confirm(fx):
    """2. self-service user БЕЗ username: номер авто → сразу подтверждение,
    никакого username prompt — username=None штатно сохраняется в payload,
    а не считается ошибкой/поводом что-то запросить."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=2, telegram_user_id=2, username=None)

    reply = await fx.controller.handle_text("M295YB196", chat_id=2, telegram_user_id=2, username=None)

    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")
    assert reply.add_car_confirm_plate == "M295YB196"
    state = fx.conversation_state_repository.get(2)
    assert state.step == STEP_AWAITING_ADD_CONFIRM
    assert state.payload == {"car_number": "M295YB196", "username": None}


async def test_add_car_without_username_completes_subscription_successfully(fx):
    """3. Отсутствие username не мешает subscription creation/monitoring/
    telegram_user_id binding — после подтверждения подписка создаётся,
    привязка идёт по numeric telegram_user_id как обычно."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=2, telegram_user_id=2, username=None)
    await fx.controller.handle_text("M295YB196", chat_id=2, telegram_user_id=2, username=None)

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=2, telegram_user_id=2, first_name=None, last_name=None,
    )

    assert reply is not None
    assert "✅ Автомобиль добавлен" in reply.text
    [subscription] = fx.subscription_repository.list_by_user(2)
    assert subscription.telegram_user_id == 2
    assert subscription.telegram_username is None
    assert fx.conversation_state_repository.get(2) is None  # диалог завершён


async def test_add_car_when_circuit_open_shows_normal_message_and_alerts_manager(tmp_path):
    """IMPORTANT PRODUCT DECISION — CHANGE PREVIOUS REQUIREMENT (см. задачу
    "back off when police.ge is unavailable" + "no disclaimer in emergency
    mode"): circuit breaker открыт во время Add Car — подписка всё равно
    создаётся успешно, клиент видит ОБЫЧНЫЙ текст успеха (никаких
    "police.ge"/"недоступен"/disclaimer, см. check_service.py::
    check_task_or_read_cached) — единственная компенсация: BotReply.
    manager_alert_text (см. задачу "NEW USER EMERGENCY WORKFLOW"),
    которое handlers.py (не этот тест) отправит менеджеру отдельно."""
    fixture = _Fixture(tmp_path, provider_error=PoliceGeUnavailableError("circuit open"))
    try:
        await fixture.controller.handle_text(
            texts.ADD_CAR_LABEL, chat_id=2, telegram_user_id=2, username=None,
        )
        await fixture.controller.handle_text(
            "M295YB196", chat_id=2, telegram_user_id=2, username=None,
        )

        reply = await fixture.controller.handle_add_car_confirm(
            chat_id=2, telegram_user_id=2, first_name=None, last_name=None,
        )

        assert reply is not None
        assert "✅ Автомобиль добавлен" in reply.text
        assert "штрафов нет" in reply.text
        for banned in ("police.ge", "недоступн", "Первичная проверка", "cached", "emergency"):
            assert banned not in reply.text

        assert reply.manager_alert_text is not None
        assert "Пользователь добавил автомобиль" in reply.manager_alert_text
        assert "295" in reply.manager_alert_text  # car_number digits (format_plate_for_telegram bolds letters only)

        # Подписка реально создана, несмотря на недоступность источника.
        [subscription] = fixture.subscription_repository.list_by_user(2)
        assert subscription.car_number == "M295YB196"
    finally:
        fixture.close()


async def test_add_car_summary_without_username_has_no_none_or_prompt_text(fx):
    """4. self-service summary НЕ содержит "@None"/"None"/запрос придумать
    username — строка "👤 @username" убрана из summary целиком (см.
    texts.format_add_car_summary)."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=2, telegram_user_id=2, username=None)
    await fx.controller.handle_text("M295YB196", chat_id=2, telegram_user_id=2, username=None)

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=2, telegram_user_id=2, first_name=None, last_name=None,
    )

    assert "@None" not in reply.text
    assert "None" not in reply.text
    assert "Telegram-логин" not in reply.text
    assert "👤" not in reply.text
    assert f"🚗 {format_plate_for_telegram('M295YB196')}" in reply.text
    assert texts.ADD_CAR_DONE_LINE in reply.text


# ---- подтверждение Add Car (вместо выбора срока, см. задачу "убрать
# выбор срока мониторинга") ----


async def test_add_car_confirm_creates_unlimited_subscription(fx):
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=3, telegram_user_id=3, username="driver3")
    await fx.controller.handle_text("M295YB196", chat_id=3, telegram_user_id=3, username="driver3")

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=3, telegram_user_id=3, first_name="Driver", last_name=None,
    )

    today = _today()
    assert reply is not None
    assert reply.text.startswith("✅ Автомобиль добавлен. Проверка штрафов включена")
    assert f"🚗 {format_plate_for_telegram('M295YB196')}" in reply.text
    # Строка "👤 @username" убрана из self-service summary целиком (см.
    # задачу "Georgia должен работать с Telegram identity так же, как
    # Turkey") — даже когда username реально есть, он не показывается.
    assert "👤" not in reply.text
    assert "@driver3" not in reply.text
    # Ни дат, ни срока в ответе — мониторинг бессрочный.
    assert today.strftime("%d.%m.%Y") not in reply.text
    assert "9999" not in reply.text
    assert "дней" not in reply.text
    assert "новых штрафов нет" in reply.text

    [subscription] = fx.subscription_repository.list_by_user(3)
    assert subscription.status == "active"
    assert subscription.start_date == today
    assert subscription.end_date == UNLIMITED_END_DATE
    [task] = fx.task_repository.list_active()
    assert task.end_date == UNLIMITED_END_DATE

    assert fx.conversation_state_repository.get(3) is None  # диалог завершён


async def test_add_car_confirm_prompt_is_reshown_on_text_input(fx):
    """На шаге подтверждения выбор — только кнопкой; текст просто повторно
    показывает тот же вопрос (тот же приём, что и у шага "👤 Добавить
    Telegram клиента?"), ничего не создавая."""
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")

    reply = await fx.controller.handle_text("да", chat_id=1, telegram_user_id=1, username="alice")

    assert reply.add_car_confirm_plate == "M295YB196"
    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")
    assert fx.conversation_state_repository.get(1).step == STEP_AWAITING_ADD_CONFIRM
    assert fx.subscription_repository.list_by_user(1) == []


async def test_add_car_cancel_clears_dialog_without_creating_anything(fx):
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")

    reply = fx.controller.handle_add_car_cancel(chat_id=1, telegram_user_id=1)

    assert reply is not None
    assert reply.text == texts.MAIN_MENU_TEXT
    assert reply.show_main_menu is True
    assert fx.conversation_state_repository.get(1) is None
    assert fx.subscription_repository.list_by_user(1) == []
    assert fx.task_repository.list_active() == []


async def test_add_car_cancel_rejects_wrong_sender_and_keeps_dialog(fx):
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")

    assert fx.controller.handle_add_car_cancel(chat_id=1, telegram_user_id=999) is None
    assert fx.conversation_state_repository.get(1).step == STEP_AWAITING_ADD_CONFIRM


async def test_add_car_confirm_accepts_dialog_left_on_legacy_period_step(fx):
    """bot_conversation_state переживает рестарт: пользователь мог
    остановиться на прежнем шаге выбора срока ("awaiting_period") до
    обновления бота. Подтверждение (и старая кнопка срока из истории чата,
    см. handlers.py) завершает такой диалог так же — бессрочно."""
    fx.conversation_state_repository.set(
        chat_id=1, telegram_user_id=1, step="awaiting_period",
        payload={"car_number": "M295YB196", "username": "alice"},
    )

    text_reply = await fx.controller.handle_text("30 дней", chat_id=1, telegram_user_id=1, username="alice")
    assert text_reply.add_car_confirm_plate == "M295YB196"
    assert text_reply.text == texts.format_add_car_confirm_prompt("M295YB196")

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=1, telegram_user_id=1, first_name=None, last_name=None,
    )

    assert reply is not None
    assert texts.ADD_CAR_DONE_LINE in reply.text
    [subscription] = fx.subscription_repository.list_by_user(1)
    assert subscription.end_date == UNLIMITED_END_DATE
    assert fx.conversation_state_repository.get(1) is None


async def test_add_car_confirm_with_corrupted_payload_reports_stale_dialog(fx):
    fx.conversation_state_repository.set(
        chat_id=1, telegram_user_id=1, step=STEP_AWAITING_ADD_CONFIRM, payload={},
    )

    text_reply = await fx.controller.handle_text("ok", chat_id=1, telegram_user_id=1, username=None)
    assert text_reply.text == texts.STALE_DIALOG_TEXT
    assert fx.conversation_state_repository.get(1) is None


async def test_add_car_confirm_reports_new_fines_count(tmp_path):
    fixture = _Fixture(tmp_path, records_by_car={"M295YB196": [_record()]})
    try:
        await fixture.controller.handle_text(
            texts.ADD_CAR_LABEL, chat_id=4, telegram_user_id=4, username="driver4",
        )
        await fixture.controller.handle_text("M295YB196", chat_id=4, telegram_user_id=4, username="driver4")

        reply = await fixture.controller.handle_add_car_confirm(
            chat_id=4, telegram_user_id=4, first_name=None, last_name=None,
        )

        assert "найдено новых — 1" in reply.text
    finally:
        fixture.close()


async def test_add_car_confirm_rejects_wrong_sender(fx):
    """Security-инвариант: callback подтверждения не несёт данных, владение
    проверяется по conversation_state (chat_id -> telegram_user_id) — чужой
    sender_id (например, из пересланного сообщения с кнопкой) не должен
    иметь никакого эффекта."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=5, telegram_user_id=5, username="owner5")
    await fx.controller.handle_text("M295YB196", chat_id=5, telegram_user_id=5, username="owner5")

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=5, telegram_user_id=999, first_name=None, last_name=None,
    )

    assert reply is None
    # Диалог владельца НЕ тронут — он всё ещё может завершить свой flow.
    state = fx.conversation_state_repository.get(5)
    assert state is not None
    assert state.step == STEP_AWAITING_ADD_CONFIRM
    assert fx.subscription_repository.list_by_user(999) == []


async def test_add_car_confirm_without_active_dialog_returns_none(fx):
    reply = await fx.controller.handle_add_car_confirm(
        chat_id=6, telegram_user_id=6, first_name=None, last_name=None,
    )
    assert reply is None


async def test_add_car_confirm_button_of_an_older_prompt_does_not_add_the_newer_plate(fx):
    """Номер A → вопрос про A; затем "➕ Добавить авто" и номер B → вопрос
    про B. Кнопка "✅ Добавить" под СТАРЫМ вопросом (про A) не должна
    добавить B: номер едет в callback_data и сверяется с диалогом."""
    await fx.controller.handle_text("AA001AA", chat_id=1, telegram_user_id=1, username=None)
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username=None)
    await fx.controller.handle_text("BB002BB", chat_id=1, telegram_user_id=1, username=None)

    stale = await fx.controller.handle_add_car_confirm(
        chat_id=1, telegram_user_id=1, first_name=None, last_name=None, car_number="AA001AA",
    )
    assert stale is None
    assert fx.controller.handle_add_car_cancel(chat_id=1, telegram_user_id=1, car_number="AA001AA") is None
    assert fx.subscription_repository.list_by_user(1) == []
    assert fx.conversation_state_repository.get(1).payload["car_number"] == "BB002BB"

    done = await fx.controller.handle_add_car_confirm(
        chat_id=1, telegram_user_id=1, first_name=None, last_name=None, car_number="BB002BB",
    )
    assert done is not None
    assert [s.car_number for s in fx.subscription_repository.list_by_user(1)] == ["BB002BB"]


async def test_add_car_dialog_is_closed_before_the_slow_check(fx):
    """Пока идёт первичная проверка, повторное "✅ Добавить" и "Отмена"
    уже ничего не находят: машина добавляется ровно один раз, а "Отмена"
    не показывает главное меню, будто добавление отменено."""
    await fx.controller.handle_text("AA001AA", chat_id=1, telegram_user_id=1, username=None)
    original_add_car = fx.service.add_car
    during_check = {}

    async def add_car_with_taps_during_check(**kwargs):
        during_check["cancel"] = fx.controller.handle_add_car_cancel(
            chat_id=1, telegram_user_id=1, car_number="AA001AA",
        )
        during_check["second_confirm"] = await fx.controller.handle_add_car_confirm(
            chat_id=1, telegram_user_id=1, first_name=None, last_name=None, car_number="AA001AA",
        )
        return await original_add_car(**kwargs)

    fx.service.add_car = add_car_with_taps_during_check

    reply = await fx.controller.handle_add_car_confirm(
        chat_id=1, telegram_user_id=1, first_name=None, last_name=None, car_number="AA001AA",
    )

    assert reply is not None and reply.text.startswith(texts.ADD_CAR_DONE_LINE)
    assert during_check == {"cancel": None, "second_confirm": None}
    assert len(fx.subscription_repository.list_by_user(1)) == 1


# ---- "Мои авто" — только свои подписки ----


async def test_my_cars_shows_only_own_subscriptions(fx):
    await fx.service.add_car(
        telegram_user_id=10, telegram_chat_id=10, username="user10",
        first_name=None, last_name=None, car_number="AA001AA",
        today=_today(),
    )
    await fx.service.add_car(
        telegram_user_id=20, telegram_chat_id=20, username="user20",
        first_name=None, last_name=None, car_number="BB002BB",
        today=_today(),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=10, telegram_user_id=10, username=None)

    assert reply.text == f"{texts.MY_CARS_HEADER}\n\n{texts.MY_CARS_HINT_TEXT}"
    [(_subscription_id, label)] = reply.my_cars_page_options
    assert "AA001AA" in label
    assert "BB002BB" not in label
    assert "🟢" in label
    assert "ON" in label


async def test_my_cars_shows_legacy_expired_subscription_as_off(fx):
    """Подписка, чей срок истёк до перехода на бессрочный мониторинг, —
    для пользователя просто выключенный автомобиль: отдельного состояния
    "ИСТЁК" и даты больше нет (см. задачу "убрать выбор срока
    мониторинга"). Сама подписка при этом остаётся неактивной."""
    task = fx.task_repository.create(
        car_number="AA001AA", label=None, start_date=date(2026, 1, 1), end_date=date(2026, 1, 31),
        telegram_chat_id=10, created_by_user_id=10, monitoring_scope="client_bot",
    )
    fx.subscription_repository.create(
        monitoring_task_id=task.id, car_number="AA001AA", telegram_user_id=10,
        telegram_chat_id=10, telegram_username="user10",
        start_date=date(2026, 1, 1), end_date=date(2026, 1, 31),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=10, telegram_user_id=10, username=None)

    [(subscription_id, label)] = reply.my_cars_page_options
    assert label == "⚪ AA001AA — OFF"
    assert "ИСТЁК" not in label
    detail = fx.controller.handle_my_car_open(subscription_id, 0, telegram_user_id=10)
    assert detail.car_detail_monitoring_state == "OFF"
    assert texts.NOTIFICATIONS_OFF_LINE in detail.text
    assert "31.01.2026" not in detail.text
    assert fx.subscription_repository.get(subscription_id).status == "active"  # статус в БД не тронут


# ---- "small UX text change" задача — подсказка под списком "Мои авто" ----
# ОДНА и та же формулировка для ON и OFF (не зависит от state конкретной
# машины — страница может показывать несколько машин сразу в разных
# состояниях, см. texts.MY_CARS_HINT_TEXT докстрок).

async def test_my_cars_hint_shown_when_car_is_on(fx):
    await fx.service.add_car(
        telegram_user_id=10, telegram_chat_id=10, username="user10",
        first_name=None, last_name=None, car_number="AA001AA", today=_today(),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=10, telegram_user_id=10, username=None)

    [(_subscription_id, label)] = reply.my_cars_page_options
    assert "ON" in label
    assert texts.MY_CARS_HINT_TEXT in reply.text


async def test_my_cars_hint_shown_when_car_is_off(fx):
    subscription_id = (await fx.service.add_car(
        telegram_user_id=10, telegram_chat_id=10, username="user10",
        first_name=None, last_name=None, car_number="AA001AA", today=_today(),
    )).subscription.id
    fx.controller.handle_my_car_turn_off(subscription_id, 0, telegram_user_id=10)

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=10, telegram_user_id=10, username=None)

    [(_subscription_id, label)] = reply.my_cars_page_options
    assert "OFF" in label
    assert texts.MY_CARS_HINT_TEXT in reply.text  # same hint text as the ON case above


def test_my_cars_hint_text_exact_wording():
    assert texts.MY_CARS_HINT_TEXT == (
        "Нажмите на номер авто, чтобы проверить неоплаченные штрафы "
        "или включить/отключить уведомления о новых штрафах."
    )


def test_my_cars_hint_does_not_imply_full_fine_history():
    text = texts.MY_CARS_HINT_TEXT.lower()
    for banned in ("вся история штрафов", "все штрафы за всё время", "старые штрафы"):
        assert banned not in text


async def test_my_cars_list_rendering_unchanged_apart_from_hint(fx):
    """Header, button label, subscription_id, pagination fields all still
    behave exactly as before -- only reply.text gained the hint line."""
    await fx.service.add_car(
        telegram_user_id=10, telegram_chat_id=10, username="user10",
        first_name=None, last_name=None, car_number="AA001AA", today=_today(),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=10, telegram_user_id=10, username=None)

    assert reply.text == f"{texts.MY_CARS_HEADER}\n\n{texts.MY_CARS_HINT_TEXT}"
    assert reply.text.startswith(texts.MY_CARS_HEADER)
    [(subscription_id, label)] = reply.my_cars_page_options
    assert "AA001AA" in label
    assert reply.my_cars_page == 0
    assert reply.my_cars_total_pages == 1

    # Check Now / toggle callbacks for this exact subscription still work
    # unchanged -- the hint is purely a text addition, not a data change.
    detail_reply = fx.controller.handle_my_car_open(subscription_id, 0, telegram_user_id=10)
    assert detail_reply.car_detail_subscription_id == subscription_id
    off_reply = fx.controller.handle_my_car_turn_off(subscription_id, 0, telegram_user_id=10)
    assert off_reply is not None
    assert off_reply.car_detail_monitoring_state == "OFF"


# ---- переживание рестарта (переоткрытие БД) ----


async def test_conversation_state_survives_restart_simulated_reopen(tmp_path):
    """Self-service БЕЗ username — состояние STEP_AWAITING_ADD_CONFIRM (с
    payload["username"]=None) переживает "рестарт" (переоткрытие БД) точно
    так же, как и раньше промежуточный STEP_AWAITING_USERNAME — сам факт,
    что username больше не запрашивается, не должен ломать persistence."""
    fixture1 = _Fixture(tmp_path)
    try:
        await fixture1.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=7, telegram_user_id=7, username=None)
        await fixture1.controller.handle_text("M295YB196", chat_id=7, telegram_user_id=7, username=None)
        # состояние теперь STEP_AWAITING_ADD_CONFIRM (username=None) — "процесс" останавливается.
    finally:
        fixture1.close()

    fixture2 = _Fixture(tmp_path)
    try:
        state = fixture2.conversation_state_repository.get(7)
        assert state.step == STEP_AWAITING_ADD_CONFIRM
        assert state.payload == {"car_number": "M295YB196", "username": None}

        reply = await fixture2.controller.handle_add_car_confirm(
            chat_id=7, telegram_user_id=7, first_name=None, last_name=None,
        )

        assert reply is not None
        assert "✅ Автомобиль добавлен" in reply.text
        assert fixture2.conversation_state_repository.get(7) is None
    finally:
        fixture2.close()


# ==== trusted-operator delegated flow (см. design report) ====


async def test_ordinary_user_without_username_never_sees_owner_username_prompt(fx):
    """6. Регресс: обычный пользователь (не в trusted_operator_user_ids)
    без username никогда не видит OWNER_USERNAME_PROMPT (тот относится
    ИСКЛЮЧИТЕЛЬНО к delegated flow) — и, после задачи "убрать username
    requirement", вообще никакого username prompt: сразу подтверждение."""
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username=None)

    reply = await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username=None)

    assert reply.text != texts.OWNER_USERNAME_PROMPT
    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")
    assert reply.add_car_confirm_plate == "M295YB196"
    assert fx.conversation_state_repository.get(1).step == STEP_AWAITING_ADD_CONFIRM


async def test_trusted_user_car_number_shows_add_client_decision_first(trusted_fx):
    """Trusted-оператор — ПЕРВЫМ делом видит "Добавить клиента?", а не
    сразу OWNER_USERNAME_PROMPT (см. design: username клиента больше не
    обязателен для постановки на мониторинг)."""
    await trusted_fx.controller.handle_text(
        texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username="trusted_own_username",
    )

    reply = await trusted_fx.controller.handle_text(
        "M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username="trusted_own_username",
    )

    assert reply.text == texts.ADD_CLIENT_DECISION_PROMPT
    assert reply.show_add_client_decision_buttons is True
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_CLIENT_DECISION
    assert state.payload == {"car_number": "M295YB196"}


async def test_trusted_user_ok_on_client_decision_shows_owner_username_prompt(trusted_fx):
    """"OK" на "Добавить клиента?" — ВСЕГДА OWNER_USERNAME_PROMPT, даже
    если у самого trusted-пользователя есть свой Telegram username (авто-
    детект self-service здесь не применяется, см. design report об
    упрощении: нет отдельного экрана "Для себя/Для другого")."""
    await trusted_fx.controller.handle_text(
        texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username="trusted_own_username",
    )
    await trusted_fx.controller.handle_text(
        "M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username="trusted_own_username",
    )

    reply = trusted_fx.controller.handle_add_client_decision(
        True, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID,
    )

    assert reply.text == texts.OWNER_USERNAME_PROMPT
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_OWNER_USERNAME
    assert state.payload == {"car_number": "M295YB196"}


async def test_trusted_user_cancel_on_client_decision_skips_straight_to_confirm(trusted_fx):
    """"Отмена" — НЕ запрашивает username вовсе, сразу подтверждение (см.
    design: "username НЕ должен быть обязательным условием постановки
    машины на мониторинг")."""
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)

    reply = trusted_fx.controller.handle_add_client_decision(
        False, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID,
    )

    assert reply.text == texts.format_add_car_confirm_prompt("M295YB196")
    assert reply.add_car_confirm_plate == "M295YB196"
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_ADD_CONFIRM
    assert state.payload == {"car_number": "M295YB196", "no_client": True}


async def test_client_decision_rejects_stranger_in_this_chat(trusted_fx):
    """None — server-side проверка владения диалогом: тот же chat_id, но
    ДРУГОЙ telegram_user_id — ничего не должно произойти (тот же принцип,
    что и у handle_add_car_confirm)."""
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)

    reply = trusted_fx.controller.handle_add_client_decision(
        True, chat_id=_TRUSTED_ID, telegram_user_id=999999,
    )

    assert reply is None


async def test_trusted_user_invalid_owner_username_stays_on_same_step(trusted_fx):
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    trusted_fx.controller.handle_add_client_decision(True, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID)

    reply = await trusted_fx.controller.handle_text("!!", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)

    assert "❌" in reply.text
    assert trusted_fx.conversation_state_repository.get(_TRUSTED_ID).step == STEP_AWAITING_OWNER_USERNAME


async def test_trusted_delegate_flow_resolves_immediately_via_local_db(trusted_fx):
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(
            user_id=777, username="real_owner", first_name="Real", last_name="Owner",
        )
    )
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    trusted_fx.controller.handle_add_client_decision(True, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID)
    await trusted_fx.controller.handle_text("@real_owner", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)

    reply = await trusted_fx.controller.handle_add_car_confirm(
        chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, first_name=None, last_name=None,
    )

    assert reply is not None
    assert reply.text.startswith(texts.ADD_CAR_DONE_LINE)
    assert "👤 Владелец: @real_owner" in reply.text
    assert "https://t.me/" not in reply.text  # резолвлено сразу — ссылка не нужна
    assert "📅" not in reply.text  # срока нет

    [subscription] = trusted_fx.subscription_repository.list_by_user(777)
    assert subscription.status == "active"
    assert subscription.end_date == UNLIMITED_END_DATE
    assert subscription.created_by_telegram_user_id == _TRUSTED_ID
    assert trusted_fx.conversation_state_repository.get(_TRUSTED_ID) is None


async def test_trusted_delegate_flow_pending_claim_when_owner_unresolved(trusted_fx):
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    trusted_fx.controller.handle_add_client_decision(True, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID)
    await trusted_fx.controller.handle_text("@unknown_person", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)

    reply = await trusted_fx.controller.handle_add_car_confirm(
        chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, first_name=None, last_name=None,
    )

    assert reply is not None
    assert reply.text.startswith(texts.ADD_CAR_DONE_LINE)
    assert "👤 Владелец: @unknown_person" in reply.text
    assert "https://t.me/ProtocolGEbot?start=claim_" in reply.text

    [subscription] = trusted_fx.subscription_repository.list_managed_by_creator(_TRUSTED_ID)
    assert subscription.status == "pending_claim"
    assert subscription.telegram_user_id is None
    assert subscription.end_date == UNLIMITED_END_DATE
    # Мониторинг уже идёт, несмотря на pending_claim.
    [task] = trusted_fx.task_repository.list_active()
    assert task.car_number == "M295YB196"
    assert task.end_date == UNLIMITED_END_DATE


async def test_claim_deep_link_start_binds_owner_and_confirms(trusted_fx):
    await trusted_fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    await trusted_fx.controller.handle_text("M295YB196", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    trusted_fx.controller.handle_add_client_decision(True, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID)
    await trusted_fx.controller.handle_text("@unknown_person", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None)
    reply = await trusted_fx.controller.handle_add_car_confirm(
        chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, first_name=None, last_name=None,
    )
    link = [line for line in reply.text.splitlines() if line.startswith("https://t.me/")][0]
    token = link.rsplit("claim_", 1)[1]

    claim_reply = await trusted_fx.controller.handle_text(
        f"/start claim_{token}", chat_id=777, telegram_user_id=777,
        username="unknown_person", first_name="Real", last_name="Owner",
    )

    assert "✅" in claim_reply.text
    assert claim_reply.show_main_menu is True

    [subscription] = trusted_fx.subscription_repository.list_by_user(777)
    assert subscription.status == "active"
    assert subscription.telegram_user_id == 777
    assert subscription.end_date == UNLIMITED_END_DATE  # claim не вводит срок


async def test_claim_deep_link_start_rejects_unknown_token(fx):
    reply = await fx.controller.handle_text(
        "/start claim_does-not-exist", chat_id=42, telegram_user_id=42, username="someone",
    )

    assert reply.text == texts.CLAIM_INVALID_TEXT


async def test_trusted_my_cars_shows_all_active_tasks_not_subscriptions(trusted_fx):
    """См. design report: пересмотр архитектуры — "Мои авто" для trusted
    оператора теперь task-based (ВСЕ активные fine_monitoring_tasks), а не
    subscription-based (own+managed) — старый MANAGED_CARS_HEADER-раздел
    здесь больше не показывается."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(
            user_id=777, username="real_owner", first_name=None, last_name=None,
        )
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.text.startswith(texts.TRUSTED_TASKS_HEADER)
    assert any(car == "M295YB196" for _tid, car, _owner, _is_on in reply.trusted_tasks_page_options)
    assert reply.my_cars_page_options is None  # task-level, не car-centric


# ---- manager/trusted-operator car list: владелец (@username), см. задачу
# "показывать владельца в manager car list" — ТОЛЬКО этот список, self-
# service "📋 Мои авто" НЕ затронут (см. тест
# test_ordinary_user_my_cars_never_shows_username ниже) ----


async def test_trusted_my_cars_shows_owner_username_when_known(trusted_fx):
    """1. Авто с известным (auto-captured, bot_known_users) владельцем —
    средняя кнопка "@username" (см. задачу "унифицировать оба
    интерфейса": [CAR_NUMBER] [@username] [STATUS], РОВНО ТРИ кнопки)."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=777, telegram_chat_id=777, telegram_username="alenaogir",
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    rows = {(car, owner) for _tid, car, owner, _is_on in reply.trusted_tasks_page_options}
    assert ("M295YB196", "@alenaogir") in rows


async def test_trusted_my_cars_hides_username_when_unknown(trusted_fx):
    """2/3. Без known username — средняя кнопка показывает "—", а левая
    (номер) остаётся голой, без "@"/"None"/"@None" (владелец резолвлен для
    delegated-флоу, но НИ РАЗУ не писал боту — bot_known_users про него
    ничего не знает)."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    # record_seen НЕ вызывается — владелец физически неизвестен bot_known_users.

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    rows = {(car, owner) for _tid, car, owner, _is_on in reply.trusted_tasks_page_options}
    assert ("M295YB196", "—") in rows
    assert not any("@" in car or "None" in car for car, _owner in rows)
    assert not any("None" in owner for _car, owner in rows)


async def test_trusted_my_cars_task_without_subscription_shows_no_username(trusted_fx):
    """2. Задача без единого клиента (см. add_delegated_car_without_client) —
    owner_telegram_user_id_for_car возвращает None, средняя кнопка — "—"."""
    await trusted_fx.service.add_delegated_car_without_client(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        car_number="E911EE95", today=_today(),
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    rows = {(car, owner) for _tid, car, owner, _is_on in reply.trusted_tasks_page_options}
    assert ("E911EE95", "—") in rows
    assert not any("@" in car for car, _owner in rows)


async def test_trusted_my_cars_username_reflects_latest_known_value_not_subscription_snapshot(trusted_fx):
    """8. Требование: "если username изменился, показывать актуальное
    значение из known_users, а не исторический вручную сохранённый
    username subscription" — fine_monitoring_subscriptions.telegram_username
    остаётся тем, что было при создании ("real_owner"), но список
    показывает свежее known_users-значение, а не его — ownership
    (telegram_user_id=777) при этом не меняется."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    # владелец сменил username уже ПОСЛЕ того, как машина была добавлена.
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=777, telegram_chat_id=777, telegram_username="brand_new_handle",
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    rows = {(car, owner) for _tid, car, owner, _is_on in reply.trusted_tasks_page_options}
    assert ("M295YB196", "@brand_new_handle") in rows
    assert not any("real_owner" in owner for _car, owner in rows)

    # ownership (numeric identity) не изменился — historical username в
    # самой subscription тоже остаётся нетронутым (задача явно требует
    # "без schema migration" — список просто не читает это поле).
    [subscription] = trusted_fx.subscription_repository.list_by_user(777)
    assert subscription.telegram_user_id == 777
    assert subscription.telegram_username == "real_owner"


async def test_trusted_my_cars_callback_data_unchanged_by_username_suffix(trusted_fx):
    """4. callback_data car-кнопки строится ИСКЛЮЧИТЕЛЬНО из task_id —
    добавление отдельной username-кнопки не меняет encode/decode car-
    кнопки, открытие карточки машины по task_id продолжает работать как
    раньше."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    outcome = await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=777, telegram_chat_id=777, telegram_username="alenaogir",
    )
    task_id = outcome.task.id

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    keyboard = trusted_tasks_page_keyboard(
        reply.trusted_tasks_page_options, page=0, total_pages=reply.trusted_tasks_total_pages,
    )
    rows_by_open_callback = {row[0].data: row for row in keyboard}

    assert encode_trusted_task_open_callback(task_id, 0) in rows_by_open_callback
    row = rows_by_open_callback[encode_trusted_task_open_callback(task_id, 0)]
    assert row[0].text == "M295YB196"
    assert row[1].text == "@alenaogir"

    open_reply = trusted_fx.controller.handle_trusted_task_open(task_id, 0, telegram_user_id=_TRUSTED_ID)
    assert open_reply.trusted_task_detail_id == task_id


async def test_trusted_my_cars_monitoring_status_unaffected(trusted_fx):
    """5. Правая кнопка (🟢 / ⚪) не меняется добавлением username. Даты
    на ней нет — мониторинг бессрочный (см. задачу "убрать выбор срока
    мониторинга")."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="Y111CA18", today=date(2026, 11, 20),
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=777, telegram_chat_id=777, telegram_username="alenaogir",
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    keyboard = trusted_tasks_page_keyboard(
        reply.trusted_tasks_page_options, page=0, total_pages=reply.trusted_tasks_total_pages,
    )
    [row] = keyboard
    assert row[0].text == "Y111CA18"
    assert row[1].text == "@alenaogir"
    assert row[2].text == "🟢"


async def test_trusted_my_cars_links_each_car_to_its_own_owner(trusted_fx):
    """6. Manager list с несколькими машинами разных владельцев — каждая
    строка показывает СВОЕГО, а не чужого/перепутанного владельца."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="owner_one", first_name=None, last_name=None)
    )
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=888, username="owner_two", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="owner_one", car_number="AA001AA", today=_today(),
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="owner_two", car_number="BB002BB", today=_today(),
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=777, telegram_chat_id=777, telegram_username="first_handle",
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=888, telegram_chat_id=888, telegram_username="second_handle",
    )

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    rows = {(car, owner) for _tid, car, owner, _is_on in reply.trusted_tasks_page_options}
    assert ("AA001AA", "@first_handle") in rows
    assert ("BB002BB", "@second_handle") in rows


async def test_ordinary_user_my_cars_never_shows_username(fx):
    """7. Обычный пользователь по-прежнему видит car-centric список БЕЗ
    username вовсе — это изменение ТОЛЬКО для manager/trusted-operator
    списка, self-service scope не расширяется (см. задачу)."""
    fx.known_users_repository.record_seen(
        telegram_user_id=1, telegram_chat_id=1, telegram_username="alice_handle",
    )
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username="alice")

    [(_sub_id, label)] = reply.my_cars_page_options
    assert "@" not in label
    assert "alice_handle" not in label


async def test_ordinary_user_my_cars_uses_car_buttons_not_trusted_task_list(fx):
    """Обычный (не-trusted) пользователь получает car-centric список (см.
    design report про переработку UX), а не trusted task-level admin —
    старый MANAGED_CARS_HEADER-раздел упразднён вместе с текстовым
    "Мои авто" (см. п.8: он относился к УЖЕ неиспользуемой ветке)."""
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )

    reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None)

    assert reply.my_cars_page_options is not None
    assert reply.trusted_tasks_page is None


# ==== 🔎 Проверить сейчас / ⛔ Остановить мониторинг (см. design report Stage 4) ====


async def test_check_now_lists_own_car_and_returns_result(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )

    pick_reply = await fx.controller.handle_text(texts.CHECK_NOW_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    assert pick_reply.text == texts.CHECK_NOW_PICK_PROMPT
    assert pick_reply.check_now_options is not None
    [(subscription_id, car_number)] = pick_reply.check_now_options
    assert car_number == "M295YB196"

    result_reply = await fx.controller.handle_check_now_choice(subscription_id, telegram_user_id=1)
    assert result_reply is not None
    assert format_plate_for_telegram("M295YB196") in result_reply.text
    assert "неоплаченных штрафов нет." in result_reply.text
    assert "новых штрафов нет" not in result_reply.text
    assert result_reply.cta_buttons is None  # штрафов нет — CTA нечего показывать


async def test_check_now_picker_not_empty_when_all_cars_are_stopped(fx):
    """Production-regression (см. задачу "fix: allow manual checks for
    stopped Georgia cars" п.11): пользователь, аналогичный реальному
    production telegram_user_id=685137235 — ВСЕ его машины в "📋 Мои авто"
    показывают OFF, включая дубликат subscription-строк на один и тот же
    номер (E911EE95 в реальных данных). До фикса "🔎 Проверить сейчас"
    показывал NO_ACTIONABLE_CARS_TEXT несмотря на 5 машин в "Мои авто" —
    после фикса picker должен содержать все 5 (не деduплицированные)
    записи."""
    cars = ["B040CT43", "E911EE95", "O687KE761", "M295YB196"]
    for i, car_number in enumerate(cars):
        await fx.service.add_car(
            telegram_user_id=1, telegram_chat_id=1, username="vlad",
            first_name=None, last_name=None, car_number=car_number, today=_today(),
        )

    # Выключаем мониторинг у всех четырёх подписок ПЕРВЫМИ (partial unique
    # index допускает только ОДНУ 'active' строку на (task, user) — вторую
    # E911EE95-строку можно создать лишь ПОСЛЕ того, как первая уже не
    # 'active').
    for subscription in fx.subscription_repository.list_by_user(1):
        fx.service.turn_off_car(subscription.id, telegram_user_id=1)

    # Дубликат: вторая subscription-строка на ТОТ ЖЕ car_number/task, что и
    # E911EE95 (см. production-пример — subscription_id 19 и 20, task 28) —
    # тоже сразу выключаем, как и в production (обе строки 'stopped').
    [e911_subscription] = [s for s in fx.subscription_repository.list_by_user(1) if s.car_number == "E911EE95"]
    duplicate = fx.subscription_repository.create(
        monitoring_task_id=e911_subscription.monitoring_task_id, car_number="E911EE95",
        telegram_user_id=1, telegram_chat_id=1, telegram_username="vlad",
        start_date=_today(), end_date=_today() + timedelta(days=30),
    )
    fx.service.turn_off_car(duplicate.id, telegram_user_id=1)

    my_cars_reply = await fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )
    assert len(my_cars_reply.my_cars_page_options) == 5  # 4 машины + 1 дубликат E911EE95
    for _subscription_id, label in my_cars_reply.my_cars_page_options:
        assert "OFF" in label

    pick_reply = await fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )

    # ГЛАВНОЕ: picker больше НЕ empty (до фикса здесь был бы
    # NO_ACTIONABLE_CARS_TEXT, см. задачу ROOT CAUSE).
    assert pick_reply.text != texts.NO_ACTIONABLE_CARS_TEXT
    assert pick_reply.text == texts.CHECK_NOW_PICK_PROMPT
    assert pick_reply.check_now_options is not None
    assert len(pick_reply.check_now_options) == 5
    picked_car_numbers = [car_number for _sub_id, car_number in pick_reply.check_now_options]
    assert picked_car_numbers.count("E911EE95") == 2  # дубликат НЕ схлопнут в одну кнопку
    for car_number in cars:
        assert car_number in picked_car_numbers

    # Каждый пункт (включая оба дубликата E911EE95) действительно выбираем.
    for subscription_id, _car_number in pick_reply.check_now_options:
        result_reply = await fx.controller.handle_check_now_choice(subscription_id, telegram_user_id=1)
        assert result_reply is not None

    # И мониторинг остаётся OFF после всех этих ручных проверок.
    for subscription in fx.subscription_repository.list_by_user(1):
        assert subscription.status == "stopped"


async def test_check_now_rejects_subscription_belonging_to_another_user(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    # Пользователь 999 подделывает/подбирает чужой subscription_id.
    result_reply = await fx.controller.handle_check_now_choice(subscription.id, telegram_user_id=999)

    assert result_reply is None


# ==== Подписки, чей срок истёк до перехода на бессрочный мониторинг
# (см. задачу "убрать выбор срока мониторинга"; раньше — отдельная
# карточка "ИСТЁК", см. задачу "align Georgia user check-now flow",
# production-пример O127PX62) ====


def _make_expired_subscription(fx, car_number="O127PX62", *, telegram_user_id=1):
    """status='active', но end_date уже в прошлом — запись, оставшаяся с
    периода со сроками (до ближайшего expire_elapsed()). Новый код такие
    строки не создаёт; для пользователя это выключенный автомобиль (см.
    texts.car_monitoring_state)."""
    today = _today()
    task = fx.task_repository.create(
        car_number=car_number, label=None,
        start_date=today - timedelta(days=60), end_date=today - timedelta(days=30),
        telegram_chat_id=telegram_user_id, created_by_user_id=telegram_user_id,
        monitoring_scope="client_bot",
    )
    return fx.subscription_repository.create(
        monitoring_task_id=task.id, car_number=car_number, telegram_user_id=telegram_user_id,
        telegram_chat_id=telegram_user_id, telegram_username="alice",
        start_date=today - timedelta(days=60), end_date=today - timedelta(days=30),
    )


async def test_check_now_choice_runs_live_check_for_legacy_expired_subscription(fx):
    """O127PX62: такая подписка есть в picker'е; карточки "Срок мониторинга
    закончился {дата}" больше нет — выбор сразу делает живую проверку, как
    для любого выключенного автомобиля (fx._provider пустой —
    `_FakeProvider()`, поэтому "штрафов не найдено")."""
    subscription = _make_expired_subscription(fx)

    reply = await fx.controller.handle_check_now_choice(subscription.id, telegram_user_id=1)

    assert reply is not None
    assert "неоплаченных штрафов нет." in reply.text
    assert "Срок" not in reply.text
    assert (_today() - timedelta(days=30)).strftime("%d.%m.%Y") not in reply.text
    # Проверка мониторинг не включает.
    unchanged = fx.subscription_repository.get(subscription.id)
    assert unchanged.end_date == _today() - timedelta(days=30)


async def test_check_now_choice_still_does_immediate_check_for_stopped_not_expired(fx):
    """Явно зафиксированное решение (см. AskUserQuestion в рамках задачи
    "align Georgia user check-now flow") — 'stopped' ПРОДОЛЖАЕТ делать
    немедленный check одним тапом, БЕЗ промежуточной карточки (см. design
    report "Check Now должен работать даже если OFF")."""
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)
    fx.service.turn_off_car(subscription.id, telegram_user_id=1)

    reply = await fx.controller.handle_check_now_choice(subscription.id, telegram_user_id=1)

    assert reply is not None
    assert "неоплаченных штрафов нет." in reply.text


async def test_my_car_check_now_once_performs_real_live_check(tmp_path):
    """"🔎 Проверить разово" с прежней карточки "срок истёк" (кнопка
    осталась в истории чатов) — РЕАЛЬНЫЙ live check (для O127PX62
    ожидается provider result с 1 штрафом), а НЕ просто показ cached DB
    amount."""
    fixture = _Fixture(
        tmp_path, records_by_car={"O127PX62": [_record(car_number="O127PX62", fingerprint="fp-o127px62")]},
    )
    try:
        subscription = _make_expired_subscription(fixture)

        reply = await fixture.controller.handle_my_car_check_now_once(
            subscription.id, telegram_user_id=1,
        )

        assert reply is not None
        assert "🚨 Обнаружен штраф" in reply.text
        assert format_plate_for_telegram("O127PX62") in reply.text
    finally:
        fixture.close()


async def test_my_car_check_now_once_does_not_change_status_or_dates(fx):
    """КРИТИЧНО (см. задачу п.5) — разовая проверка НЕ включает мониторинг,
    НЕ продлевает срок, НЕ создаёт дубликат задачи/подписки."""
    subscription = _make_expired_subscription(fx)
    before = fx.subscription_repository.get(subscription.id)
    before_task = fx.task_repository.get(subscription.monitoring_task_id)

    await fx.controller.handle_my_car_check_now_once(subscription.id, telegram_user_id=1)

    after = fx.subscription_repository.get(subscription.id)
    after_task = fx.task_repository.get(subscription.monitoring_task_id)
    assert after.status == before.status == "active"  # срок прошёл, но статус формально 'active'

    assert after.start_date == before.start_date
    assert after.end_date == before.end_date
    assert after_task.status == before_task.status
    assert after_task.start_date == before_task.start_date
    assert after_task.end_date == before_task.end_date
    assert len(fx.subscription_repository.list_by_user(1)) == 1  # никакого дубликата


async def test_my_car_check_now_once_rejects_other_users_subscription(fx):
    """Явное требование п.6/п.8 — forged callback чужим telegram_user_id
    не проверяет и ничего не меняет."""
    subscription = _make_expired_subscription(fx)

    reply = await fx.controller.handle_my_car_check_now_once(subscription.id, telegram_user_id=999)

    assert reply is None
    unchanged = fx.subscription_repository.get(subscription.id)
    assert unchanged.status == "active"


async def test_my_car_check_now_once_persists_new_fine_through_normal_pipeline(tmp_path):
    """П.9/п.13 задачи — новый штраф от разовой проверки попадает в ту же
    detected_fines-цепочку, что и ЛЮБАЯ другая проверка."""
    fixture = _Fixture(
        tmp_path, records_by_car={"O127PX62": [_record(car_number="O127PX62", fingerprint="fp-new")]},
    )
    try:
        subscription = _make_expired_subscription(fixture)

        await fixture.controller.handle_my_car_check_now_once(subscription.id, telegram_user_id=1)

        rows = fixture.detected_fine_repository.list_by_car_number("O127PX62")
        assert any(row.fingerprint == "fp-new" for row in rows)
    finally:
        fixture.close()


@pytest.mark.parametrize("expire_status", [False, True])
async def test_turn_on_legacy_expired_subscription_reactivates_unlimited_without_duplicate(fx, expire_status):
    """"🔔 Включить уведомления" (и старая кнопка "▶️ Продолжить
    мониторинг" той карточки, см. handlers.py) на подписке со сроком,
    истёкшим до перехода на бессрочный мониторинг — независимо от того,
    успел ли expire_elapsed() перевести её в 'expired': та же строка
    становится активной бессрочно, та же задача, без дублей."""
    subscription = _make_expired_subscription(fx)
    if expire_status:
        fx.subscription_repository.expire_elapsed(today=_today())
    task_id = subscription.monitoring_task_id

    reply = fx.controller.handle_my_car_turn_on(subscription.id, 0, telegram_user_id=1)

    assert reply is not None
    assert reply.car_detail_monitoring_state == "ON"
    assert texts.NOTIFICATIONS_ON_LINE in reply.text
    [resumed] = fx.subscription_repository.list_by_user(1)
    assert resumed.id == subscription.id
    assert resumed.status == "active"
    assert resumed.start_date == _today()
    assert resumed.end_date == UNLIMITED_END_DATE
    resumed_task = fx.task_repository.get(task_id)
    assert resumed_task.status == "active"
    assert resumed_task.end_date == UNLIMITED_END_DATE


async def test_legacy_resume_button_on_already_active_car_shows_its_card(fx):
    """Старая кнопка "▶️ Продолжить мониторинг" на машине, которую уже
    включили снова, — просто актуальная карточка, а не "не удалось"."""
    outcome = await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="AA001AA", today=_today(),
    )

    reply = fx.controller.handle_my_car_legacy_resume(outcome.subscription.id, telegram_user_id=1)

    assert reply.car_detail_subscription_id == outcome.subscription.id
    assert reply.car_detail_monitoring_state == "ON"
    assert reply.text != texts.CAR_ACTION_FAILED_TEXT
    assert fx.controller.handle_my_car_legacy_resume(outcome.subscription.id, telegram_user_id=999) is None


async def test_turn_on_legacy_expired_subscription_rejects_other_user(fx):
    subscription = _make_expired_subscription(fx)

    assert fx.controller.handle_my_car_turn_on(subscription.id, 0, telegram_user_id=999) is None
    unchanged = fx.subscription_repository.get(subscription.id)
    assert unchanged.end_date == _today() - timedelta(days=30)


async def test_check_now_shows_existing_fine_found_by_earlier_check(tmp_path):
    """Явное требование задачи про UX manual check: 🔎 Проверить сейчас
    показывает ВСЕ штрафы текущего ответа police.ge, включая уже
    известные — штраф, найденный первой проверкой (внутри add_car),
    по-прежнему показывается ручным запуском, а не "новых штрафов нет"
    (дедуп/detection semantics при этом не меняются — см. отдельный тест
    на отсутствие повторного уведомления оператора)."""
    fixture = _Fixture(tmp_path, records_by_car={"M295YB196": [_record()]})
    try:
        await fixture.service.add_car(
            telegram_user_id=1, telegram_chat_id=1, username="alice",
            first_name=None, last_name=None, car_number="M295YB196", today=_today(),
        )
        [subscription] = fixture.subscription_repository.list_by_user(1)

        reply = await fixture.controller.handle_check_now_choice(subscription.id, telegram_user_id=1)

        assert "новых штрафов нет" not in reply.text
        assert "неоплаченных штрафов нет." not in reply.text
        assert "🚨 Обнаружен штраф" in reply.text
        assert f"🚗 Автомобиль: {format_plate_for_telegram('M295YB196')}" in reply.text
        assert "📄 Штраф №: AB123456" in reply.text
        # Реальный владелец (не trusted-creator) — CTA-кнопки присутствуют.
        assert reply.cta_buttons is not None
        assert len(reply.cta_buttons) == 1
        assert len(reply.cta_buttons[0]) == 2
        labels = [label for label, _url in reply.cta_buttons[0]]
        assert labels == ["💳 Оплатить в рублях", "🚗 ОСАГО Грузии"]
        urls = {url for _label, url in reply.cta_buttons[0]}
        assert urls == {"https://t.me/tplgee"}
    finally:
        fixture.close()


async def test_my_car_turn_off_flow_open_toggle_and_back(fx):
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_add_car_confirm(
        chat_id=1, telegram_user_id=1, first_name=None, last_name=None,
    )

    list_reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    [(subscription_id, label)] = list_reply.my_cars_page_options
    assert "ON" in label

    detail_reply = fx.controller.handle_my_car_open(subscription_id, 0, telegram_user_id=1)
    assert detail_reply is not None
    assert detail_reply.car_detail_monitoring_state == "ON"
    assert format_plate_for_telegram("M295YB196") in detail_reply.text

    off_reply = fx.controller.handle_my_car_turn_off(subscription_id, 0, telegram_user_id=1)
    assert off_reply is not None
    assert "выключен" in off_reply.text
    assert off_reply.car_detail_monitoring_state == "OFF"
    assert fx.subscription_repository.get(subscription_id).status == "stopped"

    # "⬅️ Назад" — та же навигация, что и пагинация (см. handlers.py:
    # decode_my_cars_page_callback реиспользуется для Back).
    back_reply = fx.controller.handle_my_cars_page(0, telegram_user_id=1)
    assert back_reply.text == f"{texts.MY_CARS_HEADER}\n\n{texts.MY_CARS_HINT_TEXT}"
    [(_id, back_label)] = back_reply.my_cars_page_options
    assert "OFF" in back_label


async def test_my_car_turn_on_reactivates_without_duplicate(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)
    fx.controller.handle_my_car_turn_off(subscription.id, 0, telegram_user_id=1)
    assert fx.subscription_repository.get(subscription.id).status == "stopped"

    on_reply = fx.controller.handle_my_car_turn_on(subscription.id, 0, telegram_user_id=1)

    assert on_reply is not None
    assert "включены" in on_reply.text
    assert on_reply.car_detail_monitoring_state == "ON"
    reactivated = fx.subscription_repository.get(subscription.id)
    assert reactivated.status == "active"
    assert reactivated.id == subscription.id  # та же строка, не дубликат
    assert len(fx.subscription_repository.list_by_user(1)) == 1


async def test_my_car_open_rejects_subscription_belonging_to_another_user(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    reply = fx.controller.handle_my_car_open(subscription.id, 0, telegram_user_id=999)

    assert reply is None
    assert fx.subscription_repository.get(subscription.id).status == "active"


async def test_my_car_turn_off_rechecks_ownership(fx):
    """ON/OFF ЗАНОВО проверяет владение, а не доверяет тому, что
    пользователь как-то дошёл до этого экрана (см. security-инвариант)."""
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    reply = fx.controller.handle_my_car_turn_off(subscription.id, 0, telegram_user_id=999)

    assert reply is None
    assert fx.subscription_repository.get(subscription.id).status == "active"


async def test_my_car_delete_requires_confirmation_and_cancel_preserves_car(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    prompt_reply = fx.controller.handle_my_car_delete_prompt(subscription.id, 0, telegram_user_id=1)
    assert prompt_reply is not None
    assert format_plate_for_telegram("M295YB196") in prompt_reply.text
    assert prompt_reply.car_delete_confirm_subscription_id == subscription.id
    # Ничего ещё не удалено (см. design report: "Сразу ничего не удалять").
    assert fx.subscription_repository.get(subscription.id).status == "active"

    cancel_reply = fx.controller.handle_my_car_delete_cancel(subscription.id, 0, telegram_user_id=1)
    assert cancel_reply is not None
    assert cancel_reply.car_detail_subscription_id == subscription.id
    assert fx.subscription_repository.get(subscription.id).status == "active"  # Cancel preserves car


async def test_my_car_delete_confirm_removes_car_from_my_cars(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    confirm_reply = fx.controller.handle_my_car_delete_confirm(subscription.id, 0, telegram_user_id=1)

    # Единственный автомобиль удалён — "Мои авто" теперь пуст.
    assert confirm_reply.text == texts.NO_CARS_TEXT
    assert fx.subscription_repository.get(subscription.id).status == "archived"


async def test_my_car_delete_confirm_rechecks_ownership(fx):
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )
    [subscription] = fx.subscription_repository.list_by_user(1)

    reply = fx.controller.handle_my_car_delete_confirm(subscription.id, 0, telegram_user_id=999)

    assert reply.text == texts.CAR_ACTION_FAILED_TEXT
    assert fx.subscription_repository.get(subscription.id).status == "active"


async def test_my_car_delete_keeps_historical_detected_fines(tmp_path):
    fixture = _Fixture(tmp_path, records_by_car={"M295YB196": [_record()]})
    try:
        await fixture.service.add_car(
            telegram_user_id=1, telegram_chat_id=1, username="alice",
            first_name=None, last_name=None, car_number="M295YB196", today=_today(),
        )
        [subscription] = fixture.subscription_repository.list_by_user(1)
        [fine] = fixture.detected_fine_repository.list_by_car_number("M295YB196")

        fixture.controller.handle_my_car_delete_confirm(subscription.id, 0, telegram_user_id=1)

        still_there = fixture.detected_fine_repository.get_by_fingerprint(
            subscription.monitoring_task_id, fine.fingerprint,
        )
        assert still_there is not None
        assert still_there.id == fine.id
    finally:
        fixture.close()


async def test_readd_car_after_delete_works_through_conversation(fx):
    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_add_car_confirm(chat_id=1, telegram_user_id=1, first_name=None, last_name=None)
    [old_subscription] = fx.subscription_repository.list_by_user(1)
    fx.controller.handle_my_car_delete_confirm(old_subscription.id, 0, telegram_user_id=1)

    await fx.controller.handle_text(texts.ADD_CAR_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_text("M295YB196", chat_id=1, telegram_user_id=1, username="alice")
    await fx.controller.handle_add_car_confirm(chat_id=1, telegram_user_id=1, first_name=None, last_name=None)

    list_reply = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    [(new_subscription_id, label)] = list_reply.my_cars_page_options
    assert new_subscription_id != old_subscription.id
    assert "ON" in label


async def test_my_cars_pagination_mixes_on_and_off_cars(fx):
    """Явное требование: "pagination still works with ON + OFF" — 12
    автомобилей (>10, две страницы), часть ON, часть OFF после ручного
    выключения — все видны, ни один не выпадает из списка."""
    for i in range(12):
        await fx.service.add_car(
            telegram_user_id=1, telegram_chat_id=1, username="alice",
            first_name=None, last_name=None, car_number=f"CAR{i:04d}",
            today=_today(),
        )
    all_subs = fx.subscription_repository.list_by_user(1)
    # Выключаем половину.
    for sub in all_subs[:6]:
        fx.controller.handle_my_car_turn_off(sub.id, 0, telegram_user_id=1)

    page0 = await fx.controller.handle_text(texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username="alice")
    assert page0.my_cars_page == 0
    assert page0.my_cars_total_pages == 2
    assert len(page0.my_cars_page_options) == 10

    page1 = fx.controller.handle_my_cars_page(1, telegram_user_id=1)
    assert page1.my_cars_page == 1
    assert len(page1.my_cars_page_options) == 2

    all_ids = {sid for sid, _label in page0.my_cars_page_options} | {
        sid for sid, _label in page1.my_cars_page_options
    }
    assert all_ids == {s.id for s in all_subs}
    on_count = sum(
        1 for _sid, label in page0.my_cars_page_options + page1.my_cars_page_options if "ON" in label
    )
    off_count = sum(
        1 for _sid, label in page0.my_cars_page_options + page1.my_cars_page_options if "OFF" in label
    )
    assert on_count == 6
    assert off_count == 6


async def test_trusted_creator_can_check_and_toggle_delegated_subscription(trusted_fx):
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    [subscription] = trusted_fx.subscription_repository.list_managed_by_creator(_TRUSTED_ID)

    check_reply = await trusted_fx.controller.handle_check_now_choice(
        subscription.id, telegram_user_id=_TRUSTED_ID,
    )
    assert check_reply is not None

    off_reply = trusted_fx.controller.handle_my_car_turn_off(subscription.id, 0, telegram_user_id=_TRUSTED_ID)
    assert "выключен" in off_reply.text
    assert trusted_fx.subscription_repository.get(subscription.id).status == "stopped"


async def test_unrelated_user_cannot_check_or_toggle_delegated_subscription(trusted_fx):
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    [subscription] = trusted_fx.subscription_repository.list_managed_by_creator(_TRUSTED_ID)

    check_reply = await trusted_fx.controller.handle_check_now_choice(subscription.id, telegram_user_id=999999)
    assert check_reply is None

    open_reply = trusted_fx.controller.handle_my_car_open(subscription.id, 0, telegram_user_id=999999)
    assert open_reply is None


# ==== trusted-operator task-level admin (см. design report: пересмотр
# архитектуры — fine_monitoring_tasks = source of truth, subscription для
# этих трёх пунктов меню trusted-оператору НЕ требуется) ====


def _make_operator_task(fx, car_number="E911EE95", *, status="active") -> int:
    """Задача БЕЗ единой fine_monitoring_subscriptions строки — как
    исторические операторские автомобили на production (см. design
    report diagnosis: 1245 из 1248 задач без единой подписки)."""
    task = fx.task_repository.create(
        car_number=car_number, label=None,
        start_date=date(2026, 8, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-100999, created_by_user_id=111,
    )
    if status != "active":
        fx.task_repository.set_status(task.id, status)
    return task.id


async def test_trusted_my_cars_shows_task_without_any_subscription(trusted_fx):
    """Явное требование: trusted видит task без subscription — 📋 Мои
    авто показывает ВСЕ активные fine_monitoring_tasks, subscription не
    требуется вовсе."""
    _make_operator_task(trusted_fx, "E911EE95")

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    # Список — чистая inline keyboard (см. design report про переработку
    # экрана), номер машины теперь в trusted_tasks_page_options, не в тексте.
    assert any(car == "E911EE95" for _tid, car, _owner, _is_on in reply.trusted_tasks_page_options)
    assert trusted_fx.subscription_repository.list_by_user(_TRUSTED_ID) == []


async def test_trusted_my_cars_shows_all_tasks_operator_and_client_bot_and_off(trusted_fx):
    """Явное требование: trusted видит ВСЕ tasks — операторские И
    клиентские, независимо от scope, И независимо от статуса (см. design
    report про per-car ON/OFF toggle — completed/stopped теперь тоже
    попадают в список, просто как ⚪ OFF, а не скрываются вовсе, см.
    handle_trusted_task_toggle/trusted_tasks_page_options)."""
    _make_operator_task(trusted_fx, "E911EE95")
    client_task = trusted_fx.task_repository.create(
        car_number="M398YK763", label=None,
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
        telegram_chat_id=_TRUSTED_ID, created_by_user_id=_TRUSTED_ID,
        monitoring_scope="client_bot",
    )
    completed_id = _make_operator_task(trusted_fx, "COMPLETED1", status="completed")

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    # Список — чистая inline keyboard (см. design report), номера машин —
    # ТОЛЬКО в trusted_tasks_page_options, не в тексте сообщения.
    cars_shown = {car for _tid, car, _owner, _is_on in reply.trusted_tasks_page_options}
    assert "E911EE95" in cars_shown
    assert client_task.car_number in cars_shown
    assert "COMPLETED1" in cars_shown  # completed — теперь показывается как ⚪ OFF, не скрыт

    options_by_id = {
        task_id: (car_number, is_on)
        for task_id, car_number, _owner, is_on in reply.trusted_tasks_page_options
    }
    assert options_by_id[completed_id] == ("COMPLETED1", False)


async def test_ordinary_user_my_cars_never_shows_task_only_cars(fx):
    """Явное требование: ordinary user НЕ видит чужие/task-only cars —
    "Мои авто" для обычного пользователя остаётся строго
    subscription-based, задачи без подписки на него в принципе не влияют."""
    _make_operator_task(fx, "E911EE95")

    reply = await fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )

    assert "E911EE95" not in reply.text
    assert reply.text == texts.NO_CARS_TEXT


# ==== 📋 Мои авто — trusted-operator pagination (см. design report:
# hard cap "первые 50 из N" убран, доступны ВСЕ active tasks, 10 на
# страницу) ====


def _make_many_tasks(fx, count: int) -> list[str]:
    """count последовательных активных задач с уникальными номерами —
    порядок car_number соответствует порядку создания (и id ASC, см.
    design report: "стабильная сортировка")."""
    car_numbers = [f"CAR{i:04d}" for i in range(count)]
    for car_number in car_numbers:
        _make_operator_task(fx, car_number)
    return car_numbers


async def test_trusted_my_cars_paginates_250_active_tasks_into_25_pages(trusted_fx):
    """Явное требование: 250 active tasks → 25 страниц; hard cap "первые
    50" убран — доступны ВСЕ 250."""
    _make_many_tasks(trusted_fx, 250)

    reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.trusted_tasks_page == 0
    assert reply.trusted_tasks_total_pages == 25
    assert "Страница 1 из 25" in reply.text


def _cars_on_page(reply) -> list[str]:
    """Номера машин, показанные кнопками текущей страницы (см. design
    report про переработку "📋 Мои авто" в чистую inline keyboard —
    список больше НЕ дублируется текстом, единственный источник —
    trusted_tasks_page_options)."""
    return [car for _task_id, car, _owner, _is_on in reply.trusted_tasks_page_options]


def test_trusted_my_cars_shows_10_tasks_per_page(trusted_fx):
    # ORDER BY id DESC (см. root cause report "унифицировать оба
    # интерфейса" — недавно созданные задачи должны быть на ПЕРВЫХ
    # страницах) — новейшая задача первая, поэтому reversed(car_numbers).
    car_numbers = list(reversed(_make_many_tasks(trusted_fx, 250)))

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    shown = _cars_on_page(reply)
    assert len(shown) == 10
    assert shown == car_numbers[:10]


def test_trusted_my_cars_first_page_content(trusted_fx):
    car_numbers = list(reversed(_make_many_tasks(trusted_fx, 250)))

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    assert "Страница 1 из 25" in reply.text
    shown = _cars_on_page(reply)
    assert shown == car_numbers[:10]
    assert car_numbers[10] not in shown


def test_trusted_my_cars_middle_page_content(trusted_fx):
    car_numbers = list(reversed(_make_many_tasks(trusted_fx, 250)))

    reply = trusted_fx.controller.handle_trusted_tasks_page(12, telegram_user_id=_TRUSTED_ID)

    assert "Страница 13 из 25" in reply.text
    shown = _cars_on_page(reply)
    assert shown == car_numbers[120:130]
    assert car_numbers[119] not in shown
    assert car_numbers[130] not in shown


def test_trusted_my_cars_last_page_content_exact_multiple(trusted_fx):
    """250 = 25 * 10 — последняя страница ровно полная (проверяется
    отдельно от неполной последней страницы ниже)."""
    car_numbers = list(reversed(_make_many_tasks(trusted_fx, 250)))

    reply = trusted_fx.controller.handle_trusted_tasks_page(24, telegram_user_id=_TRUSTED_ID)

    assert "Страница 25 из 25" in reply.text
    assert _cars_on_page(reply) == car_numbers[240:250]


def test_trusted_my_cars_last_incomplete_page_content(trusted_fx):
    """205 задач, 10 на страницу — 21 страница, последняя неполная (5)."""
    car_numbers = list(reversed(_make_many_tasks(trusted_fx, 205)))

    reply = trusted_fx.controller.handle_trusted_tasks_page(20, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_tasks_total_pages == 21
    assert "Страница 21 из 21" in reply.text
    assert _cars_on_page(reply) == car_numbers[200:205]


def test_trusted_my_cars_list_text_has_no_car_details_anymore(trusted_fx):
    """Явное требование задачи: убрать из текста сообщения 📅 период и 🔎
    последнюю проверку каждой машины — теперь эта информация ТОЛЬКО в
    карточке машины (см. handle_trusted_task_open), список — чистый
    заголовок + пагинация."""
    _make_operator_task(trusted_fx, "H331HA763")

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    assert "H331HA763" not in reply.text
    assert "📅" not in reply.text
    assert "🔎" not in reply.text
    assert reply.text == f"{texts.TRUSTED_TASKS_HEADER}\nСтраница 1 из 1"


def test_trusted_my_cars_next_moves_forward_one_page(trusted_fx):
    _make_many_tasks(trusted_fx, 250)

    reply = trusted_fx.controller.handle_trusted_tasks_page(3, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_tasks_page == 3
    # Кнопка "Вперёд" в keyboards.trusted_tasks_page_keyboard кодирует page+1 —
    # здесь проверяем через сам ConversationController, что page+1 валиден.
    next_reply = trusted_fx.controller.handle_trusted_tasks_page(4, telegram_user_id=_TRUSTED_ID)
    assert next_reply.trusted_tasks_page == 4


def test_trusted_my_cars_back_moves_to_previous_page(trusted_fx):
    _make_many_tasks(trusted_fx, 250)

    reply = trusted_fx.controller.handle_trusted_tasks_page(3, telegram_user_id=_TRUSTED_ID)
    assert reply.trusted_tasks_page == 3

    back_reply = trusted_fx.controller.handle_trusted_tasks_page(2, telegram_user_id=_TRUSTED_ID)
    assert back_reply.trusted_tasks_page == 2


def test_trusted_my_cars_back_on_first_page_is_noop(trusted_fx):
    """Явное требование: первая страница — Back disabled/no-op (кламп к
    той же странице, а не отрицательная страница/ошибка)."""
    _make_many_tasks(trusted_fx, 250)

    reply = trusted_fx.controller.handle_trusted_tasks_page(-1, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_tasks_page == 0
    assert "Страница 1 из 25" in reply.text


def test_trusted_my_cars_next_on_last_page_is_noop(trusted_fx):
    """Явное требование: последняя страница — Next disabled/no-op (кламп
    к той же последней странице, а не IndexError/пустой список)."""
    _make_many_tasks(trusted_fx, 250)

    reply = trusted_fx.controller.handle_trusted_tasks_page(24, telegram_user_id=_TRUSTED_ID)
    next_reply = trusted_fx.controller.handle_trusted_tasks_page(25, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_tasks_page == next_reply.trusted_tasks_page == 24
    assert next_reply.text == reply.text


def test_trusted_my_cars_forged_wildly_out_of_range_page_clamps_safely(trusted_fx):
    """forged/out-of-range page — не ошибка, не пустая страница, просто
    ближайшая валидная (см. design report: "page из callback нельзя
    считать authorization")."""
    _make_many_tasks(trusted_fx, 250)

    huge = trusted_fx.controller.handle_trusted_tasks_page(999999, telegram_user_id=_TRUSTED_ID)
    very_negative = trusted_fx.controller.handle_trusted_tasks_page(-999999, telegram_user_id=_TRUSTED_ID)

    assert huge.trusted_tasks_page == 24
    assert very_negative.trusted_tasks_page == 0


def test_trusted_my_cars_single_page_when_few_tasks(trusted_fx):
    """Явное требование: корректно работать при количестве страниц 1."""
    _make_many_tasks(trusted_fx, 3)

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_tasks_total_pages == 1
    assert "Страница 1 из 1" in reply.text

    # Back и Next на единственной странице — оба no-op.
    back = trusted_fx.controller.handle_trusted_tasks_page(-1, telegram_user_id=_TRUSTED_ID)
    forward = trusted_fx.controller.handle_trusted_tasks_page(1, telegram_user_id=_TRUSTED_ID)
    assert back.trusted_tasks_page == forward.trusted_tasks_page == 0


def test_ordinary_user_does_not_get_trusted_tasks_pagination(fx):
    """Явное требование: ordinary users этот task-level список не
    получают — forged page callback с их telegram_user_id отклоняется."""
    _make_many_tasks(fx, 250)

    reply = fx.controller.handle_trusted_tasks_page(0, telegram_user_id=1)

    assert reply is None


async def test_ordinary_user_my_cars_menu_label_never_paginates(fx):
    """Регрессия: обычный пользователь при нажатии "Мои авто" не получает
    ни одного из trusted-полей ответа."""
    reply = await fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )

    assert reply.trusted_tasks_page is None
    assert reply.trusted_tasks_total_pages is None


# ==== manager-facing "📋 Мои авто" ON/OFF + "▶️ Продолжить мониторинг"
# (см. design report про per-car monitoring toggle; выбора 15/30/90 дней
# больше нет — см. задачу "убрать выбор срока мониторинга") ====


async def test_trusted_my_cars_shows_on_off_button_next_to_each_car(trusted_fx):
    """1. Manager видит рядом с каждой машиной ON/OFF — trusted_tasks_page_
    options несёт (task_id, car_number, is_on) на каждую задачу страницы."""
    on_id = _make_operator_task(trusted_fx, "M295YB196")
    off_id = _make_operator_task(trusted_fx, "A123AA180", status="stopped")

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    options_by_id = {tid: (car, is_on) for tid, car, _owner, is_on in reply.trusted_tasks_page_options}
    assert options_by_id[on_id] == ("M295YB196", True)
    assert options_by_id[off_id] == ("A123AA180", False)


def test_trusted_my_cars_renders_exact_labels_from_the_task(trusted_fx):
    """Точные labels (дата окончания на правой кнопке больше не
    показывается — см. задачу "убрать выбор срока мониторинга"):
    ON:  left = "Y111CA18",  right = "🟢"
    OFF: left = "B641XE89",  right = "⚪"
    Сквозной тест — реальная задача в БД -> controller -> реальная
    keyboards.trusted_tasks_page_keyboard(), а не только сырые данные.
    Задача со старым сроком (2026-12-20) показывается так же, как
    бессрочная."""
    on_task = trusted_fx.task_repository.create(
        car_number="Y111CA18", label=None,
        start_date=date(2026, 6, 20), end_date=date(2026, 12, 20),
        telegram_chat_id=-100999, created_by_user_id=111,
    )
    off_task = trusted_fx.task_repository.create(
        car_number="B641XE89", label=None,
        start_date=date(2026, 2, 8), end_date=date(2026, 8, 8),
        telegram_chat_id=-100999, created_by_user_id=111,
    )
    trusted_fx.task_repository.set_status(off_task.id, "stopped")

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)
    keyboard = trusted_tasks_page_keyboard(
        reply.trusted_tasks_page_options, page=0, total_pages=reply.trusted_tasks_total_pages,
    )
    rows_by_open_callback = {row[0].data: row for row in keyboard}

    on_row = rows_by_open_callback[encode_trusted_task_open_callback(on_task.id, 0)]
    off_row = rows_by_open_callback[encode_trusted_task_open_callback(off_task.id, 0)]
    assert (on_row[0].text, on_row[1].text, on_row[2].text) == ("Y111CA18", "—", "🟢")
    assert (off_row[0].text, off_row[1].text, off_row[2].text) == ("B641XE89", "—", "⚪")


def test_trusted_task_state_matches_real_monitoring_status(trusted_fx):
    """2. Состояние ON/OFF соответствует реальному monitoring state —
    'active' -> ON, 'stopped'/'completed' -> OFF."""
    active_id = _make_operator_task(trusted_fx, "AA001AA")
    stopped_id = _make_operator_task(trusted_fx, "BB002BB", status="stopped")
    completed_id = _make_operator_task(trusted_fx, "CC003CC", status="completed")

    reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)
    options_by_id = {tid: is_on for tid, _car, _owner, is_on in reply.trusted_tasks_page_options}

    assert options_by_id[active_id] is True
    assert options_by_id[stopped_id] is False
    assert options_by_id[completed_id] is False


def test_trusted_task_open_shows_car_detail_card(trusted_fx):
    """Кнопка-номер машины в списке открывает карточку с ON-OFF — вместо
    даты окончания "🟢 Мониторинг активен" (см. задачу "убрать выбор срока
    мониторинга"), даже у задачи со старым сроком."""
    task_id = _make_operator_task(trusted_fx, "H331HA763")

    reply = trusted_fx.controller.handle_trusted_task_open(task_id, 0, telegram_user_id=_TRUSTED_ID)

    assert reply.trusted_task_detail_id == task_id
    assert reply.trusted_task_detail_page == 0
    assert f"🚗 {format_plate_for_telegram('H331HA763')}" in reply.text
    assert texts.MONITORING_ACTIVE_LINE in reply.text
    assert "📅" not in reply.text
    assert "31.12.2026" not in reply.text
    assert "🔎 Ещё не проверялась" in reply.text


def test_trusted_task_open_shows_off_status_and_last_check(trusted_fx):
    task_id = _make_operator_task(trusted_fx, "A123AA180", status="stopped")
    trusted_fx.task_repository.record_check_result(task_id, last_check_status="ok", last_error=None)

    reply = trusted_fx.controller.handle_trusted_task_open(task_id, 0, telegram_user_id=_TRUSTED_ID)

    assert texts.MONITORING_OFF_LINE in reply.text
    assert "🔎 Последняя проверка:" in reply.text


def test_trusted_task_open_missing_task_returns_none(trusted_fx):
    reply = trusted_fx.controller.handle_trusted_task_open(999999, 0, telegram_user_id=_TRUSTED_ID)
    assert reply is None


def test_trusted_task_open_rejects_non_trusted_user(fx):
    task_id = _make_operator_task(fx, "H331HA763")
    reply = fx.controller.handle_trusted_task_open(task_id, 0, telegram_user_id=1)
    assert reply is None


def test_trusted_task_open_of_one_car_does_not_affect_another(trusted_fx):
    """Открытие карточки — read-only, не может повлиять ни на эту, ни на
    другую машину."""
    car_a = _make_operator_task(trusted_fx, "M295YB196")
    car_b = _make_operator_task(trusted_fx, "C196BA250", status="stopped")

    trusted_fx.controller.handle_trusted_task_open(car_a, 0, telegram_user_id=_TRUSTED_ID)

    assert trusted_fx.task_repository.get(car_a).status == "active"
    assert trusted_fx.task_repository.get(car_b).status == "stopped"


def test_trusted_task_toggle_on_turns_off_and_shows_continue_screen(trusted_fx):
    """3. ON → нажатие → OFF: handle_trusted_task_toggle на активной задаче
    выключает мониторинг и показывает экран "▶️ Продолжить мониторинг"."""
    task_id = _make_operator_task(trusted_fx, "M295YB196")

    reply = trusted_fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED_ID)

    assert trusted_fx.task_repository.get(task_id).status == "stopped"
    assert reply.trusted_task_off_id == task_id
    assert reply.trusted_task_off_page == 0
    assert format_plate_for_telegram("M295YB196") in reply.text
    assert texts.MONITORING_OFF_LINE in reply.text


def test_trusted_task_toggle_off_opens_continue_screen_without_changing_state(trusted_fx):
    """4. OFF → открывается "Продолжить мониторинг" — нажатие ⚪ OFF (уже
    выключенной задачи) НЕ меняет её статус, просто показывает тот же
    экран."""
    task_id = _make_operator_task(trusted_fx, "A123AA180", status="stopped")

    reply = trusted_fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED_ID)

    assert trusted_fx.task_repository.get(task_id).status == "stopped"
    assert reply.trusted_task_off_id == task_id
    assert texts.MONITORING_OFF_LINE in reply.text
    # Подтверждение выключения ("⏸ Мониторинг ... выключен.") НЕ должно
    # появляться — статус не менялся этим вызовом.
    assert "⏸" not in reply.text


@pytest.mark.parametrize("status", ["stopped", "completed"])
def test_trusted_task_continue_turns_on_unlimited_and_returns_to_list(trusted_fx, status):
    """5. "▶️ Продолжить мониторинг" на OFF-экране включает мониторинг
    сразу и бессрочно — выбора 15/30/90 дней больше нет (см. задачу "убрать
    выбор срока мониторинга"); менеджер возвращается в "📋 Мои авто", где
    машина уже 🟢."""
    task_id = _make_operator_task(trusted_fx, "M295YB196", status=status)
    today = _today()

    reply = trusted_fx.controller.handle_trusted_task_continue(task_id, 0, telegram_user_id=_TRUSTED_ID)

    task = trusted_fx.task_repository.get(task_id)
    assert task.status == "active"
    assert task.start_date == today
    assert task.end_date == UNLIMITED_END_DATE
    assert reply.text.startswith(f"✅ Мониторинг {format_plate_for_telegram('M295YB196')} включён")
    assert "дней" not in reply.text
    assert "До:" not in reply.text
    options_by_id = {tid: is_on for tid, _car, _owner, is_on in reply.trusted_tasks_page_options}
    assert options_by_id[task_id] is True

    # Рендерим РЕАЛЬНУЮ клавиатуру из тех же options, что вернул
    # controller: на зелёной кнопке нет даты.
    rendered_keyboard = trusted_tasks_page_keyboard(
        reply.trusted_tasks_page_options, page=reply.trusted_tasks_page, total_pages=reply.trusted_tasks_total_pages,
    )
    right_labels = {
        row[0].data: row[2].text
        for row in rendered_keyboard
        if decode_trusted_task_open_callback(row[0].data) is not None
    }
    assert right_labels[encode_trusted_task_open_callback(task_id, 0)] == "🟢"


async def test_trusted_task_continue_does_not_reactivate_client_subscriptions(trusted_fx):
    """Без исключения уже известных штрафов из рассылки (SubscriptionService
    без restored_history_excluder, как в этой фикстуре) ▶️ менеджера
    включает только саму задачу: подписки клиентов, остановленные вместе с
    ней, остаются выключенными. Восстановление подписок, отключённых ⛔
    менеджера, — см. tests/test_georgia_manager_resume_subscriptions.py."""
    trusted_fx.user_repository.upsert(
        TelegramUserInfo(user_id=777, username="real_owner", first_name=None, last_name=None)
    )
    outcome = await trusted_fx.service.add_delegated_car(
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        owner_username="real_owner", car_number="M295YB196", today=_today(),
    )
    trusted_fx.controller.handle_trusted_task_toggle(outcome.task.id, 0, telegram_user_id=_TRUSTED_ID)
    assert trusted_fx.subscription_repository.get(outcome.subscription.id).status == "stopped"

    trusted_fx.controller.handle_trusted_task_continue(outcome.task.id, 0, telegram_user_id=_TRUSTED_ID)

    assert trusted_fx.task_repository.get(outcome.task.id).status == "active"
    assert trusted_fx.subscription_repository.get(outcome.subscription.id).status == "stopped"


def test_trusted_task_back_from_continue_screen_returns_to_my_cars_list(trusted_fx):
    """12b. Ещё один "⬅️ Назад" с OFF-экрана возвращает в "📋 Мои авто" —
    keyboards.py::trusted_task_off_keyboard кодирует его через
    encode_trusted_tasks_page_callback(page), т.е. handle_trusted_tasks_page
    на той же странице."""
    task_id = _make_operator_task(trusted_fx, "A123AA180", status="stopped")

    list_reply = trusted_fx.controller.handle_trusted_tasks_page(0, telegram_user_id=_TRUSTED_ID)

    assert list_reply.trusted_tasks_page == 0
    assert any(tid == task_id for tid, _car, _owner, _is_on in list_reply.trusted_tasks_page_options)


def test_trusted_task_toggle_of_one_car_does_not_affect_another(trusted_fx):
    """13. Изменение одной машины не влияет на остальные."""
    car_a = _make_operator_task(trusted_fx, "M295YB196")
    car_b = _make_operator_task(trusted_fx, "C196BA250")

    trusted_fx.controller.handle_trusted_task_toggle(car_a, 0, telegram_user_id=_TRUSTED_ID)

    assert trusted_fx.task_repository.get(car_a).status == "stopped"
    assert trusted_fx.task_repository.get(car_b).status == "active"


def test_trusted_task_toggle_missing_task_returns_none(trusted_fx):
    reply = trusted_fx.controller.handle_trusted_task_toggle(999999, 0, telegram_user_id=_TRUSTED_ID)
    assert reply is None


def test_trusted_task_continue_missing_task_returns_none(trusted_fx):
    reply = trusted_fx.controller.handle_trusted_task_continue(999999, 0, telegram_user_id=_TRUSTED_ID)
    assert reply is None


def test_ordinary_user_cannot_use_trusted_task_toggle(fx):
    """14a. Обычный пользователь не получает доступ к manager-only ON/OFF
    (is_trusted() перепроверяется заново — не влияет на обычный UX)."""
    task_id = _make_operator_task(fx, "M295YB196")

    assert fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=1) is None
    assert fx.controller.handle_trusted_task_continue(task_id, 0, telegram_user_id=1) is None
    # Задача не должна была измениться ни одним из отклонённых вызовов.
    assert fx.task_repository.get(task_id).status == "active"


async def test_ordinary_user_my_cars_ux_unchanged_by_manager_toggle_feature(fx):
    """14b. Регрессия: car-centric "📋 Мои авто" обычного пользователя (ON/
    OFF/Delete через SubscriptionService.turn_on_car/turn_off_car/
    delete_car) не затронут — эти carts/кнопки продолжают работать через
    ПРЕЖНИЙ, subscription-based путь, никак не связанный с task-level
    manager toggle."""
    outcome = await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196",
        today=date(2026, 9, 3),
    )

    reply = await fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )

    assert reply.trusted_tasks_page is None
    assert reply.trusted_tasks_page_options is None
    assert reply.my_cars_page_options is not None
    assert reply.my_cars_page_options[0][0] == outcome.subscription.id


async def test_trusted_check_now_asks_for_car_number_not_a_list(trusted_fx):
    """Явное требование: trusted 🔎 Проверить сейчас сразу просит ввести
    номер — НИКАКОГО списка автомобилей вообще, даже если активные задачи
    существуют."""
    _make_operator_task(trusted_fx, "E911EE95")

    reply = await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.text == texts.CAR_NUMBER_PROMPT
    assert reply.trusted_stop_options is None
    assert reply.check_now_options is None
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_TRUSTED_CHECK_NOW_CAR_NUMBER


async def test_trusted_check_now_works_for_task_without_subscription(trusted_fx):
    """Явное требование: trusted Check Now по номеру работает для task
    без subscription — реальный FineCheckService.check_task()."""
    _make_operator_task(trusted_fx, "E911EE95")

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    check_reply = await trusted_fx.controller.handle_text(
        "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert format_plate_for_telegram("E911EE95") in check_reply.text
    assert "неоплаченных штрафов нет." in check_reply.text
    assert trusted_fx.subscription_repository.list_by_user(_TRUSTED_ID) == []
    # Диалог завершён — state очищен.
    assert trusted_fx.conversation_state_repository.get(_TRUSTED_ID) is None


async def test_trusted_check_now_normalizes_car_number_input(trusted_fx):
    """Явное требование: номер нормализуется существующим механизмом —
    разные написания одного и того же номера находят ту же задачу."""
    _make_operator_task(trusted_fx, "E911EE95")

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    check_reply = await trusted_fx.controller.handle_text(
        "e911ee95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert format_plate_for_telegram("E911EE95") in check_reply.text


async def test_trusted_check_now_can_find_car_beyond_old_first_50_limit(trusted_fx):
    """Регрессия на прежний hard cap "первые 50" — Check Now по номеру
    находит машину независимо от её позиции/id среди активных задач
    (60-я созданная задача — заведомо за пределами прежнего лимита в 50)."""
    for i in range(59):
        _make_operator_task(trusted_fx, f"CAR{i:04d}")
    _make_operator_task(trusted_fx, "E911EE95")  # 60-я по счёту задача

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    check_reply = await trusted_fx.controller.handle_text(
        "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert format_plate_for_telegram("E911EE95") in check_reply.text
    # "не найден в активном мониторинге" (task-level 404) — НЕ "штрафов не
    # найдено" (0 fines, штатный manual-check результат для задачи,
    # которая реально существует и была найдена) — эти два разных смысла
    # умышленно похожи текстуально, поэтому сверяем маркер конкретной
    # not-found ошибки ("❌"), а не расплывчатую подстроку "не найден".
    assert "❌" not in check_reply.text


def _make_expired_operator_task(fx, car_number: str, today: date) -> int:
    """Production-репро "O111KO26 / О111КО26": task completed, end_date в
    прошлом (см. диагностику задачи "expired Georgia Check Now UX")."""
    task_id = _make_operator_task(fx, car_number, status="completed")
    fx.task_repository.return_to_active_monitoring(
        task_id, start_date=today - timedelta(days=100), end_date=today - timedelta(days=30),
    )
    fx.task_repository.set_status(task_id, "completed")
    return task_id


async def test_trusted_check_now_unknown_plate_starts_one_off_check_without_creating_anything(trusted_fx):
    """Номер без единой задачи (см. задачу "GE-2") — вместо прежнего "не
    найден" разовая проверка без сохранения: контроллер отдаёт маркер для
    handlers.py, шаг ввода номера остаётся активным, пока проверка идёт,
    и ничего автоматически не добавляется."""
    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    reply = await trusted_fx.controller.handle_text(
        "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.trusted_one_off_plate == "E911EE95"
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_TRUSTED_CHECK_NOW_CAR_NUMBER

    result = await trusted_fx.controller.handle_trusted_one_off_check(
        "E911EE95", telegram_user_id=_TRUSTED_ID, chat_id=_TRUSTED_ID,
    )

    assert "неоплаченных штрафов нет." in result.text
    assert texts.ONE_OFF_CHECK_NOT_SAVED_LINE in result.text
    assert [label for row in result.inline_buttons for label, _ in row] == [
        texts.TRUSTED_ONE_OFF_ANOTHER_LABEL, texts.TRUSTED_ONE_OFF_ADD_LABEL,
    ]
    assert trusted_fx.conversation_state_repository.get(_TRUSTED_ID) is None
    assert trusted_fx.task_repository.list_by_car_number("E911EE95") == []
    assert trusted_fx.subscription_repository.list_by_car_number("E911EE95") == []


async def test_trusted_check_now_expired_task_plate_gets_one_off_check_with_resume_button(trusted_fx):
    """Старая (completed) задача (см. задачу "GE-2", решение 2) — вместо
    прежней карточки "мониторинг завершён" сразу разовая проверка без
    сохранения: хвост "⚪ Мониторинг по-прежнему выключен." (без даты — см.
    задачу "убрать выбор срока мониторинга"), кнопки "▶️ Продолжить
    мониторинг" (существующий callback) и "🔎 Проверить другой номер";
    сама задача не меняется."""
    today = _today()
    task_id = _make_expired_operator_task(trusted_fx, "O111KO26", today)
    before = trusted_fx.task_repository.get(task_id)

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    reply = await trusted_fx.controller.handle_text(
        "O111KO26", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    assert reply.trusted_one_off_plate == "O111KO26"

    result = await trusted_fx.controller.handle_trusted_one_off_check(
        "O111KO26", telegram_user_id=_TRUSTED_ID, chat_id=_TRUSTED_ID,
    )

    expired_on = today - timedelta(days=30)
    assert "неоплаченных штрафов нет." in result.text
    assert result.text.endswith(texts.MONITORING_STILL_OFF_LINE)
    assert expired_on.strftime("%d.%m.%Y") not in result.text
    [[resume], [another]] = result.inline_buttons
    assert resume[0] == texts.TRUSTED_RESUME_MONITORING_LABEL
    assert decode_trusted_task_continue_callback(resume[1]) == (task_id, 0)
    assert another[0] == texts.TRUSTED_ONE_OFF_ANOTHER_LABEL
    assert result.show_main_menu is False  # свои кнопки, не main menu
    assert trusted_fx.task_repository.get(task_id) == before


async def test_trusted_check_now_manually_stopped_task_plate_says_monitoring_still_off(trusted_fx):
    """stopped ДО истечения end_date — тот же хвост "по-прежнему выключен",
    что и у completed: дат и сроков в нём больше нет."""
    today = _today()
    task_id = _make_operator_task(trusted_fx, "E911EE95")
    trusted_fx.task_repository.return_to_active_monitoring(
        task_id, start_date=today - timedelta(days=10), end_date=today + timedelta(days=20),
    )
    trusted_fx.task_repository.set_status(task_id, "stopped")

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    reply = await trusted_fx.controller.handle_text(
        "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    result = await trusted_fx.controller.handle_trusted_one_off_check(
        reply.trusted_one_off_plate, telegram_user_id=_TRUSTED_ID, chat_id=_TRUSTED_ID,
    )

    still_valid_until = today + timedelta(days=20)
    assert result.text.endswith(texts.MONITORING_STILL_OFF_LINE)
    assert still_valid_until.strftime("%d.%m.%Y") not in result.text
    assert decode_trusted_task_continue_callback(result.inline_buttons[0][0][1]) == (task_id, 0)


async def test_trusted_check_now_plate_normalized_from_cyrillic_input(trusted_fx):
    """"O111KO26 / О111КО26" — ввод кириллицей нормализуется тем же
    normalize_car_number(), разовая проверка идёт по латинскому номеру."""
    _make_expired_operator_task(trusted_fx, "O111KO26", _today())

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    reply = await trusted_fx.controller.handle_text(
        "О111КО26", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,  # Cyrillic О/К
    )

    assert reply.trusted_one_off_plate == "O111KO26"


async def test_trusted_check_now_plate_normalized_from_spaces_and_hyphens(trusted_fx):
    _make_expired_operator_task(trusted_fx, "O111KO26", _today())

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    reply = await trusted_fx.controller.handle_text(
        "O 111-KO-26", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.trusted_one_off_plate == "O111KO26"


async def test_trusted_one_off_result_plate_bold_but_callbacks_raw(trusted_fx):
    """Отображение через format_plate_for_telegram() (жирные буквы), а в
    callback_data — никакого markdown: "▶️ Продолжить мониторинг" строится
    из task_id, "🔎 Проверить другой номер" без payload."""
    _make_expired_operator_task(trusted_fx, "O111KO26", _today())

    result = await trusted_fx.controller.handle_trusted_one_off_check("O111KO26", telegram_user_id=_TRUSTED_ID)

    assert format_plate_for_telegram("O111KO26") in result.text
    assert "O111KO26" not in result.text  # только жирная форма, не "голый" номер
    for row in result.inline_buttons:
        for _label, data in row:
            assert b"O111KO26" not in data
            assert b"**" not in data


async def test_trusted_check_now_uses_existing_dedup(tmp_path):
    """Тот же дедуп/detected_fines, что и везде — второй "Проверить
    сейчас" по тому же номеру без новых штрафов от провайдера не создаёт
    дубликат и не считает уже виденный штраф новым, но (см. задачу про
    UX manual check) ВСЁ РАВНО показывает его trusted-оператору — 🔎
    отражает текущее состояние машины, а не только delta."""
    fixture = _Fixture(
        tmp_path, records_by_car={"E911EE95": [_record(car_number="E911EE95")]},
        trusted_operator_user_ids={_TRUSTED_ID},
    )
    try:
        _make_operator_task(fixture, "E911EE95")

        await fixture.controller.handle_text(
            texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
        )
        first = await fixture.controller.handle_text(
            "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
        )
        assert "🚨 Обнаружен штраф" in first.text
        assert "📄 Штраф №: AB123456" in first.text
        assert first.cta_buttons is None  # trusted-оператор — без коммерческих кнопок

        await fixture.controller.handle_text(
            texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
        )
        second = await fixture.controller.handle_text(
            "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
        )
        assert "новых штрафов нет" not in second.text
        assert "🚨 Обнаружен штраф" in second.text
        assert "📄 Штраф №: AB123456" in second.text
        assert second.cta_buttons is None

        [only_row] = fixture.detected_fine_repository.list_by_car_number("E911EE95")
        assert only_row is not None  # ни одной лишней строки не создано
    finally:
        fixture.close()


async def test_trusted_check_now_invalid_format_stays_on_same_step(trusted_fx):
    """Невалидный формат номера — остаёмся на этом же шаге (тот же UX,
    что и у self-service Add Car), не показывается "не найден"."""
    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    reply = await trusted_fx.controller.handle_text(
        "!!", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert "❌" in reply.text
    assert "не найден" not in reply.text
    state = trusted_fx.conversation_state_repository.get(_TRUSTED_ID)
    assert state.step == STEP_AWAITING_TRUSTED_CHECK_NOW_CAR_NUMBER


async def test_ordinary_user_check_now_still_subscription_scoped(fx):
    """Регрессия: обычный пользователь при 🔎 Проверить сейчас по-прежнему
    видит список СВОИХ подписок (а не просьбу ввести номер) — Check Now
    для ordinary user не менялся вовсе."""
    await fx.service.add_car(
        telegram_user_id=1, telegram_chat_id=1, username="alice",
        first_name=None, last_name=None, car_number="M295YB196", today=_today(),
    )

    reply = await fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=1, telegram_user_id=1, username="alice",
    )

    assert reply.text == texts.CHECK_NOW_PICK_PROMPT
    assert reply.check_now_options is not None
    [(subscription_id, car_number)] = reply.check_now_options
    assert car_number == "M295YB196"


async def test_ordinary_user_cannot_reach_trusted_check_now_step_by_forging_state(fx):
    """Явное требование: ordinary user не может получить task-level Check
    Now даже если бы каким-то образом оказался на этом шаге состояния —
    is_trusted() перепроверяется по РЕАЛЬНОМУ telegram_user_id независимо
    от того, что записано в conversation_state."""
    _make_operator_task(fx, "E911EE95")
    fx.conversation_state_repository.set(
        chat_id=1, telegram_user_id=1, step=STEP_AWAITING_TRUSTED_CHECK_NOW_CAR_NUMBER,
    )

    reply = await fx.controller.handle_text("E911EE95", chat_id=1, telegram_user_id=1, username=None)

    assert reply.text == texts.CALLBACK_NOT_AUTHORIZED_TEXT
    assert reply.show_main_menu is True


# ==== "🔎 Проверить разово" на старых карточках "мониторинг завершён/
# выключен" (см. задачу "expired Georgia Check Now UX"; карточку бот больше
# не показывает, но кнопки остались в истории чатов) — теперь разовая
# проверка без сохранения (см. задачу "GE-2", решение 2) ====


async def test_trusted_check_now_once_works_for_completed_task(tmp_path):
    """Реальная police.ge-проверка даже для completed задачи — теперь
    без сохранения, с хвостом "мониторинг по-прежнему выключен" и кнопкой
    "▶️ Продолжить мониторинг" этой задачи."""
    fixture = _Fixture(
        tmp_path, records_by_car={"O111KO26": [_record(car_number="O111KO26", fingerprint="fp-once")]},
        trusted_operator_user_ids={_TRUSTED_ID},
    )
    try:
        task_id = _make_expired_operator_task(fixture, "O111KO26", _today())

        reply = await fixture.controller.handle_trusted_check_now_once(task_id, telegram_user_id=_TRUSTED_ID)

        assert "🚨 Обнаружен штраф" in reply.text
        assert texts.MONITORING_STILL_OFF_LINE in reply.text
        [[resume], [another]] = reply.inline_buttons
        assert decode_trusted_task_continue_callback(resume[1]) == (task_id, 0)
        assert another[0] == texts.TRUSTED_ONE_OFF_ANOTHER_LABEL
    finally:
        fixture.close()


async def test_trusted_check_now_once_works_for_stopped_task(trusted_fx):
    task_id = _make_operator_task(trusted_fx, "E911EE95", status="stopped")

    reply = await trusted_fx.controller.handle_trusted_check_now_once(task_id, telegram_user_id=_TRUSTED_ID)

    assert "неоплаченных штрафов нет." in reply.text


async def test_trusted_check_now_once_does_not_change_status_or_dates(trusted_fx):
    """КРИТИЧНО (см. задачу п.3) — разовая проверка не включает
    мониторинг, не продлевает срок, не создаёт новую задачу/подписку."""
    task_id = _make_operator_task(trusted_fx, "E911EE95", status="completed")
    before = trusted_fx.task_repository.get(task_id)

    await trusted_fx.controller.handle_trusted_check_now_once(task_id, telegram_user_id=_TRUSTED_ID)

    after = trusted_fx.task_repository.get(task_id)
    assert after.status == "completed"
    assert after.start_date == before.start_date
    assert after.end_date == before.end_date
    assert len(trusted_fx.task_repository.list_by_car_number("E911EE95")) == 1
    assert trusted_fx.subscription_repository.list_by_car_number("E911EE95") == []


async def test_trusted_check_now_once_does_not_persist_fines_or_touch_task(tmp_path):
    """Решение 2 задачи "GE-2" — раньше эта кнопка писала в старую задачу
    и в detected_fines (через check_task), теперь разовая проверка БЕЗ
    сохранения: штраф показан, но в detected_fines ни одной строки и
    задача не изменилась — значит, и уведомлению нечего отправлять, а
    если номер позже поставят на мониторинг, штраф будет найден как новый."""
    fixture = _Fixture(
        tmp_path, records_by_car={"E911EE95": [_record(car_number="E911EE95", fingerprint="fp-once-new")]},
        trusted_operator_user_ids={_TRUSTED_ID},
    )
    try:
        task_id = _make_operator_task(fixture, "E911EE95", status="stopped")
        before = fixture.task_repository.get(task_id)

        reply = await fixture.controller.handle_trusted_check_now_once(task_id, telegram_user_id=_TRUSTED_ID)

        assert "📄 Штраф №: AB123456" in reply.text
        assert fixture.detected_fine_repository.list_by_car_number("E911EE95") == []
        assert fixture.task_repository.get(task_id) == before
    finally:
        fixture.close()


async def test_trusted_check_now_once_missing_task_returns_failure(trusted_fx):
    reply = await trusted_fx.controller.handle_trusted_check_now_once(999999, telegram_user_id=_TRUSTED_ID)
    assert reply is None


async def test_ordinary_user_cannot_use_trusted_check_now_once(tmp_path):
    """П.6 задачи — все новые callbacks (включая "🔎 Проверить разово")
    должны заново проверять is_trusted() по РЕАЛЬНОМУ telegram_user_id,
    независимо от того, что task_id в callback_data валиден и публичен."""
    fixture = _Fixture(
        tmp_path, records_by_car={"E911EE95": [_record(car_number="E911EE95", fingerprint="fp-forged")]},
    )
    try:
        task_id = _make_operator_task(fixture, "E911EE95", status="completed")

        reply = await fixture.controller.handle_trusted_check_now_once(task_id, telegram_user_id=1)

        assert reply is None
        assert fixture.task_repository.get(task_id).status == "completed"
        assert fixture.detected_fine_repository.list_by_car_number("E911EE95") == []
    finally:
        fixture.close()


def _set_last_successful_checked_at(task_repository, task_id: int, iso_timestamp: str) -> None:
    """Тот же приём, что и в tests/test_debt_refresh_service.py — прямая
    запись в БД, т.к. record_successful_check() пишет CURRENT_TIMESTAMP и
    не позволяет детерминированно выставить "какая задача свежее"."""
    task_repository._conn.execute(
        "UPDATE fine_monitoring_tasks SET last_successful_checked_at = ? WHERE id = ?",
        (iso_timestamp, task_id),
    )
    task_repository._conn.commit()


async def test_trusted_check_now_once_multiple_historical_tasks_touches_none_resumes_representative(tmp_path):
    """Несколько исторических задач на один car_number: разовая проверка
    без сохранения не трогает НИ одну из них, а "▶️ Продолжить
    мониторинг" ведёт к детерминированному representative (freshest
    last_successful_checked_at, tie-break — больший id)."""
    fixture = _Fixture(
        tmp_path, records_by_car={"OO015OO": [_record(car_number="OO015OO", fingerprint="fp-group")]},
        trusted_operator_user_ids={_TRUSTED_ID},
    )
    try:
        older_id = _make_operator_task(fixture, "OO015OO", status="completed")
        newer_id = fixture.task_repository.create(
            car_number="OO015OO", label=None, start_date=date(2026, 1, 1), end_date=date(2026, 7, 1),
            telegram_chat_id=-100999, created_by_user_id=111,
        ).id
        fixture.task_repository.set_status(newer_id, "completed")
        _set_last_successful_checked_at(fixture.task_repository, older_id, "2026-09-26T10:00:00+00:00")
        _set_last_successful_checked_at(fixture.task_repository, newer_id, "2026-09-26T11:00:00+00:00")

        representative = fixture.service.find_representative_task_for_inactive_car("OO015OO")
        assert representative.id == newer_id

        before_older = fixture.task_repository.get(older_id)
        before_newer = fixture.task_repository.get(newer_id)
        reply = await fixture.controller.handle_trusted_check_now_once(older_id, telegram_user_id=_TRUSTED_ID)
        assert "🚨 Обнаружен штраф" in reply.text

        assert fixture.task_repository.get(older_id) == before_older
        assert fixture.task_repository.get(newer_id) == before_newer
        [[resume], [_another]] = reply.inline_buttons
        assert decode_trusted_task_continue_callback(resume[1]) == (newer_id, 0)
    finally:
        fixture.close()


async def test_trusted_check_now_once_resume_flow_turns_monitoring_on_unlimited(trusted_fx):
    """"▶️ Продолжить мониторинг" под результатом разовой проверки
    использует ТУ ЖЕ resume_task_for_trusted_admin бизнес-логику, что и
    "📋 Мои авто" — никакой параллельной реализации, и включает мониторинг
    сразу, бессрочно (выбора 15/30/90 дней больше нет). Разовая проверка
    ДО возобновления ничего не включает и не мешает последующему явному
    возобновлению."""
    today = _today()
    task_id = _make_operator_task(trusted_fx, "E911EE95", status="completed")
    trusted_fx.task_repository.return_to_active_monitoring(
        task_id, start_date=today - timedelta(days=100), end_date=today - timedelta(days=30),
    )
    trusted_fx.task_repository.set_status(task_id, "completed")

    await trusted_fx.controller.handle_text(
        texts.CHECK_NOW_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    plate_reply = await trusted_fx.controller.handle_text(
        "E911EE95", chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )
    one_off = await trusted_fx.controller.handle_trusted_one_off_check(
        plate_reply.trusted_one_off_plate, telegram_user_id=_TRUSTED_ID, chat_id=_TRUSTED_ID,
    )
    [[resume], [_another]] = one_off.inline_buttons
    assert decode_trusted_task_continue_callback(resume[1]) == (task_id, 0)

    assert trusted_fx.task_repository.get(task_id).status == "completed"  # разовая проверка ничего не включила

    continue_reply = trusted_fx.controller.handle_trusted_task_continue(
        task_id, 0, telegram_user_id=_TRUSTED_ID,
    )

    resumed = trusted_fx.task_repository.get(task_id)
    assert resumed.status == "active"
    assert resumed.start_date == today
    assert resumed.end_date == UNLIMITED_END_DATE
    assert f"✅ Мониторинг {format_plate_for_telegram('E911EE95')} включён" in continue_reply.text
    # Никакой новой задачи/дубликата не создано.
    assert len(trusted_fx.task_repository.list_by_car_number("E911EE95")) == 1


async def test_trusted_stop_task_without_subscribers_shows_plain_confirm(trusted_fx):
    """Явное требование: trusted Stop task без subscribers — обычное
    подтверждение, без предупреждения про клиентов."""
    task_id = _make_operator_task(trusted_fx, "E911EE95")

    pick_reply = trusted_fx.controller.handle_trusted_stop_pick(task_id, telegram_user_id=_TRUSTED_ID)

    assert pick_reply is not None
    assert pick_reply.text == f"Остановить мониторинг для {format_plate_for_telegram('E911EE95')}?"
    assert pick_reply.trusted_stop_confirm_task_id == task_id
    assert pick_reply.trusted_stop_confirm_button_label == "⛔ Остановить"


async def test_trusted_stop_task_with_one_subscriber_shows_singular_warning(trusted_fx):
    """Явное требование: warning при active/pending subscribers —
    единственное число ("клиентом")."""
    task = trusted_fx.task_repository.create(
        car_number="M398YK763", label=None,
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
        telegram_chat_id=_TRUSTED_ID, created_by_user_id=_TRUSTED_ID,
        monitoring_scope="client_bot",
    )
    trusted_fx.subscription_repository.create(
        monitoring_task_id=task.id, car_number="M398YK763",
        telegram_user_id=777, telegram_chat_id=777, telegram_username="client_one",
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
    )

    pick_reply = trusted_fx.controller.handle_trusted_stop_pick(task.id, telegram_user_id=_TRUSTED_ID)

    assert pick_reply is not None
    assert "также отслеживается клиентом." in pick_reply.text
    assert "клиентами" not in pick_reply.text
    assert pick_reply.trusted_stop_confirm_button_label == "⛔ Остановить для всех"


async def test_trusted_stop_task_with_several_subscribers_shows_plural_warning(trusted_fx):
    """Явное требование: если клиентов несколько — текст должен корректно
    отражать это (множественное число)."""
    task = trusted_fx.task_repository.create(
        car_number="M398YK763", label=None,
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
        telegram_chat_id=_TRUSTED_ID, created_by_user_id=_TRUSTED_ID,
        monitoring_scope="client_bot",
    )
    trusted_fx.subscription_repository.create(
        monitoring_task_id=task.id, car_number="M398YK763",
        telegram_user_id=777, telegram_chat_id=777, telegram_username="client_one",
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
    )
    trusted_fx.subscription_repository.create_pending_claim(
        monitoring_task_id=task.id, car_number="M398YK763",
        owner_username_hint="client_two",
        created_by_telegram_user_id=_TRUSTED_ID, created_by_telegram_chat_id=_TRUSTED_CHAT_ID,
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
        claim_token="tok-1", claim_token_expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )

    pick_reply = trusted_fx.controller.handle_trusted_stop_pick(task.id, telegram_user_id=_TRUSTED_ID)

    assert pick_reply is not None
    assert "также отслеживается клиентами." in pick_reply.text
    assert pick_reply.trusted_stop_confirm_button_label == "⛔ Остановить для всех"


def test_trusted_stop_confirm_rechecks_authorization_and_task_state(trusted_fx):
    """Явное требование: final Stop повторно проверяет authorization — не
    только на pick-шаге, но и на самом confirm-callback (тот же принцип,
    что и у обычного stop_confirm)."""
    task_id = _make_operator_task(trusted_fx, "E911EE95")

    # Не-trusted (даже если он как-то узнал task_id) — отклонён.
    forged = trusted_fx.controller.handle_trusted_stop_confirm(task_id, telegram_user_id=999999)
    assert forged.text == texts.CALLBACK_NOT_AUTHORIZED_TEXT
    assert trusted_fx.task_repository.get(task_id).status == "active"  # ничего не изменилось

    stop_reply = trusted_fx.controller.handle_trusted_stop_confirm(task_id, telegram_user_id=_TRUSTED_ID)

    assert "остановлен" in stop_reply.text
    assert trusted_fx.task_repository.get(task_id).status == "stopped"


def test_trusted_stop_confirm_rejects_already_inactive_task(trusted_fx):
    """Задача уже не active (кто-то другой остановил её между pick и
    confirm, либо истёк период) — final Stop отклоняет, а не пытается
    остановить повторно."""
    task_id = _make_operator_task(trusted_fx, "E911EE95", status="completed")

    reply = trusted_fx.controller.handle_trusted_stop_confirm(task_id, telegram_user_id=_TRUSTED_ID)

    assert reply.text == texts.TRUSTED_STOP_FAILED_TEXT


async def test_forced_stop_does_not_leave_client_with_misleading_active_state(trusted_fx):
    """Явное требование: forced Stop не оставляет клиенту ложное состояние
    "мониторинг активен" — client-подписка, привязанная к принудительно
    остановленной задаче, должна перестать показываться клиенту как
    активная в его собственном "Мои авто"."""
    task = trusted_fx.task_repository.create(
        car_number="M398YK763", label=None,
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
        telegram_chat_id=_TRUSTED_ID, created_by_user_id=_TRUSTED_ID,
        monitoring_scope="client_bot",
    )
    trusted_fx.subscription_repository.create(
        monitoring_task_id=task.id, car_number="M398YK763",
        telegram_user_id=777, telegram_chat_id=777, telegram_username="client_one",
        start_date=date(2026, 9, 1), end_date=date(2027, 9, 1),
    )

    trusted_fx.controller.handle_trusted_stop_confirm(task.id, telegram_user_id=_TRUSTED_ID)

    client_reply = await trusted_fx.controller.handle_text(
        texts.MY_CARS_LABEL, chat_id=777, telegram_user_id=777, username="client_one",
    )
    [(_subscription_id, label)] = client_reply.my_cars_page_options
    assert "ON" not in label
    assert "OFF" in label
    # См. задачу "fix: allow manual checks for stopped Georgia cars" —
    # ПОСЛЕ этого фикса клиент по-прежнему МОЖЕТ вручную проверить свою
    # машину через 🔎, даже если её мониторинг был forced-stop'нут
    # trusted-оператором: OFF (независимо от того, кто его вызвал) значит
    # только "автоматический мониторинг выключен", а не "нельзя проверить
    # вручную" (см. AskUserQuestion в рамках этой задачи — сознательное
    # решение distinguish self-service OFF от forced-stop НЕ делать).
    [subscription] = trusted_fx.subscription_repository.list_by_user(777)
    assert (
        trusted_fx.service.get_actionable_subscription(subscription.id, telegram_user_id=777) is not None
    )  # get_actionable_subscription не фильтрует по статусу — это ожидаемо
    actionable = trusted_fx.service.list_actionable_subscriptions(777)
    assert [s.id for s in actionable] == [subscription.id]
    assert actionable[0].status == "stopped"


def test_unrelated_user_forged_task_id_rejected_for_stop_pick(trusted_fx):
    """Явное требование: unrelated user forged task_id rejected — не-
    trusted telegram_user_id, даже зная реальный task_id, получает None
    на stop-pick."""
    task_id = _make_operator_task(trusted_fx, "E911EE95")

    reply = trusted_fx.controller.handle_trusted_stop_pick(task_id, telegram_user_id=1)

    assert reply is None
    assert trusted_fx.task_repository.get(task_id).status == "active"


# ==== "📊 Статистика" — trusted-operator-only (см. design report) ====


def test_conversation_controller_is_trusted_reflects_configured_ids(trusted_fx, fx):
    """ConversationController.is_trusted() — публичная обёртка, которую
    reader/public_bot/handlers.py использует для
    main_menu_keyboard(include_statistics=...)."""
    assert trusted_fx.controller.is_trusted(_TRUSTED_ID) is True
    assert trusted_fx.controller.is_trusted(1) is False
    assert fx.controller.is_trusted(_TRUSTED_ID) is False  # обычный fx без trusted-списка


async def test_trusted_operator_sees_statistics(trusted_fx):
    """Trusted operator sees statistics — "📊 Статистика" возвращает
    реальную сводку, посчитанную BotStatisticsService."""
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=1, telegram_chat_id=1, telegram_username="alice",
    )
    trusted_fx.known_users_repository.record_seen(
        telegram_user_id=2, telegram_chat_id=2, telegram_username="bob",
    )
    task_id = _make_operator_task(trusted_fx, "E911EE95")
    sub = trusted_fx.subscription_repository.create(
        monitoring_task_id=task_id, car_number="E911EE95",
        telegram_user_id=3, telegram_chat_id=3, telegram_username="carol",
        start_date=date(2026, 9, 1), end_date=date(2026, 12, 1),
    )
    trusted_fx.subscription_repository.stop_by_owner_or_creator(sub.id, telegram_user_id=3)

    reply = await trusted_fx.controller.handle_text(
        texts.STATISTICS_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert "📊 Статистика бота" in reply.text
    assert "👥 Всего пользователей: 2" in reply.text
    # Числа подписок (здесь одна остановленная) в статистике не показываются.
    assert "Активных подписок" not in reply.text
    assert "Остановленных подписок" not in reply.text
    assert "🚨 Новых штрафов найдено сегодня: 0" in reply.text
    assert "\n\n\n" not in reply.text
    assert reply.show_main_menu is True


async def test_normal_user_cannot_invoke_statistics_action_directly(fx):
    """Явное требование задачи: "если обычный пользователь каким-то
    образом вручную вызовет соответствующий callback/action — вернуть
    безопасный отказ и ничего не показывать" — тот же текст, что и у
    кнопки (Telegram неотличим от реального нажатия ЛЮБОЙ reply-кнопки от
    пользователя, вручную напечатавшего тот же текст)."""
    fx.known_users_repository.record_seen(telegram_user_id=1, telegram_chat_id=1, telegram_username="alice")

    reply = await fx.controller.handle_text(
        texts.STATISTICS_LABEL, chat_id=1, telegram_user_id=1, username="alice",
    )

    assert reply.text == texts.MAIN_MENU_TEXT
    assert "Статистика" not in reply.text
    assert "Всего пользователей" not in reply.text
    assert reply.show_main_menu is True


async def test_normal_user_statistics_attempt_does_not_leak_real_numbers(fx):
    """Даже если реальные данные в БД существуют (пользователи/подписки),
    обычный пользователь при попытке вызвать статистику не должен увидеть
    ни одной цифры — полный отказ, а не urезанная/частичная сводка."""
    fx.known_users_repository.record_seen(telegram_user_id=1, telegram_chat_id=1, telegram_username=None)
    fx.known_users_repository.record_seen(telegram_user_id=2, telegram_chat_id=2, telegram_username=None)

    reply = await fx.controller.handle_text(
        texts.STATISTICS_LABEL, chat_id=1, telegram_user_id=1, username=None,
    )

    assert "2" not in reply.text


# ---- "🇹🇷 Штрафы Турции" (см. design report "унификация UI") ----


async def test_turkey_bot_link_label_returns_reply_with_show_turkey_bot_link(fx):
    """Штатный способ перехода для reply-кнопки — нажатие распознаётся
    как обычный текст (см. reader/public_bot/keyboards.py::
    main_menu_keyboard) и отвечает show_turkey_bot_link=True, ДОСТУПНО
    ВСЕМ пользователям одинаково (не trusted-gated)."""
    reply = await fx.controller.handle_text(
        texts.TURKEY_BOT_LINK_LABEL, chat_id=1, telegram_user_id=1, username="alice",
    )

    assert reply.text == texts.TURKEY_BOT_LINK_TEXT
    assert reply.show_turkey_bot_link is True
    assert reply.show_main_menu is False


async def test_turkey_bot_link_label_works_for_trusted_operator_too(trusted_fx):
    reply = await trusted_fx.controller.handle_text(
        texts.TURKEY_BOT_LINK_LABEL, chat_id=_TRUSTED_ID, telegram_user_id=_TRUSTED_ID, username=None,
    )

    assert reply.text == texts.TURKEY_BOT_LINK_TEXT
    assert reply.show_turkey_bot_link is True
