"""👤 Данные клиента (Turkey bot): Telegram-контакт клиента отдельно от имени
и от привязки к боту.

Контакт, который вводит менеджер, — только данные для менеджера: не доступ,
не привязка, не уведомления и не запрос клиенту. Привязка — только через
«📨 Пригласить клиента» и подтверждение клиентом. Ввод имени/Telegram не
переживает навигацию и истекает через 15 минут.

Настоящие репозитории поверх SQLite (tmp_path); проверки, уведомления и
события Telegram — фейки. Никаких HTTP/Telegram.
"""

import sqlite3
from datetime import timedelta
from decimal import Decimal

import pytest
from telethon import events

from reader.turkey_bot import texts
from reader.turkey_bot.handlers import _first_message_buttons, register
from reader.turkey_bot.keyboards import (
    CANCEL_CALLBACK_DATA,
    HELP_BACK_TO_MAIN_CALLBACK_DATA,
    client_invite_screen_keyboard,
    client_link_screen_keyboard,
    decode_client_link_callback,
    decode_manager_car_open_callback,
    encode_client_link_callback,
    encode_manager_car_open_callback,
    encode_manager_cars_page_callback,
)
from reader.turkey_bot.unified.models import ProviderStatus
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository
from reader.turkey_bot.validation import looks_like_telegram_login, normalize_client_telegram_username
from tests.test_turkey_client_linking import _CLIENT, _MANAGER, _OTHER, _PLATE, _T0, _Fixture, _result
from tests.test_turkey_orphan_links import _FORMER, _MANAGER2, _Fx

_PLATE_MD = texts.format_plate_for_telegram(_PLATE)
_OTHER_PLATE = "06XYZ99"
_GHOST = "ghost_client"  # логин, который ни разу не писал этому боту
# Шаги, на которых текст применяется к машине (имя, Telegram, старый ввод @username).
_INPUT_STEPS = frozenset({"awaiting_client_name", "awaiting_client_telegram", "awaiting_link_username"})
# Ввод закрыт другой кнопкой или истёк: следующий текст — подсказка, не машина.
_CLOSED = "client_data_closed"


@pytest.fixture
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


@pytest.fixture
def ofx(tmp_path):
    """Несколько менеджеров и администратор (см. test_turkey_orphan_links.py)."""
    fixture = _Fx(tmp_path)
    yield fixture
    fixture.close()


def _rows(fx, sql, params=()):
    conn = sqlite3.connect(fx.db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _age_step(fx, minutes, chat_id=_MANAGER):
    """Шаг ввода открыт `minutes` минут назад (updated_at — UTC SQLite)."""
    conn = sqlite3.connect(fx.db)
    try:
        conn.execute(
            "UPDATE turkey_bot_conversation_state SET updated_at = datetime('now', ?) WHERE chat_id = ?",
            (f"-{minutes} minutes", chat_id),
        )
        conn.commit()
    finally:
        conn.close()


def _step(fx, chat_id=_MANAGER):
    state = fx.states.get(chat_id)
    return state.step if state is not None else None


def _labels(rows):
    return [[button.text for button in row] for row in rows or []]


def _flat_labels(rows):
    return [label for row in _labels(rows) for label in row]


def _buttons(reply):
    """Клавиатура, которую handlers.py повесит на первое сообщение ответа."""
    return _first_message_buttons(reply, is_trusted=True, has_extra=bool(reply.extra_texts))


async def _type(fx, text, user=_MANAGER):
    return await fx.controller.handle_text(text, chat_id=user, telegram_user_id=user)


async def _set_name(fx, car, raw):
    assert fx.action("name", car).show_cancel_button
    return await _type(fx, raw)


async def _set_telegram(fx, car, raw):
    assert fx.action("telegram", car).show_cancel_button
    return await _type(fx, raw)


def _plates(fx, user=_MANAGER):
    return sorted(car.car_number for car in fx.garage.list_cars(user))


# ---- Проверка логина (B2) ----

@pytest.mark.parametrize("raw, expected", [
    ("@ivan_petrov", "ivan_petrov"),
    ("ivan_petrov", "ivan_petrov"),
    ("  @Ivan_Petrov \n", "Ivan_Petrov"),  # регистр — как введён
    ("t.me/ivan_petrov", "ivan_petrov"),
    ("https://t.me/ivan_petrov", "ivan_petrov"),
    ("http://t.me/ivan_petrov/", "ivan_petrov"),
    ("HTTPS://T.ME/Ivan_Petrov", "Ivan_Petrov"),
    ("telegram.me/ivan_petrov", "ivan_petrov"),
    ("@ivan​_petrov⁠", "ivan_petrov"),  # невидимые символы удалены
    ("abcd", "abcd"),
    ("a" + "b" * 31, "a" + "b" * 31),  # 32 символа
    ("Client007", "Client007"),
])
def test_telegram_login_forms_are_accepted(raw, expected):
    assert normalize_client_telegram_username(raw) == (expected, None)


@pytest.mark.parametrize("raw, error", [
    ("", "empty"), ("   ", "empty"), ("@", "empty"), (" @ ", "empty"), ("​", "empty"),
    ("+7 999 123-45-67", "phone"), ("+90 (532) 123 45 67", "phone"), ("89991234567", "phone"),
    ("@79991234567", "phone"),
    ("t.me/+AbCdEf12345", "chat_link"), ("https://t.me/joinchat/AbCdEf12345", "chat_link"),
    ("t.me/c/1234567/89", "chat_link"), ("https://t.me/s/some_channel", "chat_link"),
    ("t.me/addstickers/SomePack", "chat_link"), ("t.me/ivan_petrov?start=x", "chat_link"),
    ("ivan__petrov", "format"), ("ivan_", "format"), ("1ivan", "format"), ("_ivan", "format"),
    ("abc", "format"), ("a" * 33, "format"), ("ivan petrov", "format"), ("иван_петров", "format"),
    ("ivan-petrov", "format"), ("ivan.petrov", "format"), ("12345", "format"), ("t.me/", "format"),
    ("ivan@mail.ru", "format"),
])
def test_bad_telegram_logins_are_refused_with_a_reason(raw, error):
    assert normalize_client_telegram_username(raw) == (None, error)


def test_name_step_recognises_a_telegram_login():
    for raw in ("@ivan_petrov", " @ivan", "Иван t.me/ivan", "https://TELEGRAM.ME/ivan"):
        assert looks_like_telegram_login(raw)
    for raw in ("Иван Иванов", "Ahmet 007", "O'Neil (Jr.)", "ivan@mail.ru"):
        assert not looks_like_telegram_login(raw)


def test_telegram_error_texts_are_the_agreed_copy():
    assert texts.CLIENT_TELEGRAM_ERROR_TEXTS == {
        "empty": "⚠️ Логин пустой. Введите @username клиента или нажмите «❌ Отмена».",
        "phone": (
            "⚠️ Похоже на номер телефона. Нужен логин Telegram — например, @ivan_petrov. "
            "Попробуйте ещё раз или нажмите «❌ Отмена»."
        ),
        "chat_link": (
            "⚠️ Это ссылка на чат или приглашение, а не логин. Введите логин клиента — например, "
            "@ivan_petrov — или нажмите «❌ Отмена»."
        ),
        "format": (
            "⚠️ Логин Telegram — 4–32 символа: латинские буквы, цифры и «_», начинается с буквы, "
            "без «__» и без «_» в конце. Например: @ivan_petrov. Попробуйте ещё раз или нажмите «❌ Отмена»."
        ),
    }


# ---- Хранение (B1) ----

def test_contact_column_is_additive_on_an_existing_database(tmp_path):
    db = tmp_path / "users.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE turkey_bot_user_cars (id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_user_id INTEGER NOT NULL, "
        "car_number TEXT NOT NULL, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "last_checked_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE (telegram_user_id, car_number))"
    )
    conn.execute("INSERT INTO turkey_bot_user_cars (telegram_user_id, car_number) VALUES (1, 'OLD1')")
    conn.commit()
    conn.close()
    repo = TurkeyUserCarsRepository(db)
    try:
        car = repo.get_owned_car_by_number(1, "OLD1")
        assert repo.get_client_telegram_username(car.id) is None
        assert repo.set_client_display_name(car.id, "Иван")
        assert repo.set_client_telegram_username(car.id, "Ivan_Petrov")
        assert repo.get_client_telegram_username(car.id) == "Ivan_Petrov"  # без «@», регистр как введён
        assert repo.set_client_telegram_username(car.id, None) and repo.get_client_telegram_username(car.id) is None
        assert repo.get_client_display_name(car.id) == "Иван"  # имя не тронуто
        assert repo.set_client_telegram_username(999999, "x_user") is False
    finally:
        repo.close()
    TurkeyUserCarsRepository(db).close()  # повторное открытие не падает


# ---- Экран «👤 Данные клиента» (B3) ----

async def test_empty_screen_text_and_buttons(fx):
    car, _ = await fx.manager_car()
    screen = fx.action("screen", car)
    assert screen.text.splitlines() == [
        f"👤 Данные клиента — 🚗 {_PLATE_MD}", "",
        "👤 Имя: не указано",
        "🔗 Telegram: не указан",
        "🔒 Привязки к боту нет — клиент не видит автомобиль и не получает уведомления.",
    ]
    rows = _buttons(screen)
    assert _labels(rows) == [["✏️ Изменить имя"], ["🔗 Указать Telegram"], ["📨 Пригласить клиента"], ["❌ Отмена"]]
    assert decode_manager_car_open_callback(rows[-1][0].data) == (car.id, 0)  # ❌ Отмена — к деталям машины


def test_screen_keyboard_with_everything():
    rows = client_link_screen_keyboard(7, 2, has_name=True, has_contact=True, invite_pending=True, link_active=True)
    assert _labels(rows) == [
        ["✏️ Изменить имя", "🗑 Удалить имя"], ["🔗 Указать Telegram", "🗑 Удалить Telegram"],
        ["📨 Пригласить клиента"], ["❌ Отменить приглашение"], ["❌ Отвязать клиента"], ["❌ Отмена"],
    ]
    actions = [decode_client_link_callback(button.data) for row in rows[:-1] for button in row]
    assert actions == [
        ("name", 7, 2, None), ("name_clear", 7, 2, None), ("telegram", 7, 2, None), ("telegram_clear", 7, 2, None),
        ("invite_screen", 7, 2, None), ("cancel", 7, 2, None), ("unlink", 7, 2, None),
    ]
    assert decode_manager_car_open_callback(rows[-1][0].data) == (7, 2)


def test_new_callbacks_fit_telegram_and_round_trip():
    for action in ("telegram", "telegram_clear", "invite_screen", "request", "username", "replace"):
        data = encode_client_link_callback(action, 2_147_483_647, 9_999)
        assert len(data) <= 64 and decode_client_link_callback(data) == (action, 2_147_483_647, 9_999, None)
    longest = "a" + "b" * 31
    rows = client_invite_screen_keyboard(1, 0, request_username=longest, new_invite=True)
    assert _labels(rows) == [
        [f"📨 Отправить запрос @{longest}"], ["🔗 Новая ссылка-приглашение"], ["📋 Выбрать из пользователей бота"],
        ["⬅️ Назад"],
    ]
    assert decode_client_link_callback(rows[-1][0].data) == ("screen", 1, 0, None)  # ⬅️ — к «👤 Данные клиента»


# ---- Имя (B5) ----

async def test_name_prompt_shows_the_plate(fx):
    car, _ = await fx.manager_car()
    prompt = fx.action("name", car)
    assert prompt.text == (
        f"✏️ Имя клиента — 🚗 {_PLATE_MD}\n"
        "Введите имя (до 64 символов): буквы любого алфавита, цифры, пробелы и знаки - ' . , ( ) # № / & _\n"
        "Например: Иван Иванов, Ahmet 007, Клиент 12345.\n"
        "Логин Telegram указывается отдельно — кнопкой «🔗 Указать Telegram»."
    )
    assert prompt.show_cancel_button and _step(fx) == "awaiting_client_name"


@pytest.mark.parametrize("raw", ["@ivan_petrov", "t.me/ivan_petrov", "Иван https://telegram.me/ivan"])
async def test_telegram_login_typed_as_a_name_is_refused_and_the_step_stays(fx, raw):
    car, _ = await fx.manager_car()
    reply = await _set_name(fx, car, raw)
    assert reply.text == (
        "⚠️ Похоже на логин Telegram. Имя и Telegram указываются отдельно: введите здесь имя клиента, "
        "а логин — кнопкой «🔗 Указать Telegram» на экране «👤 Данные клиента». Или нажмите «❌ Отмена»."
    )
    assert reply.show_cancel_button and _step(fx) == "awaiting_client_name"
    assert fx.garage.get_client_display_name(car.id) is None
    assert fx.garage.get_client_telegram_username(car.id) is None  # и контактом не стал
    retry = await _type(fx, "Иван Иванов")
    assert retry.text.startswith("✅ Имя клиента сохранено.\n\n")
    assert fx.garage.get_client_display_name(car.id) == "Иван Иванов"


async def test_bad_characters_in_a_name_get_the_new_hint(fx):
    car, _ = await fx.manager_car()
    reply = await _set_name(fx, car, "Ivan 😀")
    assert reply.text == (
        "⚠️ В имени можно использовать только буквы, цифры, пробелы и знаки - ' . , ( ) # № / & _ "
        "Попробуйте ещё раз или нажмите «❌ Отмена»."
    )
    assert reply.show_cancel_button and _step(fx) == "awaiting_client_name"


# ---- Telegram (B5) ----

async def test_telegram_prompt_shows_the_plate_and_has_no_link_preview(fx):
    car, _ = await fx.manager_car()
    prompt = fx.action("telegram", car)
    assert prompt.text == (
        f"🔗 Telegram клиента — 🚗 {_PLATE_MD}\n"
        "Введите логин: @username или username (можно ссылку t.me/username).\n"
        "Это контакт для менеджера: он не даёт клиенту доступа к автомобилю и не включает уведомления — "
        "для этого нажмите «📨 Пригласить клиента»."
    )
    assert prompt.show_cancel_button and prompt.link_preview is False
    assert _step(fx) == "awaiting_client_telegram"
    assert fx.states.get(_MANAGER).payload == {"car_id": car.id, "page": 0}


@pytest.mark.parametrize("raw, stored", [
    ("@ivan_petrov", "ivan_petrov"), ("ivan_petrov", "ivan_petrov"), ("t.me/ivan_petrov", "ivan_petrov"),
    ("https://t.me/Ivan_Petrov/", "Ivan_Petrov"),
])
async def test_telegram_contact_is_saved_as_a_contact_only(fx, raw, stored):
    car, _ = await fx.manager_car()
    saved = await _set_telegram(fx, car, raw)
    assert saved.text.splitlines() == [
        f"✅ Telegram клиента сохранён: @{stored}. Это только контакт — доступа к автомобилю и уведомлений он "
        "не даёт. Чтобы клиент получал уведомления, нажмите «📨 Пригласить клиента».",
        "",
        f"👤 Данные клиента — 🚗 {_PLATE_MD}", "",
        "👤 Имя: не указано",
        f"🔗 Telegram: @{stored} — контакт, привязка не подтверждена",
        texts.CLIENT_DATA_NO_LINK_LINE,
    ]
    assert fx.garage.get_client_telegram_username(car.id) == stored
    assert saved.client_link_screen.has_contact is True and _step(fx) is None
    assert _flat_labels(_buttons(saved))[:3] == ["✏️ Изменить имя", "🔗 Указать Telegram", "🗑 Удалить Telegram"]
    assert saved.outgoing_messages == () and _rows(fx, "SELECT COUNT(*) FROM turkey_client_links") == [(0,)]


@pytest.mark.parametrize("raw, error", [
    ("@", "empty"), ("+90 532 123 45 67", "phone"), ("https://t.me/+AbCdEf12345", "chat_link"),
    ("t.me/joinchat/AbCdEf12345", "chat_link"), ("ivan__petrov", "format"), ("иван", "format"),
])
async def test_each_telegram_error_keeps_the_step_and_reentry_works(fx, raw, error):
    car, _ = await fx.manager_car()
    reply = await _set_telegram(fx, car, raw)
    assert reply.text == texts.CLIENT_TELEGRAM_ERROR_TEXTS[error] and reply.show_cancel_button
    assert reply.client_link_screen is None and _step(fx) == "awaiting_client_telegram"
    assert fx.garage.get_client_telegram_username(car.id) is None
    again = await _type(fx, raw)  # та же ошибка ещё раз — шаг всё тот же
    assert again.text == texts.CLIENT_TELEGRAM_ERROR_TEXTS[error] and _step(fx) == "awaiting_client_telegram"
    saved = await _type(fx, "@ivan_petrov")
    assert saved.client_link_screen is not None and fx.garage.get_client_telegram_username(car.id) == "ivan_petrov"
    assert [c.car_number for c in fx.garage.list_cars(_MANAGER)] == [_PLATE]  # ни один ввод не добавил машину
    assert saved.outgoing_messages == ()


async def test_name_and_telegram_are_edited_and_deleted_independently(fx):
    car, _ = await fx.manager_car()
    await _set_name(fx, car, "Иван Иванов")
    await _set_telegram(fx, car, "@ivan_petrov")
    await _set_name(fx, car, "Ahmet 007")  # новое имя — контакт тот же
    assert fx.garage.get_client_telegram_username(car.id) == "ivan_petrov"
    await _set_telegram(fx, car, "t.me/Client007")  # новый контакт — имя то же
    assert fx.garage.get_client_display_name(car.id) == "Ahmet 007"
    assert fx.garage.get_client_telegram_username(car.id) == "Client007"

    cleared = fx.action("telegram_clear", car)
    assert cleared.text.splitlines()[:6] == [
        "🗑 Telegram клиента удалён.", "", f"👤 Данные клиента — 🚗 {_PLATE_MD}", "",
        "👤 Имя: Ahmet 007", "🔗 Telegram: не указан",
    ]
    assert fx.garage.get_client_display_name(car.id) == "Ahmet 007"
    assert (cleared.client_link_screen.has_name, cleared.client_link_screen.has_contact) == (True, False)

    await _set_telegram(fx, car, "@ivan_petrov")
    cleared = fx.action("name_clear", car)
    assert cleared.text.startswith("🗑 Имя клиента удалено.\n\n") and "👤 Имя: не указано" in cleared.text
    assert fx.garage.get_client_telegram_username(car.id) == "ivan_petrov"
    assert (cleared.client_link_screen.has_name, cleared.client_link_screen.has_contact) == (False, True)


async def test_cancel_returns_to_the_screen_and_input_can_be_reentered(fx):
    car, _ = await fx.manager_car()
    fx.action("name", car)
    cancelled = await fx.controller.handle_cancel(chat_id=_MANAGER, telegram_user_id=_MANAGER)
    assert cancelled.text.splitlines()[:3] == ["Ввод отменён.", "", f"👤 Данные клиента — 🚗 {_PLATE_MD}"]
    assert cancelled.client_link_screen.car_id == car.id
    assert cancelled.extra_texts == (texts.MAIN_MENU_TEXT,) and cancelled.show_main_menu  # меню — вторым сообщением
    assert _step(fx) is None
    late = await _type(fx, "Иван Иванов")  # после отмены текст никуда не сохраняется
    assert late.client_link_screen is None and fx.garage.get_client_display_name(car.id) is None

    fx.action("telegram", car)  # снова — работает
    cancelled = await _type(fx, "/cancel")
    assert cancelled.text.startswith("Ввод отменён.\n\n") and _step(fx) is None
    await _set_telegram(fx, car, "@ivan_petrov")
    assert fx.garage.get_client_telegram_username(car.id) == "ivan_petrov"


async def test_cancel_of_other_steps_is_unchanged(fx):
    await _type(fx, texts.ADD_CAR_LABEL)
    reply = await fx.controller.handle_cancel(chat_id=_MANAGER, telegram_user_id=_MANAGER)
    assert reply.text == texts.CANCEL_CONFIRM_TEXT and reply.client_link_screen is None and reply.extra_texts == ()


# ---- Контакт ничего не открывает ----

@pytest.mark.parametrize("login", [_GHOST, "client_one"])
async def test_saved_contact_grants_no_access_and_sends_nothing(fx, login):
    """ghost_client ни разу не писал боту; client_one — пользователь бота, но
    привязку не подтверждал: в обоих случаях только текст для менеджера."""
    car, _ = await fx.manager_car()
    saved = await _set_telegram(fx, car, f"@{login}")
    assert fx.garage.get_client_telegram_username(car.id) == login
    assert saved.outgoing_messages == ()
    assert _rows(fx, "SELECT COUNT(*) FROM turkey_client_links") == [(0,)]
    assert fx.garage.list_cars(_CLIENT) == []
    link, _notified = fx.service.client_view(telegram_user_id=_CLIENT, plate=_PLATE)
    assert link is None
    fx.check.results.append(_result(ProviderStatus.HAS_DEBT, Decimal(800), at=_T0 + timedelta(hours=1)))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert [chat for chat, _ in fx.notifier.sent] == [_MANAGER] and fx.check.calls == [_PLATE]


# ---- 📨 Пригласить клиента (B4) ----

async def test_invite_screen_without_a_contact(fx):
    car, _ = await fx.manager_car()
    invite = fx.action("invite_screen", car)
    assert invite.text.splitlines() == [
        f"📨 Пригласить клиента — 🚗 {_PLATE_MD}",
        "Клиент увидит автомобиль и начнёт получать уведомления только после того, как сам подтвердит "
        "привязку в боте.",
    ]
    assert _labels(_buttons(invite)) == [["🔗 Ссылка-приглашение"], ["📋 Выбрать из пользователей бота"], ["⬅️ Назад"]]


async def test_request_to_a_known_contact_then_confirmation_shows_the_link(fx):
    car, _ = await fx.manager_car()
    await _set_telegram(fx, car, "@Client_One")  # пользователи бота ищутся без учёта регистра
    invite = fx.action("invite_screen", car)
    assert invite.text.splitlines()[-1] == (
        "Можно отправить запрос @Client_One — клиент получит сообщение с кнопками ✅ / ❌."
    )
    assert _labels(_buttons(invite)) == [
        ["📨 Отправить запрос @Client_One"], ["🔗 Ссылка-приглашение"], ["📋 Выбрать из пользователей бота"],
        ["⬅️ Назад"],
    ]

    sent = fx.action("request", car)
    request = sent.outgoing_messages[0]
    assert request.chat_id == _CLIENT and request.confirm_link_id is not None and "500" not in request.text
    assert fx.links.pending_for_anchor(_MANAGER, _PLATE).invited_user_id == _CLIENT
    assert _labels(_buttons(sent)) == [["⬅️ Назад"]]
    assert decode_client_link_callback(_buttons(sent)[0][0].data) == ("screen", car.id, 0, None)

    pending = fx.action("screen", car)
    assert (pending.client_link_screen.invite_pending, pending.client_link_screen.link_active) == (True, False)
    assert texts.CLIENT_DATA_NO_LINK_LINE not in pending.text
    assert "❌ Отменить приглашение" in _flat_labels(_buttons(pending))
    # Запрос этому же аккаунту ещё ждёт ответа — привязка не подтверждена.
    assert pending.text.splitlines()[-2:] == [
        "🔗 Telegram: @Client_One — контакт, привязка не подтверждена",
        "⏳ Ждёт подтверждения: Client (@client_one) · до 23.11 21:00",
    ]

    assert fx.answer(request.confirm_link_id).car_card is not None
    linked = fx.action("screen", car)
    # Контакт — тот самый аккаунт, что подтвердил привязку (регистр логина не
    # важен): экран не называет её неподтверждённой.
    assert linked.text.splitlines()[-2:] == [
        "🔗 Telegram: @Client_One — контакт, совпадает с подтверждённой привязкой",
        "✅ Привязка к боту: @client_one · привязан 20.11.2026",
    ]
    assert (linked.client_link_screen.invite_pending, linked.client_link_screen.link_active) == (False, True)
    assert fx.links.active_for_anchor(_MANAGER, _PLATE).client_telegram_user_id == _CLIENT


@pytest.mark.parametrize("contact", [_GHOST, "client_two", "manager_x"])
async def test_a_contact_that_is_not_the_linked_account_stays_unconfirmed(fx, contact):
    """Привязан client_one, а контакт — логин, которого бот не знает, другой
    пользователь бота или владелец машины: «привязка не подтверждена»."""
    car, _ = await fx.manager_car()
    await fx.link_client(car)
    fx.garage.set_client_telegram_username(car.id, contact)
    screen = fx.action("screen", car)
    assert screen.text.splitlines()[-2:] == [
        f"🔗 Telegram: @{contact} — контакт, привязка не подтверждена",
        "✅ Привязка к боту: @client_one · привязан 20.11.2026",
    ]


async def test_a_pending_replacement_request_to_the_contact_stays_unconfirmed(fx):
    car, _ = await fx.manager_car()
    await fx.link_client(car)
    await _set_telegram(fx, car, "@client_two")
    assert [message.chat_id for message in fx.action("request", car).outgoing_messages] == [_OTHER]
    screen = fx.action("screen", car)
    assert screen.text.splitlines()[-3:] == [
        "🔗 Telegram: @client_two — контакт, привязка не подтверждена",
        "✅ Привязка к боту: @client_one · привязан 20.11.2026",
        "⏳ Ждёт подтверждения: Other (@client_two) · до 23.11 21:00",
    ]


async def test_request_button_rechecks_the_saved_contact(fx):
    car, _ = await fx.manager_car()
    await _set_telegram(fx, car, "@client_one")
    assert fx.action("invite_screen", car).client_invite_screen == (car.id, 0, "client_one", False)
    # Клиент сменил логин, пока экран был открыт: кнопка устарела — запроса нет.
    fx.known.record_seen(telegram_user_id=_CLIENT, telegram_chat_id=_CLIENT, telegram_username="renamed")
    reply = fx.action("request", car)
    assert reply.outgoing_messages == () and fx.links.pending_for_anchor(_MANAGER, _PLATE) is None
    assert reply.text.splitlines()[-1] == "@client_one ещё не писал этому боту — отправьте ему ссылку-приглашение."
    assert reply.client_invite_screen == (car.id, 0, None, False)
    # Контакт удалён — тоже ничего не отправляется.
    fx.action("telegram_clear", car)
    reply = fx.action("request", car)
    assert reply.outgoing_messages == () and reply.client_invite_screen == (car.id, 0, None, False)


async def test_invite_screen_offers_no_request_to_the_owner_or_the_current_client(fx):
    car, _ = await fx.manager_car()
    await _set_telegram(fx, car, "@manager_x")  # сам владелец машины
    own = fx.action("invite_screen", car)
    assert own.client_invite_screen[2] is None and len(own.text.splitlines()) == 2
    assert fx.action("request", car).outgoing_messages == ()

    await fx.link_client(car)
    await _set_telegram(fx, car, "@client_one")  # уже привязанный клиент
    replacing = fx.action("invite_screen", car)
    assert replacing.client_invite_screen == (car.id, 0, None, False)
    assert replacing.text.splitlines()[-1] == "Текущий клиент остаётся привязанным, пока новый не подтвердит привязку."
    assert fx.action("request", car).outgoing_messages == ()
    assert fx.links.pending_for_anchor(_MANAGER, _PLATE) is None


async def test_no_second_request_while_one_to_the_same_contact_is_pending(fx):
    """Второй запрос отменил бы первый, а клиент получил бы то же сообщение
    ещё раз (✅ под первым — «недействительно»): кнопки нет, нажатие старой
    ничего не отправляет."""
    car, _ = await fx.manager_car()
    await _set_telegram(fx, car, "@client_one")
    first = fx.action("request", car)
    assert [message.chat_id for message in first.outgoing_messages] == [_CLIENT]

    invite = fx.action("invite_screen", car)
    assert invite.client_invite_screen == (car.id, 0, None, True)  # без «📨 Отправить запрос»
    assert invite.text.splitlines()[-1] == "⏳ Запрос @client_one уже отправлен — ждёт подтверждения до 23.11 21:00."
    assert not any(label.startswith("📨 Отправить запрос") for label in _flat_labels(_buttons(invite)))

    again = fx.action("request", car)  # старая кнопка «📨 Отправить запрос @client_one»
    assert again.outgoing_messages == () and again.client_invite_screen == (car.id, 0, None, True)
    assert _rows(fx, "SELECT status FROM turkey_client_links") == [("pending",)]

    assert fx.answer(first.outgoing_messages[0].confirm_link_id).car_card is not None  # первый запрос действует
    assert fx.links.active_for_anchor(_MANAGER, _PLATE).client_telegram_user_id == _CLIENT


async def test_no_request_to_a_contact_who_already_opened_the_invite_link(fx):
    car, _ = await fx.manager_car()
    fx.garage.set_client_telegram_username(car.id, "client_one")
    token, _ = await fx.invite_token(car)
    opened = await fx.controller.handle_text(f"/start trlink_{token}", chat_id=_CLIENT, telegram_user_id=_CLIENT)
    assert opened.client_link_confirm_id is not None  # у клиента уже есть ✅ / ❌
    assert fx.action("invite_screen", car).client_invite_screen == (car.id, 0, None, True)
    assert fx.action("request", car).outgoing_messages == ()
    assert fx.answer(opened.client_link_confirm_id).car_card is not None


async def test_after_a_pending_request_expires_the_button_sends_exactly_one_new_request(fx):
    car, _ = await fx.manager_car()
    await _set_telegram(fx, car, "@client_one")
    fx.action("request", car)
    fx.now = _T0 + timedelta(hours=73)
    invite = fx.action("invite_screen", car)
    assert invite.client_invite_screen == (car.id, 0, "client_one", True)
    assert invite.text.splitlines()[-1] == texts.format_client_invite_contact_known("client_one")
    resent = fx.action("request", car)
    assert [message.chat_id for message in resent.outgoing_messages] == [_CLIENT]
    assert _rows(fx, "SELECT status FROM turkey_client_links ORDER BY id") == [("cancelled",), ("pending",)]
    assert fx.action("request", car).outgoing_messages == ()  # новый запрос снова ждёт — третьего нет


async def test_pressing_the_old_request_button_again_sends_the_client_nothing(fx):
    car, _ = await fx.manager_car()
    fx.garage.set_client_telegram_username(car.id, "client_one")
    bot = _Bot(fx)
    invite = await bot.press(encode_client_link_callback("invite_screen", car.id, 0))
    request_button = invite.calls[1][2][0][0]
    assert request_button.text == "📨 Отправить запрос @client_one"
    await bot.press(request_button.data)
    assert len(bot.client.sent) == 1
    again = await bot.press(request_button.data)  # та же кнопка на том же сообщении
    assert again.kinds() == ["answer", "edit"]
    assert again.calls[1][1].splitlines()[-1].startswith("⏳ Запрос @client_one уже отправлен")
    assert len(bot.client.sent) == 1
    assert _rows(fx, "SELECT status FROM turkey_client_links") == [("pending",)]


async def test_old_username_and_replace_buttons_are_safe(fx):
    car, _ = await fx.manager_car()
    old_username = fx.action("username", car)  # старая «✍️ Ввести @username»
    assert old_username.text == texts.format_client_telegram_prompt(_PLATE) and old_username.outgoing_messages == ()
    assert _step(fx) == "awaiting_client_telegram"
    saved = await _type(fx, "@client_one")
    assert saved.outgoing_messages == () and fx.links.pending_for_anchor(_MANAGER, _PLATE) is None
    assert fx.garage.get_client_telegram_username(car.id) == "client_one"

    await fx.link_client(car)
    replace = fx.action("replace", car)  # старая «🔄 Заменить привязку»
    assert replace.client_invite_screen is not None and replace.outgoing_messages == ()
    assert "Текущий клиент остаётся привязанным, пока новый не подтвердит привязку." in replace.text
    assert fx.links.active_for_anchor(_MANAGER, _PLATE).client_telegram_user_id == _CLIENT


async def test_legacy_link_username_step_saves_a_contact_and_sends_nothing(fx):
    car, _ = await fx.manager_car()
    fx.states.set(_MANAGER, telegram_user_id=_MANAGER, step="awaiting_link_username",
                  payload={"car_id": car.id, "page": 0})
    reply = await _type(fx, "@client_one")
    assert reply.outgoing_messages == () and fx.links.pending_for_anchor(_MANAGER, _PLATE) is None
    assert fx.garage.get_client_telegram_username(car.id) == "client_one" and _step(fx) is None


async def test_active_link_with_an_expired_invite_still_offers_unlink(fx):
    car, _ = await fx.manager_car()
    await fx.link_client(car)
    fx.action("invite", car)  # приглашение на замену
    both = fx.action("screen", car)
    assert (both.client_link_screen.invite_pending, both.client_link_screen.link_active) == (True, True)
    fx.now = _T0 + timedelta(hours=73)
    expired = fx.action("screen", car)
    assert expired.text.splitlines()[-2].startswith("✅ Привязка к боту: @client_one")
    assert "Приглашение истекло" in expired.text.splitlines()[-1]
    labels = _flat_labels(_buttons(expired))
    assert "❌ Отвязать клиента" in labels and "❌ Отменить приглашение" not in labels


# ---- Шаг ввода не переживает 15 минут (B5) ----

async def test_client_data_step_expires_after_15_minutes(fx):
    car, _ = await fx.manager_car()
    fx.action("name", car)
    _age_step(fx, 20)
    reply = await _type(fx, _OTHER_PLATE)  # похоже на номер — машина тоже не добавляется
    assert reply.text == "⌛ Ввод истёк — откройте «👤 Данные клиента» ещё раз." and reply.show_main_menu
    assert _step(fx) not in _INPUT_STEPS and fx.garage.get_client_display_name(car.id) is None
    assert fx.garage.get_owned_car_by_number(_MANAGER, _OTHER_PLATE) is None
    # Тот же текст ещё раз — подсказка, а не новая машина.
    again = await _type(fx, _OTHER_PLATE)
    assert again.text == texts.CLIENT_DATA_INPUT_CLOSED_TEXT and again.show_main_menu
    assert _plates(fx) == [_PLATE] and fx.garage.get_client_display_name(car.id) is None

    fx.action("telegram", car)
    _age_step(fx, 16)
    reply = await _type(fx, "ivanov")
    assert reply.text == texts.CLIENT_DATA_INPUT_EXPIRED_TEXT and reply.outgoing_messages == ()
    assert fx.garage.get_client_telegram_username(car.id) is None
    again = await _type(fx, "ivanov")  # логин без «@» ещё раз — не машина IVANOV
    assert again.text == texts.CLIENT_DATA_INPUT_CLOSED_TEXT and again.outgoing_messages == ()
    assert _plates(fx) == [_PLATE] and fx.garage.get_client_telegram_username(car.id) is None
    assert _rows(fx, "SELECT COUNT(*) FROM turkey_client_links") == [(0,)]
    # Подсказка — один раз: номер после неё добавляет машину, как обычно.
    added = await _type(fx, _OTHER_PLATE)
    assert added.text == texts.CAR_ADDED_TEMPLATE.format(plate=_OTHER_PLATE)
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE]) and _step(fx) is None

    fx.action("telegram", car)
    _age_step(fx, 16)
    reply = await _type(fx, "@client_one")
    assert reply.text == texts.CLIENT_DATA_INPUT_EXPIRED_TEXT and reply.outgoing_messages == ()
    assert fx.garage.get_client_telegram_username(car.id) is None
    # ➕ сразу после истёкшего ввода — обычное добавление машины.
    assert (await _type(fx, texts.ADD_CAR_LABEL)).text == texts.ASK_PLATE_FOR_NEW_CAR_TEXT
    added = await _type(fx, "34XYZ77")
    assert added.text == texts.CAR_ADDED_TEMPLATE.format(plate="34XYZ77")
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE, "34XYZ77"])

    fx.action("name", car)
    _age_step(fx, 10)  # 10 минут — ещё действует
    assert (await _type(fx, "Иван Иванов")).client_link_screen is not None
    assert fx.garage.get_client_display_name(car.id) == "Иван Иванов"


async def test_a_closed_input_older_than_15_minutes_does_not_block_adding_a_car(fx):
    car, _ = await fx.manager_car()
    fx.action("telegram", car)
    fx.controller.drop_client_data_step(_MANAGER)  # другая кнопка закрыла ввод
    assert _step(fx) == _CLOSED
    _age_step(fx, 16)
    added = await _type(fx, _OTHER_PLATE)
    assert added.text == texts.CAR_ADDED_TEMPLATE.format(plate=_OTHER_PLATE) and _step(fx) is None

    fx.action("name", car)
    _age_step(fx, 20)
    assert (await _type(fx, "Ali Veli")).text == texts.CLIENT_DATA_INPUT_EXPIRED_TEXT
    assert _step(fx) == _CLOSED
    _age_step(fx, 16)  # метка истёкшего ввода тоже живёт 15 минут
    added = await _type(fx, "34XYZ77")
    assert added.text == texts.CAR_ADDED_TEMPLATE.format(plate="34XYZ77")
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE, "34XYZ77"])
    assert fx.garage.get_client_display_name(car.id) is None and fx.garage.get_client_telegram_username(car.id) is None


# ---- Обработчики Telegram: навигация закрывает ввод (S1, S2) ----

class _Client:
    def __init__(self):
        self.callback_handler = None
        self.message_handler = None
        self.sent = []

    def on(self, event_filter):
        def decorator(func):
            if isinstance(event_filter, events.CallbackQuery):
                self.callback_handler = func
            elif isinstance(event_filter, events.NewMessage):
                self.message_handler = func
            return func
        return decorator

    async def send_message(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text, buttons))


class _Event:
    def __init__(self, sender_id):
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.is_private = True
        self.calls = []

    async def get_sender(self):
        return None

    async def respond(self, text, *, buttons=None, link_preview=True):
        self.calls.append(("respond", text, buttons, link_preview))

    def kinds(self):
        return [call[0] for call in self.calls]

    def texts(self):
        return [call[1] for call in self.calls if call[0] != "answer"]


class _Callback(_Event):
    def __init__(self, data, sender_id):
        super().__init__(sender_id)
        self.data = data

    async def answer(self, *args, **kwargs):
        self.calls.append(("answer", args, kwargs))

    async def edit(self, text, *, buttons=None, link_preview=True):
        self.calls.append(("edit", text, buttons, link_preview))


class _Message(_Event):
    def __init__(self, text, sender_id):
        super().__init__(sender_id)
        self.raw_text = text


class _Bot:
    """register() на фейковом клиенте: нажатия и сообщения менеджера."""

    def __init__(self, fx):
        self.client = _Client()
        register(self.client, fx.controller, known_users_repository=None)

    async def press(self, data, user=_MANAGER):
        event = _Callback(data, user)
        await self.client.callback_handler(event)
        return event

    async def say(self, text, user=_MANAGER):
        event = _Message(text, user)
        await self.client.message_handler(event)
        return event


async def _leave(bot, how, car, other_car):
    if how == "menu":
        return await bot.say(texts.MY_CARS_LABEL)
    if how == "other_car":
        return await bot.press(encode_manager_car_open_callback(other_car.id, 0))
    if how == "other_client_data":
        return await bot.press(encode_client_link_callback("screen", other_car.id, 0))
    if how == "cars_page":
        return await bot.press(encode_manager_cars_page_callback(0))
    if how == "help":
        return await bot.press(HELP_BACK_TO_MAIN_CALLBACK_DATA)
    if how == "invite_screen":  # «📨 Пригласить клиента» той же машины (к нему ведёт подсказка Telegram)
        return await bot.press(encode_client_link_callback("invite_screen", car.id, 0))
    if how == "invite_back":  # оттуда «⬅️ Назад» к «👤 Данные клиента» той же машины
        await bot.press(encode_client_link_callback("invite_screen", car.id, 0))
        return await bot.press(encode_client_link_callback("screen", car.id, 0))
    if how == "screen_cancel":  # «❌ Отмена» экрана «👤 Данные клиента» — к деталям машины
        return await bot.press(encode_manager_car_open_callback(car.id, 0))
    return await bot.press(b"stale-button")


_LEAVE = (
    "menu", "other_car", "other_client_data", "cars_page", "help", "stale", "invite_screen", "invite_back",
    "screen_cancel",
)


@pytest.mark.parametrize("typed", ["Иван Иванов", "Ahmet 007", "Ali Veli"])
@pytest.mark.parametrize("how", _LEAVE)
async def test_name_step_does_not_survive_navigation(fx, how, typed):
    """S1: ✏️ у машины A, потом другое место бота, потом текст — к A не
    попадает и новой машиной не становится («Ahmet 007» — пример из подсказки,
    «Ali Veli» — тоже похож на номер)."""
    car, _ = await fx.manager_car()
    other = fx.garage.add_car(telegram_user_id=_MANAGER, car_number=_OTHER_PLATE)
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("name", car.id, 0))
    assert _step(fx) == "awaiting_client_name"
    await _leave(bot, how, car, other)
    assert _step(fx) not in _INPUT_STEPS  # ввод закрыт
    typed_event = await bot.say(typed)
    assert typed_event.texts() == [texts.CLIENT_DATA_INPUT_CLOSED_TEXT]
    assert fx.garage.get_client_display_name(car.id) is None and fx.garage.get_client_display_name(other.id) is None
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE])
    assert bot.client.sent == [] and _rows(fx, "SELECT COUNT(*) FROM turkey_client_links") == [(0,)]


@pytest.mark.parametrize("typed", ["@client_one", "ivanov", "Client007"])
@pytest.mark.parametrize("how", _LEAVE)
async def test_telegram_step_does_not_survive_navigation(fx, how, typed):
    """S2: 🔗 у машины A, потом другое место бота, потом логин — ничего не
    сохранено, никому ничего не отправлено, и логин без «@» не стал машиной."""
    car, _ = await fx.manager_car()
    other = fx.garage.add_car(telegram_user_id=_MANAGER, car_number=_OTHER_PLATE)
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("telegram", car.id, 0))
    assert _step(fx) == "awaiting_client_telegram"
    await _leave(bot, how, car, other)
    assert _step(fx) not in _INPUT_STEPS  # ввод закрыт
    typed_event = await bot.say(typed)
    assert typed_event.texts() == [texts.CLIENT_DATA_INPUT_CLOSED_TEXT]
    assert fx.garage.get_client_telegram_username(car.id) is None
    assert fx.garage.get_client_telegram_username(other.id) is None
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE])
    assert bot.client.sent == [] and _rows(fx, "SELECT COUNT(*) FROM turkey_client_links") == [(0,)]


async def test_after_the_closed_input_hint_a_plate_or_add_car_works_as_usual(fx):
    car, _ = await fx.manager_car()
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("telegram", car.id, 0))
    await bot.press(encode_client_link_callback("invite_screen", car.id, 0))
    assert (await bot.say(_OTHER_PLATE)).texts() == [texts.CLIENT_DATA_INPUT_CLOSED_TEXT]
    added = await bot.say(_OTHER_PLATE)  # номер ещё раз — машина добавлена
    assert added.texts()[0] == texts.CAR_ADDED_TEMPLATE.format(plate=_OTHER_PLATE) and _step(fx) is None

    await bot.press(encode_client_link_callback("name", car.id, 0))
    await bot.say(texts.MY_CARS_LABEL)  # ввод закрыт
    await bot.say(texts.ADD_CAR_LABEL)  # ➕ — сразу обычное добавление
    assert _step(fx) == "awaiting_new_car_plate"
    added = await bot.say("34XYZ77")
    assert added.texts()[0] == texts.CAR_ADDED_TEMPLATE.format(plate="34XYZ77")
    assert _plates(fx) == sorted([_PLATE, _OTHER_PLATE, "34XYZ77"])

    await bot.press(encode_client_link_callback("name", car.id, 0))  # ✏️ снова — ввод работает
    await bot.say(texts.MY_CARS_LABEL)
    assert (await bot.say("Ahmet 007")).texts() == [texts.CLIENT_DATA_INPUT_CLOSED_TEXT]
    await bot.press(encode_client_link_callback("name", car.id, 0))
    saved = await bot.say("Ahmet 007")
    assert saved.texts()[0].startswith(texts.CLIENT_NAME_SAVED_TEXT)
    assert fx.garage.get_client_display_name(car.id) == "Ahmet 007" and _step(fx) is None
    assert fx.garage.get_client_telegram_username(car.id) is None and bot.client.sent == []


async def test_cancel_under_an_old_prompt_after_navigation_returns_to_the_screen(fx):
    car, _ = await fx.manager_car()
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("name", car.id, 0))
    await bot.press(encode_client_link_callback("invite_screen", car.id, 0))  # ввод закрыт
    cancel = await bot.press(CANCEL_CALLBACK_DATA)  # «❌ Отмена» под старой подсказкой
    assert cancel.kinds() == ["answer", "respond", "respond"]
    assert cancel.calls[1][1].startswith(f"Ввод отменён.\n\n👤 Данные клиента — 🚗 {_PLATE_MD}\n")
    assert cancel.calls[2][1] == texts.MAIN_MENU_TEXT
    assert _step(fx) is None


async def test_the_last_opened_input_wins(fx):
    car, _ = await fx.manager_car()
    other = fx.garage.add_car(telegram_user_id=_MANAGER, car_number=_OTHER_PLATE)
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("name", car.id, 0))
    await bot.press(encode_client_link_callback("telegram", other.id, 0))
    await bot.say("@ivan_petrov")
    assert fx.garage.get_client_display_name(car.id) is None and fx.garage.get_client_telegram_username(car.id) is None
    assert fx.garage.get_client_telegram_username(other.id) == "ivan_petrov"


async def test_prompts_are_new_messages_and_screens_are_edited(fx):
    car, _ = await fx.manager_car()
    bot = _Bot(fx)
    screen = await bot.press(encode_client_link_callback("screen", car.id, 0))
    assert screen.kinds() == ["answer", "edit"]
    cancel_row = screen.calls[1][2][-1]

    name = await bot.press(encode_client_link_callback("name", car.id, 0))
    assert name.kinds() == ["answer", "respond"] and _labels(name.calls[1][2]) == [["❌ Отмена"]]
    assert name.calls[1][1] == texts.format_client_name_prompt(_PLATE)
    telegram = await bot.press(encode_client_link_callback("telegram", car.id, 0))
    assert telegram.kinds() == ["answer", "respond"] and telegram.calls[1][3] is False  # без превью t.me/username
    saved = await bot.say("@client_one")
    assert saved.kinds() == ["respond"] and saved.calls[0][1].startswith("✅ Telegram клиента сохранён: @client_one.")
    assert bot.client.sent == []

    invite = await bot.press(encode_client_link_callback("invite_screen", car.id, 0))
    assert invite.kinds() == ["answer", "edit"]
    assert _flat_labels(invite.calls[1][2])[0] == "📨 Отправить запрос @client_one"
    request = await bot.press(invite.calls[1][2][0][0].data)
    assert request.kinds() == ["answer", "edit"]
    assert [(chat, _flat_labels(buttons)) for chat, _text, buttons in bot.client.sent] == [
        (_CLIENT, ["✅ Подтвердить", "❌ Отклонить"]),
    ]

    back = await bot.press(cancel_row[0].data)  # «❌ Отмена» экрана — детали машины, правкой
    assert back.kinds() == ["answer", "edit"]
    assert back.calls[1][1] == fx.controller.handle_manager_car_open(car.id, 0, telegram_user_id=_MANAGER).text


async def test_cancel_button_under_a_prompt_returns_to_the_screen_and_restores_the_menu(fx):
    car, _ = await fx.manager_car()
    bot = _Bot(fx)
    await bot.press(encode_client_link_callback("telegram", car.id, 0))
    cancel = await bot.press(CANCEL_CALLBACK_DATA)
    assert cancel.kinds() == ["answer", "respond", "respond"]
    _, text, buttons, _preview = cancel.calls[1]
    assert text.startswith(f"Ввод отменён.\n\n👤 Данные клиента — 🚗 {_PLATE_MD}\n")
    assert _labels(buttons)[:2] == [["✏️ Изменить имя"], ["🔗 Указать Telegram"]]
    _, menu_text, menu_buttons, _preview = cancel.calls[2]
    assert menu_text == texts.MAIN_MENU_TEXT
    assert texts.MY_CARS_LABEL in [button.button.text for row in menu_buttons for button in row]  # reply-клавиатура
    assert _step(fx) is None


# ---- «👤 Привязать клиента» и права (B6) ----

async def test_link_offer_after_adding_a_car_only_when_it_can_be_an_anchor(ofx):
    first = await ofx.controller.handle_text(_PLATE, chat_id=_FORMER, telegram_user_id=_FORMER)
    assert first.offer_client_link is True and texts.CLIENT_LINK_BUTTON_LABEL in _flat_labels(_buttons(first))
    car = ofx.garage.get_owned_car_by_number(_FORMER, _PLATE)
    # Второй менеджер стал клиентом этой машины: его строка пришла привязкой.
    sent = ofx.controller.handle_client_link_action("pick_user", car.id, 0, _MANAGER2, chat_id=_FORMER,
                                                    telegram_user_id=_FORMER)
    ofx.controller.handle_client_link_answer(sent.outgoing_messages[0].confirm_link_id, True,
                                             telegram_user_id=_MANAGER2)
    again = await ofx.controller.handle_text(_PLATE, chat_id=_MANAGER2, telegram_user_id=_MANAGER2)
    assert again.offer_client_link is False
    assert texts.CLIENT_LINK_BUTTON_LABEL not in _flat_labels(_buttons(again))
    assert ofx.controller.handle_client_link_action("screen", again.check_now_confirmation_car_id, 0, None,
                                                    chat_id=_MANAGER2, telegram_user_id=_MANAGER2) is None
    own = await ofx.controller.handle_text(_OTHER_PLATE, chat_id=_MANAGER2, telegram_user_id=_MANAGER2)
    assert own.offer_client_link is True


async def test_former_manager_cannot_use_the_new_actions(ofx):
    car, _client_car, _link = await ofx.linked_car()
    ofx.garage.set_client_telegram_username(car.id, "client_one")
    ofx.demote()
    for action in ("telegram", "telegram_clear", "invite_screen", "request", "username"):
        assert ofx.controller.handle_client_link_action(action, car.id, 0, None, chat_id=_FORMER,
                                                        telegram_user_id=_FORMER) is None
    assert ofx.garage.get_client_telegram_username(car.id) == "client_one" and ofx.states.get(_FORMER) is None
    # Шаг ввода, оставшийся с тех пор, тоже ничего не меняет.
    ofx.states.set(_FORMER, telegram_user_id=_FORMER, step="awaiting_client_telegram",
                   payload={"car_id": car.id, "page": 0})
    reply = await ofx.controller.handle_text("@other_login", chat_id=_FORMER, telegram_user_id=_FORMER)
    assert reply.text == texts.UNKNOWN_BUTTON_TEXT and ofx.states.get(_FORMER) is None
    assert ofx.garage.get_client_telegram_username(car.id) == "client_one"


@pytest.mark.parametrize("own_contact, expected", [(None, "client_one"), ("own_login", "own_login")])
async def test_transfer_to_a_manager_who_has_the_car_keeps_or_copies_the_contact(ofx, own_contact, expected):
    car, _client_car, link = await ofx.linked_car()
    ofx.garage.set_client_telegram_username(car.id, "client_one")
    car2 = ofx.garage.add_car(telegram_user_id=_MANAGER2, car_number=_PLATE)
    ofx.garage.set_client_telegram_username(car2.id, own_contact)
    ofx.demote()
    prompt = ofx.admin("transfer_to", link.id, _MANAGER2)
    ofx.admin("transfer_yes", link.id, _MANAGER2, prompt.orphan_confirm[3])
    assert ofx.links.get(link.id).owner_telegram_user_id == _MANAGER2
    assert ofx.garage.get_client_telegram_username(car2.id) == expected  # пустой — заполняется, свой — не трогается
