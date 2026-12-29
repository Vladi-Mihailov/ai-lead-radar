"""Telethon-клавиатуры/callback_data @GEShtrafbot.

Security-инвариант (см. design report и reader/public_bot/conversation.py):
callback_data подтверждения Add Car (b"addcar:yes:{номер}"/b"addcar:no:{номер}")
не несёт никакого telegram_user_id/task_id — номер только отсекает
устаревшую кнопку под вопросом про другой номер. Владение и идентичность
проверяются ИСКЛЮЧИТЕЛЬНО через event.sender_id + conversation_state (см.
ConversationController.handle_add_car_confirm) — callback_data сам по себе
не является доказательством ничего, кроме "какая кнопка была нажата"
(пользователь может переслать сообщение с кнопкой в свой собственный чат с
ботом или его callback_data теоретически может быть воспроизведён — но это
не даёт доступа ни к чьей чужой записи, потому что никакая чужая запись в
payload не упоминается).

🔎 Проверить сейчас и car-centric "📋 Мои авто" (ON/OFF/Delete, см. design
report про переработку UX) устроены немного иначе: их callback_data
ДЕЙСТВИТЕЛЬНО несёт subscription_id (иначе "выбрать одно из НЕСКОЛЬКИХ
авто" невозможно закодировать без идентификатора вообще), а my-car-* ещё и
page (чтобы "⬅️ Назад"/обновлённая карточка возвращали на ту же страницу
пагинации) — но тот же инвариант сохраняется на СЛЕДУЮЩЕМ уровне:
subscription_id сам по себе публичен и НЕ является доказательством
владения — ConversationController.handle_check_now_choice/
handle_my_car_open/handle_my_car_turn_on/handle_my_car_turn_off/
handle_my_car_delete_* вызывают SubscriptionService.
get_actionable_subscription()/check_now()/turn_on_car()/turn_off_car()/
delete_car(), которые ВСЕГДА заново проверяют владение по РЕАЛЬНОМУ
event.sender_id перед тем, как что-либо показать/сделать — то есть
подделанный/чужой subscription_id просто не пройдёт эту проверку,
независимо от того, насколько "правильно" он выглядит в callback_data.
page в my-car-* callback'ах — ТОЛЬКО для навигации (куда вернуться), не
идентификатор ресурса и не доказательство чего-либо.
"""

import re
from collections.abc import Callable

from telethon import Button

from reader.protocol_support.texts import OPERATOR_LABEL
from reader.public_bot.payable_amount_texts import REFRESH_BUTTON_LABEL as PAYABLE_AMOUNT_REFRESH_LABEL
from reader.public_bot.texts import (
    ADD_CAR_CONFIRM_LABEL,
    CLIENT_NAME_BUTTON_LABEL,
    TASK_CLIENT_CANCEL_BUTTON_LABEL,
    TASK_CLIENT_LINK_CONFIRM_BUTTON_LABEL,
    TASK_CLIENT_NAME_DELETE_BUTTON_LABEL,
    TASK_CLIENT_TELEGRAM_BUTTON_LABEL,
    TASK_CLIENT_UNLINK_BUTTON_LABEL,
    TASK_CLIENT_UNLINK_CONFIRM_BUTTON_LABEL,
    ADD_CAR_LABEL,
    BACK_BUTTON_LABEL,
    CANCEL_BUTTON_LABEL,
    CHECK_NOW_LABEL,
    DEBT_REFRESH_BUTTON_LABEL,
    DEBT_REFRESH_CONFIRM_BUTTON_LABEL,
    FINE_STATUS_BUTTON_LABEL,
    DELETE_CAR_BUTTON_LABEL,
    DELETE_CAR_CONFIRM_BUTTON_LABEL,
    HELP_LABEL,
    MY_CARS_LABEL,
    OSAGO_LABEL,
    PROTOCOL_CHECK_BACK_LABEL,
    PROTOCOL_CHECK_PROTOCOL_METHOD_LABEL,
    PROTOCOL_CHECK_VEHICLE_METHOD_LABEL,
    SEARCH_BACK_LABEL,
    SEARCH_LABEL,
    SEARCH_MENU_LABEL,
    SEARCH_NEW_LABEL,
    STATISTICS_LABEL,
    TRUSTED_RESUME_MONITORING_LABEL,
    TURKEY_BOT_LINK_LABEL,
    TURKEY_BOT_URL,
    TURN_OFF_BUTTON_LABEL,
    TURN_ON_BUTTON_LABEL,
)

_CHECK_NOW_PREFIX = b"checknow:"
STOP_NO = b"stopno"
_ADD_CLIENT_YES = b"addclient:yes"
_ADD_CLIENT_NO = b"addclient:no"
# Подтверждение Add Car (см. задачу "убрать выбор срока мониторинга") —
# вместо выбора срока. Без id: что подтверждается, решает conversation_state;
# номер из вопроса (ascii, через _encode_plate) лишь должен с ним совпасть.
_ADD_CAR_CONFIRM_YES_PREFIX = b"addcar:yes:"
_ADD_CAR_CONFIRM_NO_PREFIX = b"addcar:no:"
# «👤 Имя клиента» на подтверждении Add Car менеджера (номер — та же сверка
# с conversation_state, что и у ✅/Отмена).
_ADD_CAR_CLIENT_NAME_PREFIX = b"addcar:name:"
# «Данные клиента» на карточке машины менеджера: tcl:<действие>:<task_id>:<page>
# и для подтверждений (linkyes/unlinkyes) — ещё :<одноразовый код экрана>.
_TASK_CLIENT_PREFIX = b"tcl:"
TASK_CLIENT_ACTIONS = ("name", "tg", "delname", "unlink", "unlinkyes", "linkyes", "cancel")
_TASK_CLIENT_TOKEN_ACTIONS = ("unlinkyes", "linkyes")
# Кнопки выбора срока, которые бот больше не показывает, но которые
# остались в истории чатов (см. is_legacy_period_callback/
# decode_legacy_trusted_task_period_callback) — принимаются ТОЛЬКО с теми
# значениями, что бот когда-либо отправлял (allowlist).
_LEGACY_PERIOD_PREFIX = b"period:"
_LEGACY_PERIOD_CHOICES = (30, 90, 180, 365)
_LEGACY_TRUSTED_TASK_PERIOD_PREFIX = b"ttaskperiod:"
_LEGACY_TRUSTED_TASK_PERIOD_CHOICES = (15, 30, 90)
# Trusted-operator task-level admin (см. design report: пересмотр
# архитектуры) — task_id вместо subscription_id, отдельные префиксы, чтобы
# НИКОГДА не перепутать с subscription-based callback'ами выше (см.
# _decode_id — startswith конкретного префикса, коллизий по префиксу нет).
_TRUSTED_STOP_PICK_PREFIX = b"tstoppick:"
_TRUSTED_STOP_YES_PREFIX = b"tstopyes:"
# 📋 Мои авто пагинация (trusted task-level, см. design report) — page
# (0-indexed), НЕ task_id — сам по себе не даёт никаких привилегий:
# is_trusted() перепроверяется на каждом callback заново, а page вне
# диапазона просто кламп(ится) до ближайшей валидной страницы (см.
# ConversationController._format_trusted_tasks_page_reply).
_TRUSTED_TASKS_PAGE_PREFIX = b"ttaskspage:"

# Manager-facing "📋 Мои авто" ON/OFF + "▶️ Продолжить мониторинг" (см.
# design report про per-car monitoring toggle) — ОТДЕЛЬНЫЕ префиксы от
# _TRUSTED_STOP_*/_TRUSTED_TASKS_PAGE_PREFIX выше (коллизий по префиксу
# нет, см. _decode_id/_decode_id_page). task_id публичен, авторизация —
# ИСКЛЮЧИТЕЛЬНО server-side (is_trusted() + задача существует), тот же
# принцип, что и везде в этом модуле.
_TRUSTED_TASK_OPEN_PREFIX = b"ttaskopen:"
_TRUSTED_TASK_TOGGLE_PREFIX = b"ttasktoggle:"
_TRUSTED_TASK_CONTINUE_PREFIX = b"ttaskcontinue:"
# "🔎 Проверить разово" на карточке "мониторинг завершён/выключен" (см.
# задачу "expired Georgia Check Now UX") — ОТДЕЛЬНЫЙ префикс от
# _CHECK_NOW_PREFIX (тот — subscription-id self-service, этот — task-id
# trusted-admin, разные data model, см. decode_check_now_callback выше).
# Саму карточку бот больше не показывает (старая задача теперь сразу даёт
# разовую проверку без сохранения, см. задачу "GE-2"), но такие кнопки
# остаются в истории чатов менеджеров — callback продолжает работать.
_TRUSTED_CHECK_NOW_ONCE_PREFIX = b"tchecknowonce:"

# car-centric "📋 Мои авто" (см. design report про переработку UX) — для
# обычного (не-trusted) пользователя, subscription-based, ОТДЕЛЬНЫЕ
# префиксы от trusted task-level (_TRUSTED_*) и от старого subscription
# stop-picker'а (удалён вместе с ⛔ для обычных пользователей, см. design
# report п.8) — коллизий по префиксу нет (см. _decode_id/_decode_id_page).
_MY_CARS_PAGE_PREFIX = b"mycarspage:"
_MY_CAR_OPEN_PREFIX = b"mycaropen:"
_MY_CAR_TURN_ON_PREFIX = b"mycaron:"
_MY_CAR_TURN_OFF_PREFIX = b"mycaroff:"
_MY_CAR_DELETE_PREFIX = b"mycardel:"
_MY_CAR_DELETE_YES_PREFIX = b"mycardelyes:"
_MY_CAR_DELETE_NO_PREFIX = b"mycardelno:"
# Кнопки прежней карточки "срок истёк" обычного пользователя (см. задачу
# "align Georgia user check-now flow", O127PX62). Саму карточку бот больше
# не показывает (срока нет, см. задачу "убрать выбор срока мониторинга"),
# но её кнопки остались в истории чатов: "🔎 Проверить разово" — живой
# check, "▶️ Продолжить мониторинг" — то же, что "🔔 Включить уведомления"
# (см. handlers.py).
_MY_CAR_CHECK_NOW_ONCE_PREFIX = b"mycarchecknowonce:"
_MY_CAR_RESUME_PREFIX = b"mycarresume:"


# «📶 Интернет в Грузии» (reader/esim_shop): main.py ставит функцию, только если
# GESHTRAFBOT_ESIM_ENABLED включён: user_id -> подпись кнопки или None (пользователь не
# допущен). None (по умолчанию) или user_id=None — меню в точности прежнее.
ESIM_MENU_LABEL_FOR: Callable[[int], str | None] | None = None


def _esim_menu_label(user_id: int | None) -> str | None:
    hook = ESIM_MENU_LABEL_FOR
    if hook is None or user_id is None:
        return None
    try:
        return hook(user_id)
    except Exception:  # noqa: BLE001 - сбой раздела eSIM не ломает главное меню
        return None


def main_menu_keyboard(*, is_trusted: bool = False, user_id: int | None = None) -> list[list[Button]]:
    """is_trusted — управляет SEARCH_LABEL/STATISTICS_LABEL, доступными
    только trusted_operator_user_ids (см. reader/public_bot/handlers.py —
    единственное место, откуда сюда приходит True):

    - "🔎 Поиск" (SEARCH_LABEL) — см. задачу "manager/trusted Search":
      заменяет здесь бывшую "⛔ Остановить мониторинг" (STOP_LABEL, см.
      reader/public_bot/texts.py — константа и весь underlying flow
      сознательно НЕ удалены, задача явно требует "underlying
      functionality не удалять", просто эта кнопка ей больше не ведёт) —
      per-car ON/OFF в manager "📋 Мои авто" [STATUS] кнопке остаётся
      единственным штатным способом остановить мониторинг конкретной
      машины;
    - "📊 Статистика" — как и раньше, обычный клиент её никогда не видит.

    Обе trusted-only кнопки — ОДНА последняя строка (тот же layout, что
    и раньше у "📊 Статистика | ⛔ Остановить мониторинг").

    "🇹🇷 Штрафы Турции" (TURKEY_BOT_LINK_LABEL) — ОБЫЧНАЯ reply-кнопка
    (Button.text, см. design report "унификация UI": переход в Turkey-бот
    перенесён из отдельного companion-сообщения СЮДА, в постоянную
    клавиатуру) — сама по себе НЕ открывает URL (Telegram reply-кнопки не
    умеют быть URL-кнопками) — нажатие распознаётся как обычный текст (см.
    reader/public_bot/conversation.py::_handle_menu_label) и отвечает
    ОТДЕЛЬНЫМ сообщением с inline URL-кнопкой (см.
    turkey_bot_link_keyboard() ниже) — НЕ отправляется автоматически при
    показе главного меню.

    "📸 Проверить протокол" (PROTOCOL_CHECK_LABEL) в меню БОЛЬШЕ НЕ
    показывается (скрыта); сам flow не удалён — текст этой кнопки по-прежнему
    распознаётся в ConversationController._handle_menu_label.

    user_id — для кнопки раздела eSIM (только допущенным, см. ESIM_MENU_LABEL_FOR)."""
    esim_label = _esim_menu_label(user_id)
    rows = [
        [Button.text(ADD_CAR_LABEL, resize=True), Button.text(MY_CARS_LABEL, resize=True)],
        # ОСАГО выше, межстрановой переход на штрафы ниже (см. задачу
        # "swap OSAGO and cross-country fines button positions") -- чисто
        # порядок кнопок, ни один handler/URL/текст не менялся.
        [Button.text(CHECK_NOW_LABEL, resize=True), Button.text(OSAGO_LABEL, resize=True)],
    ]
    if is_trusted:
        # Меню менеджера НЕ меняется: «👨‍💼 Оператор» — только у пользователей
        # (менеджеры работают через группу поддержки, см. reader/protocol_support).
        rows.append([Button.text(STATISTICS_LABEL, resize=True), Button.text(SEARCH_LABEL, resize=True)])
        rows.append([Button.text(HELP_LABEL, resize=True), Button.text(TURKEY_BOT_LINK_LABEL, resize=True)])
        if esim_label:
            rows.append([Button.text(esim_label, resize=True)])
        return rows
    # Пользователь: «👨‍💼 Оператор» — на месте «ℹ️ Справка» (сразу под
    # «🔎 Проверить сейчас»), «ℹ️ Справка» — отдельной последней строкой.
    rows.append([Button.text(OPERATOR_LABEL, resize=True), Button.text(TURKEY_BOT_LINK_LABEL, resize=True)])
    last = [Button.text(HELP_LABEL, resize=True)]
    if esim_label:
        last.append(Button.text(esim_label, resize=True))
    rows.append(last)
    return rows


def turkey_bot_link_keyboard() -> list[list[Button]]:
    """Inline URL-кнопка перехода в Turkey-бот (см. design report "связать
    Georgian bot и Turkey bot взаимными кнопками перехода") — ОТДЕЛЬНАЯ
    разметка (не часть main_menu_keyboard(), см. её докстрок про то, почему
    их нельзя смешать в одном сообщении). Button.url (не callback) —
    открывает t.me/ProtocolTRbot напрямую, ничего не кодирует и не
    проверяет на стороне бота."""
    return [[Button.url(TURKEY_BOT_LINK_LABEL, TURKEY_BOT_URL)]]


def add_client_decision_keyboard() -> list[list[Button]]:
    """"👤 Добавить Telegram клиента?" — trusted-оператор, сразу после
    ввода номера авто (см. design report: username клиента больше НЕ
    обязателен для постановки на мониторинг)."""
    return [[
        Button.inline("OK", _ADD_CLIENT_YES),
        Button.inline("Отмена", _ADD_CLIENT_NO),
    ]]


def decode_add_client_decision_callback(data: bytes | None) -> bool | None:
    """True — оператор нажал OK (хочет указать клиента), False — Отмена
    (мониторинг без клиента). None — этот callback_data не про этот шаг
    вовсе (вызывающий код должен пробовать следующий decode_*, а не
    трактовать None как "Отмена")."""
    if data == _ADD_CLIENT_YES:
        return True
    if data == _ADD_CLIENT_NO:
        return False
    return None


def add_car_confirm_keyboard(car_number: str, *, client_name_button: bool = False) -> list[list[Button]]:
    """client_name_button — менеджер добавляет машину: можно указать имя
    клиента (необязательно, см. texts.CLIENT_NAME_PROMPT)."""
    rows = [[
        Button.inline(ADD_CAR_CONFIRM_LABEL, _encode_plate(_ADD_CAR_CONFIRM_YES_PREFIX, car_number)),
        Button.inline(CANCEL_BUTTON_LABEL, _encode_plate(_ADD_CAR_CONFIRM_NO_PREFIX, car_number)),
    ]]
    if client_name_button:
        rows.append([Button.inline(CLIENT_NAME_BUTTON_LABEL, _encode_plate(_ADD_CAR_CLIENT_NAME_PREFIX, car_number))])
    return rows


def decode_add_car_client_name_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _ADD_CAR_CLIENT_NAME_PREFIX)


def encode_task_client_callback(action: str, task_id: int, page: int, token: str | None = None) -> bytes:
    tail = f":{token}" if token else ""
    return _TASK_CLIENT_PREFIX + f"{action}:{task_id}:{page}{tail}".encode("ascii")


def decode_task_client_callback(data: bytes | None) -> tuple[str, int, int, str | None] | None:
    """(действие, task_id, page, код экрана) — task_id публичен и НЕ
    доказывает авторизацию: is_trusted() перепроверяется в
    handle_task_client_action; подтверждения (linkyes/unlinkyes) — только
    с одноразовым кодом экрана, остальные — без него."""
    if not data or not data.startswith(_TASK_CLIENT_PREFIX):
        return None
    parts = data[len(_TASK_CLIENT_PREFIX):].decode("ascii", "replace").split(":")
    if len(parts) not in (3, 4) or parts[0] not in TASK_CLIENT_ACTIONS:
        return None
    if not (parts[1].isdigit() and parts[2].isdigit()):
        return None
    needs_token = parts[0] in _TASK_CLIENT_TOKEN_ACTIONS
    if needs_token != (len(parts) == 4) or (needs_token and not parts[3].isalnum()):
        return None
    return parts[0], int(parts[1]), int(parts[2]), parts[3] if needs_token else None


def decode_add_car_confirm_callback(data: bytes | None) -> tuple[bool, str] | None:
    """(True, номер) — "✅ Добавить", (False, номер) — "Отмена", None —
    этот callback_data не про подтверждение Add Car."""
    car_number = _decode_plate(data, _ADD_CAR_CONFIRM_YES_PREFIX)
    if car_number is not None:
        return True, car_number
    car_number = _decode_plate(data, _ADD_CAR_CONFIRM_NO_PREFIX)
    if car_number is not None:
        return False, car_number
    return None


def is_legacy_period_callback(data: bytes | None) -> bool:
    """Старая кнопка выбора срока Add Car ("30 дней" и т.п.) из истории
    чата — срок больше не выбирается, такое нажатие работает как "✅
    Добавить" (см. handlers.py). Только значения, которые бот когда-либо
    отправлял (allowlist, а не "любое целое число")."""
    return _decode_id(data, _LEGACY_PERIOD_PREFIX, allowlist=_LEGACY_PERIOD_CHOICES) is not None


def _decode_id(data: bytes | None, prefix: bytes, *, allowlist: tuple[int, ...] | None = None) -> int | None:
    if not data or not data.startswith(prefix):
        return None
    try:
        value = int(data[len(prefix):])
    except ValueError:
        return None
    if allowlist is not None and value not in allowlist:
        return None
    return value


def decode_check_now_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _CHECK_NOW_PREFIX)


def options_keyboard(options: list[tuple[int, str]], *, prefix: bytes) -> list[list[Button]]:
    """Один subscription_id на кнопку — см. модуль docstring про то, почему
    это безопасно (owner-check происходит при нажатии, не здесь)."""
    return [
        [Button.inline(f"🚗 {label}", prefix + str(subscription_id).encode("ascii"))]
        for subscription_id, label in options
    ]


def check_now_options_keyboard(options: list[tuple[int, str]]) -> list[list[Button]]:
    return options_keyboard(options, prefix=_CHECK_NOW_PREFIX)


def _encode_id_page(prefix: bytes, id_: int, page: int) -> bytes:
    return prefix + str(id_).encode("ascii") + b":" + str(page).encode("ascii")


def _decode_id_page(data: bytes | None, prefix: bytes) -> tuple[int, int] | None:
    """(id, page) — используется всеми car-centric "📋 Мои авто"
    callback'ами (см. модуль docstring): id — ресурс (subscription_id),
    page — куда вернуться после действия/отмены. Ровно два числовых
    сегмента, разделённых ':' — что угодно ещё (лишние ':', нечисловые
    сегменты) трактуется как невалидный/чужой callback, а не как ошибка."""
    if not data or not data.startswith(prefix):
        return None
    parts = data[len(prefix):].split(b":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def encode_my_cars_page_callback(page: int) -> bytes:
    return _MY_CARS_PAGE_PREFIX + str(page).encode("ascii")


def decode_my_cars_page_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _MY_CARS_PAGE_PREFIX)


def encode_my_car_open_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_OPEN_PREFIX, subscription_id, page)


def decode_my_car_open_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_OPEN_PREFIX)


def encode_my_car_turn_on_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_TURN_ON_PREFIX, subscription_id, page)


def decode_my_car_turn_on_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_TURN_ON_PREFIX)


def encode_my_car_turn_off_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_TURN_OFF_PREFIX, subscription_id, page)


def decode_my_car_turn_off_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_TURN_OFF_PREFIX)


def encode_my_car_delete_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_DELETE_PREFIX, subscription_id, page)


def decode_my_car_delete_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_DELETE_PREFIX)


def encode_my_car_delete_confirm_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_DELETE_YES_PREFIX, subscription_id, page)


def decode_my_car_delete_confirm_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_DELETE_YES_PREFIX)


def encode_my_car_delete_cancel_callback(subscription_id: int, page: int) -> bytes:
    return _encode_id_page(_MY_CAR_DELETE_NO_PREFIX, subscription_id, page)


def decode_my_car_delete_cancel_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _MY_CAR_DELETE_NO_PREFIX)


def encode_my_car_check_now_once_callback(subscription_id: int) -> bytes:
    return _MY_CAR_CHECK_NOW_ONCE_PREFIX + str(subscription_id).encode("ascii")


def decode_my_car_check_now_once_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _MY_CAR_CHECK_NOW_ONCE_PREFIX)


def encode_my_car_resume_callback(subscription_id: int) -> bytes:
    return _MY_CAR_RESUME_PREFIX + str(subscription_id).encode("ascii")


def decode_my_car_resume_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _MY_CAR_RESUME_PREFIX)


def my_cars_page_keyboard(
    cars: list[tuple[int, str]], *, page: int, total_pages: int,
) -> list[list[Button]]:
    """Автомобиль — сама кнопка (см. design report про car-centric "📋 Мои
    авто"): cars — (subscription_id, label), label уже содержит эмодзи/
    номер/ON-OFF (см. texts.format_car_button_label). Пагинация (◀️/
    индикатор/▶️) — та же схема, что и у trusted_tasks_page_keyboard, но
    отдельными callback'ами (_MY_CARS_PAGE_PREFIX), не task-level; строка
    пагинации не добавляется вовсе, если все автомобили помещаются на одну
    страницу (нечего листать)."""
    rows = [
        [Button.inline(label, encode_my_car_open_callback(subscription_id, page))]
        for subscription_id, label in cars
    ]
    if total_pages > 1:
        back_page = max(page - 1, 0)
        next_page = min(page + 1, total_pages - 1)
        rows.append([
            Button.inline("◀️ Назад", encode_my_cars_page_callback(back_page)),
            Button.inline(f"{page + 1} / {total_pages}", encode_my_cars_page_callback(page)),
            Button.inline("Вперёд ▶️", encode_my_cars_page_callback(next_page)),
        ])
    return rows


def car_detail_keyboard(
    subscription_id: int, *, monitoring_state: str, page: int,
) -> list[list[Button]]:
    """monitoring_state — "ON"/"OFF" (см. texts.car_monitoring_state) —
    определяет, какую кнопку-переключатель показать: ON -> "🔕 Отключить
    уведомления", OFF -> "🔔 Включить уведомления" (в т.ч. для подписки,
    чей срок истёк до перехода на бессрочный мониторинг — см.
    SubscriptionService.turn_on_car). 🔎 Проверить сейчас
    переиспользует ТОТ ЖЕ callback/handler, что и обычный picker (см.
    _CHECK_NOW_PREFIX/decode_check_now_callback/handle_check_now_choice) —
    работает независимо от ON/OFF (см. design report: "Check Now должен
    работать даже если OFF")."""
    rows = [[Button.inline(CHECK_NOW_LABEL, _CHECK_NOW_PREFIX + str(subscription_id).encode("ascii"))]]
    if monitoring_state == "ON":
        rows.append([
            Button.inline(TURN_OFF_BUTTON_LABEL, encode_my_car_turn_off_callback(subscription_id, page)),
        ])
    elif monitoring_state == "OFF":
        rows.append([
            Button.inline(TURN_ON_BUTTON_LABEL, encode_my_car_turn_on_callback(subscription_id, page)),
        ])
    rows.append([
        Button.inline(DELETE_CAR_BUTTON_LABEL, encode_my_car_delete_callback(subscription_id, page)),
    ])
    rows.append([Button.inline(BACK_BUTTON_LABEL, encode_my_cars_page_callback(page))])
    return rows


def car_delete_confirm_keyboard(subscription_id: int, *, page: int) -> list[list[Button]]:
    return [[
        Button.inline(DELETE_CAR_CONFIRM_BUTTON_LABEL, encode_my_car_delete_confirm_callback(subscription_id, page)),
        Button.inline(CANCEL_BUTTON_LABEL, encode_my_car_delete_cancel_callback(subscription_id, page)),
    ]]


def decode_trusted_stop_pick_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _TRUSTED_STOP_PICK_PREFIX)


def decode_trusted_stop_confirm_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _TRUSTED_STOP_YES_PREFIX)


def trusted_stop_options_keyboard(options: list[tuple[int, str]]) -> list[list[Button]]:
    return options_keyboard(options, prefix=_TRUSTED_STOP_PICK_PREFIX)


def encode_trusted_tasks_page_callback(page: int) -> bytes:
    return _TRUSTED_TASKS_PAGE_PREFIX + str(page).encode("ascii")


def decode_trusted_tasks_page_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _TRUSTED_TASKS_PAGE_PREFIX)


def encode_trusted_task_open_callback(task_id: int, page: int) -> bytes:
    return _encode_id_page(_TRUSTED_TASK_OPEN_PREFIX, task_id, page)


def decode_trusted_task_open_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _TRUSTED_TASK_OPEN_PREFIX)


def encode_trusted_task_toggle_callback(task_id: int, page: int) -> bytes:
    return _encode_id_page(_TRUSTED_TASK_TOGGLE_PREFIX, task_id, page)


def decode_trusted_task_toggle_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _TRUSTED_TASK_TOGGLE_PREFIX)


def encode_trusted_task_continue_callback(task_id: int, page: int) -> bytes:
    return _encode_id_page(_TRUSTED_TASK_CONTINUE_PREFIX, task_id, page)


def decode_trusted_task_continue_callback(data: bytes | None) -> tuple[int, int] | None:
    return _decode_id_page(data, _TRUSTED_TASK_CONTINUE_PREFIX)


def encode_trusted_check_now_once_callback(task_id: int) -> bytes:
    return _TRUSTED_CHECK_NOW_ONCE_PREFIX + str(task_id).encode("ascii")


def decode_trusted_check_now_once_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _TRUSTED_CHECK_NOW_ONCE_PREFIX)


def decode_legacy_trusted_task_period_callback(data: bytes | None) -> tuple[int, int] | None:
    """Старая кнопка менеджера "15/30/90 дней" из истории чата —
    (task_id, page), если callback_data РОВНО "ttaskperiod:{task_id}:{days}:
    {page}" с days из тех, что бот отправлял (allowlist); иначе None. Срок
    больше не выбирается — нажатие работает как "▶️ Продолжить мониторинг"
    (см. handlers.py, ConversationController.handle_trusted_task_continue)."""
    if not data or not data.startswith(_LEGACY_TRUSTED_TASK_PERIOD_PREFIX):
        return None
    parts = data[len(_LEGACY_TRUSTED_TASK_PERIOD_PREFIX):].split(b":")
    if len(parts) != 3:
        return None
    try:
        task_id, days, page = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if days not in _LEGACY_TRUSTED_TASK_PERIOD_CHOICES:
        return None
    return task_id, page


def _format_trusted_task_toggle_label(*, is_on: bool) -> str:
    """Правая кнопка (см. design report "переделываем строки" — длинный
    текст в ЛЕВОЙ кнопке обрезался Telegram'ом, слова ON/OFF убраны
    совсем): "🟢" для ON, "⚪" для OFF. Срока нет (см. задачу "убрать выбор
    срока мониторинга") — дата окончания больше не показывается."""
    return "🟢" if is_on else "⚪"


def trusted_tasks_page_keyboard(
    options: list[tuple[int, str, str, bool]], *, page: int, total_pages: int,
) -> list[list[Button]]:
    """Manager-facing "📋 Мои авто" (см. design report про per-car
    monitoring toggle + задачу "унифицировать оба интерфейса Georgia/
    Turkey" — [CAR_NUMBER] [@username/—] [STATUS]) — options: (task_id,
    car_number, owner_display, is_on), РОВНО ТРИ кнопки на строку:

    ЛЕВАЯ — car_number (см. design report "переделываем строки" — 🚗
    убран, иначе длинные номера обрезаются Telegram'ом), открывает
    карточку этой машины (статус/последняя проверка, см.
    encode_trusted_task_open_callback/ConversationController.
    handle_trusted_task_open/texts.format_trusted_task_detail).

    СРЕДНЯЯ — owner_display, уже готовая строка "@username" владельца
    (см. ConversationController._owner_username_for_car/
    texts.format_owner_username_button — НИКОГДА "@None"/"None"/пустая
    кнопка, "—" если владелец неизвестен) — чисто информационная, НЕ
    меняет monitoring/status: callback_data — тот же безопасный no-op,
    что и у среднего пагинационного индикатора ниже
    (encode_trusted_tasks_page_callback(page) — переоткрывает ту же
    страницу, не раскрывает никаких дополнительных данных, отдельный
    callback-тип не понадобился).

    ПРАВАЯ — "🟢"/"⚪"-переключатель (см.
    _format_trusted_task_toggle_label, encode_trusted_task_toggle_callback)
    — семантика/действие не изменились.

    callback_data car/status-кнопок по-прежнему строится ИСКЛЮЧИТЕЛЬНО из
    task_id, owner_display на него не влияет.

    [◀️ Назад] [N / M] [Вперёд ▶️] — пагинация тем же приёмом, что и
    раньше: Back на первой странице и Next на последней — no-op (кламп к
    той же странице), средняя кнопка-индикатор — тоже no-op."""
    rows = [
        [
            Button.inline(car_number, encode_trusted_task_open_callback(task_id, page)),
            Button.inline(owner_display, encode_trusted_tasks_page_callback(page)),
            Button.inline(
                _format_trusted_task_toggle_label(is_on=is_on),
                encode_trusted_task_toggle_callback(task_id, page),
            ),
        ]
        for task_id, car_number, owner_display, is_on in options
    ]
    if total_pages > 1:
        back_page = max(page - 1, 0)
        next_page = min(page + 1, total_pages - 1)
        rows.append([
            Button.inline("◀️ Назад", encode_trusted_tasks_page_callback(back_page)),
            Button.inline(f"{page + 1} / {total_pages}", encode_trusted_tasks_page_callback(page)),
            Button.inline("Вперёд ▶️", encode_trusted_tasks_page_callback(next_page)),
        ])
    return rows


def trusted_task_detail_keyboard(
    *, page: int, task_id: int | None = None, has_client_name: bool = False, can_unlink: bool = False,
) -> list[list[Button]]:
    """Карточка одной машины (см. design report) — "⬅️ Назад" на "📋 Мои
    авто" (ту же page). task_id — кнопки «Данных клиента»: имя, Telegram,
    удалить имя (has_client_name), отвязать Telegram (can_unlink —
    есть привязки, сделанные менеджером)."""
    rows: list[list[Button]] = []
    if task_id is not None:
        rows.append([
            Button.inline(CLIENT_NAME_BUTTON_LABEL, encode_task_client_callback("name", task_id, page)),
            Button.inline(TASK_CLIENT_TELEGRAM_BUTTON_LABEL, encode_task_client_callback("tg", task_id, page)),
        ])
        extra = []
        if has_client_name:
            extra.append(Button.inline(TASK_CLIENT_NAME_DELETE_BUTTON_LABEL, encode_task_client_callback("delname", task_id, page)))
        if can_unlink:
            extra.append(Button.inline(TASK_CLIENT_UNLINK_BUTTON_LABEL, encode_task_client_callback("unlink", task_id, page)))
        if extra:
            rows.append(extra)
    rows.append([Button.inline(BACK_BUTTON_LABEL, encode_trusted_tasks_page_callback(page))])
    return rows


def task_client_cancel_keyboard(task_id: int, *, page: int) -> list[list[Button]]:
    """Под вводом имени/Telegram клиента: «❌ Отмена» — назад к карточке."""
    return [[Button.inline(TASK_CLIENT_CANCEL_BUTTON_LABEL, encode_task_client_callback("cancel", task_id, page))]]


def task_client_confirm_keyboard(action: str, task_id: int, *, page: int, token: str) -> list[list[Button]]:
    """Подтверждение привязки (linkyes) или отвязки (unlinkyes) Telegram
    клиента — с одноразовым кодом экрана; «❌ Отмена» — назад к карточке."""
    label = TASK_CLIENT_LINK_CONFIRM_BUTTON_LABEL if action == "linkyes" else TASK_CLIENT_UNLINK_CONFIRM_BUTTON_LABEL
    return [[
        Button.inline(label, encode_task_client_callback(action, task_id, page, token)),
        Button.inline(TASK_CLIENT_CANCEL_BUTTON_LABEL, encode_task_client_callback("cancel", task_id, page)),
    ]]


def trusted_task_off_keyboard(task_id: int, *, page: int) -> list[list[Button]]:
    """Экран "▶️ Продолжить мониторинг" (см. design report) — "⬅️ Назад"
    возвращает на "📋 Мои авто" (ту же page, см. design report: "Ещё один
    Назад возвращает в 📋 Мои авто")."""
    return [
        [Button.inline(TRUSTED_RESUME_MONITORING_LABEL, encode_trusted_task_continue_callback(task_id, page))],
        [Button.inline(BACK_BUTTON_LABEL, encode_trusted_tasks_page_callback(page))],
    ]


def trusted_stop_confirm_keyboard(task_id: int, *, label: str) -> list[list[Button]]:
    """label — "⛔ Остановить" или "⛔ Остановить для всех" в зависимости
    от того, есть ли у задачи ещё actionable client-подписки (см.
    reader/public_bot/texts.py::trusted_stop_confirm_button_label) —
    вычисляется вызывающим кодом (ConversationController), не здесь."""
    return [[
        Button.inline(label, _TRUSTED_STOP_YES_PREFIX + str(task_id).encode("ascii")),
        Button.inline("Отмена", STOP_NO),
    ]]


# Trusted-manager "🔄 Обновить задолженности" (см. задачу "OPTIONAL DEBT
# REFRESH") — без id/task_id вовсе: refresh всегда над ТЕКУЩИМ полным
# списком известных штрафов (см. DebtRefreshService.list_debt_rows), а не
# над каким-то конкретным выбором, поэтому payload — фиксированные
# константы, тот же принцип, что и STOP_NO. Отдельные (не переиспользующие
# _TRUSTED_STOP_*/STOP_NO) константы — коллизий по префиксу нет, но и по
# смыслу это другой, независимый flow (см. reader/public_bot/conversation.py::
# handle_debt_refresh_pick/handle_debt_refresh_confirm/handle_debt_refresh_cancel).
_DEBT_REFRESH_PICK = b"debtrefreshpick"
_DEBT_REFRESH_YES = b"debtrefreshyes"
_DEBT_REFRESH_NO = b"debtrefreshno"
# Пагинация itemized-списка "🚨 Известные штрафы" (см. задачу п.2) — тот же
# принцип, что и _TRUSTED_TASKS_PAGE_PREFIX: page публичен, НЕ доказательство
# авторизации (is_trusted() перепроверяется в handle_debt_list_page).
_DEBT_LIST_PAGE_PREFIX = b"debtlistpage:"


def decode_debt_refresh_pick_callback(data: bytes | None) -> bool:
    return data == _DEBT_REFRESH_PICK


def decode_debt_refresh_confirm_callback(data: bytes | None) -> bool:
    return data == _DEBT_REFRESH_YES


def decode_debt_refresh_cancel_callback(data: bytes | None) -> bool:
    return data == _DEBT_REFRESH_NO


def encode_debt_list_page_callback(page: int) -> bytes:
    return _DEBT_LIST_PAGE_PREFIX + str(page).encode("ascii")


def decode_debt_list_page_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _DEBT_LIST_PAGE_PREFIX)


# Листание ОДНОГО отчёта статистики (см. ConversationController.
# handle_debt_report_page): report_id — случайный код отчёта, страницы
# которого бот запомнил при формировании, поэтому старый отчёт листается
# своими данными, а не текущими. Кнопки старого формата (_DEBT_LIST_PAGE_
# PREFIX, сообщения до этого изменения) продолжают работать как раньше.
_DEBT_REPORT_PAGE_PREFIX = b"debtpg:"
_DEBT_REPORT_ID_RE = re.compile(r"[0-9a-f]{8,16}")


def encode_debt_report_page_callback(report_id: str, page: int) -> bytes:
    return _DEBT_REPORT_PAGE_PREFIX + f"{report_id}:{page}".encode("ascii")


def decode_debt_report_page_callback(data: bytes | None) -> tuple[str, int] | None:
    if not data or not data.startswith(_DEBT_REPORT_PAGE_PREFIX):
        return None
    report_id, _, raw_page = data[len(_DEBT_REPORT_PAGE_PREFIX):].decode("ascii", "replace").partition(":")
    if not _DEBT_REPORT_ID_RE.fullmatch(report_id) or not raw_page.isdigit():
        return None
    return report_id, int(raw_page)


def debt_statistics_keyboard(
    *, page: int | None, total_pages: int | None, fine_status_button: bool = False, report_id: str | None = None,
) -> list[list[Button]]:
    """Клавиатура ПОД сообщением 📊 Статистика, когда debt_refresh
    доступен (см. BotReply.debt_refresh_available) — пагинация itemized-
    списка (только если он не пуст И страниц больше одной, см.
    total_pages) ПЛЮС кнопка проверки, одно сообщение, несколько строк
    кнопок (Telegram допускает несколько рядов в одной inline-клавиатуре,
    в отличие от одновременного reply+inline на одном сообщении, см.
    ConversationController._format_statistics_reply). report_id — кнопки
    листания этого отчёта (encode_debt_report_page_callback); без него —
    прежний формат."""
    rows: list[list[Button]] = []
    if total_pages is not None and total_pages > 1 and page is not None:
        back_page = max(0, page - 1)
        next_page = min(total_pages - 1, page + 1)

        def _page_data(target: int) -> bytes:
            if report_id is not None:
                return encode_debt_report_page_callback(report_id, target)
            return encode_debt_list_page_callback(target)

        rows.append([
            Button.inline("◀️ Назад", _page_data(back_page)),
            Button.inline(f"{page + 1} / {total_pages}", _page_data(page)),
            Button.inline("Вперёд ▶️", _page_data(next_page)),
        ])
    rows.append([Button.inline(DEBT_REFRESH_BUTTON_LABEL, _DEBT_REFRESH_PICK)])
    if fine_status_button:
        rows.append([Button.inline(FINE_STATUS_BUTTON_LABEL, _FINE_STATUS_ASK)])
    return rows


# ==== "🧾 Статусы оплаты" (см. reader/fines/payment_status.py) — trusted-
# manager-only; id статуса в callback_data публичен и НЕ доказывает
# авторизацию: is_trusted() перепроверяется в каждом handle_fine_status_*
# (см. ConversationController). ====
_FINE_STATUS_ASK = b"fstask"
_FINE_STATUS_OPEN_PREFIX = b"fsto:"
_FINE_STATUS_ACTION_PREFIX = b"fsta:"
_FINE_STATUS_CONFIRM_PREFIX = b"fsty:"
_FINE_STATUS_CANCEL_PREFIX = b"fstn:"
_FINE_STATUS_BACK_PREFIX = b"fstb:"
FINE_STATUS_ACTIONS = ("paid", "failed", "text", "unpaid")


def is_fine_status_ask_callback(data: bytes | None) -> bool:
    return data == _FINE_STATUS_ASK


def encode_fine_status_open_callback(status_id: int) -> bytes:
    return _FINE_STATUS_OPEN_PREFIX + str(status_id).encode("ascii")


def decode_fine_status_open_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _FINE_STATUS_OPEN_PREFIX)


def encode_fine_status_action_callback(status_id: int, action: str) -> bytes:
    return _FINE_STATUS_ACTION_PREFIX + f"{status_id}:{action}".encode("ascii")


def decode_fine_status_action_callback(data: bytes | None) -> tuple[int, str] | None:
    if not data or not data.startswith(_FINE_STATUS_ACTION_PREFIX):
        return None
    raw_id, _, action = data[len(_FINE_STATUS_ACTION_PREFIX):].decode("ascii", "replace").partition(":")
    if action not in FINE_STATUS_ACTIONS:
        return None
    try:
        return int(raw_id), action
    except ValueError:
        return None


def encode_fine_status_confirm_callback(status_id: int, token: str) -> bytes:
    """token — одноразовый код экрана подтверждения (см.
    ConversationController._fine_status_confirm_reply): кнопка со старого
    экрана не применит действие, показанное на другом экране."""
    return _FINE_STATUS_CONFIRM_PREFIX + f"{status_id}:{token}".encode("ascii")


def decode_fine_status_confirm_callback(data: bytes | None) -> tuple[int, str] | None:
    if not data or not data.startswith(_FINE_STATUS_CONFIRM_PREFIX):
        return None
    raw_id, _, token = data[len(_FINE_STATUS_CONFIRM_PREFIX):].decode("ascii", "replace").partition(":")
    if not token or not token.isalnum():
        return None
    try:
        return int(raw_id), token
    except ValueError:
        return None


def encode_fine_status_cancel_callback(status_id: int) -> bytes:
    return _FINE_STATUS_CANCEL_PREFIX + str(status_id).encode("ascii")


def decode_fine_status_cancel_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _FINE_STATUS_CANCEL_PREFIX)


def encode_fine_status_back_callback(status_id: int) -> bytes:
    return _FINE_STATUS_BACK_PREFIX + str(status_id).encode("ascii")


def decode_fine_status_back_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _FINE_STATUS_BACK_PREFIX)


def debt_refresh_confirm_keyboard() -> list[list[Button]]:
    return [[
        Button.inline(DEBT_REFRESH_CONFIRM_BUTTON_LABEL, _DEBT_REFRESH_YES),
        Button.inline("❌ Отмена", _DEBT_REFRESH_NO),
    ]]


_PAYMENT_HELP_BUTTON_LABEL = "💳 Оплатить в рублях"
_INSURANCE_BUTTON_LABEL = "🚗 ОСАГО Грузии"


def owner_fine_cta_buttons(contact_username: str) -> list[list[Button]]:
    """Коммерческий CTA под owner-уведомлением о новом штрафе — ТОЛЬКО
    owner, trusted_operator и операторский чат этих кнопок не получают. Обе
    кнопки — один ряд (утверждённый макет), обе ведут на одну и ту же
    destination.

    contact_username — БЕЗ ведущего "@" (см. settings.public_bot.
    payment_help_contact_username) — destination задаётся конфигом, не
    hardcoded здесь, только шаблон ссылки t.me/<username>."""
    url = f"https://t.me/{contact_username}"
    return [[
        Button.url(_PAYMENT_HELP_BUTTON_LABEL, url),
        Button.url(_INSURANCE_BUTTON_LABEL, url),
    ]]



# «🔄 Уточнить сумму» (см. reader/public_bot/payable_amount_service.py) —
# subscription_id публичен, владение перепроверяется при нажатии (тот же
# принцип, что и у «🔎 Проверить сейчас»).
_PAYABLE_AMOUNT_REFRESH_PREFIX = b"amtref:"


def payable_amount_refresh_callback(subscription_id: int) -> bytes:
    return _PAYABLE_AMOUNT_REFRESH_PREFIX + str(subscription_id).encode("ascii")


def decode_payable_amount_refresh_callback(data: bytes | None) -> int | None:
    return _decode_id(data, _PAYABLE_AMOUNT_REFRESH_PREFIX)


def payable_amount_card_buttons(
    subscription_id: int, *, contact_username: str, include_payment: bool,
) -> list[list[Button]]:
    """[🔄 Уточнить сумму], под ним — прежний ряд оплаты (только владельцу)."""
    rows = [[Button.inline(PAYABLE_AMOUNT_REFRESH_LABEL, payable_amount_refresh_callback(subscription_id))]]
    if include_payment:
        rows.extend(owner_fine_cta_buttons(contact_username))
    return rows

# ==== manager/trusted Search (см. задачу "manager/trusted Search") —
# ТОЛЬКО trusted-facing клавиатуры, self-service не затронут. Query
# (username/car_number) кодируется В ОТКРЫТУЮ в callback_data — тот же
# принцип, что и везде в этом модуле: query публичен, НЕ является
# доказательством авторизации (is_trusted() перепроверяется на каждом
# handle_search_* заново, см. reader/public_bot/conversation.py). Оба
# нормализованных формата (username — reader/public_bot/validation.py::
# normalize_telegram_username, car_number — reader/fines/validation.py::
# normalize_car_number) никогда не содержат ":" — split(":") безопасен. ====

_SEARCH_BACK_CALLBACK = b"searchback"
_SEARCH_NEW_CALLBACK = b"searchnew"
_SEARCH_PAGE_PREFIX = b"searchpage:"
_SEARCH_QUERY_TYPES = ("username", "car", "person")


def encode_search_back_callback() -> bytes:
    return _SEARCH_BACK_CALLBACK


def decode_search_back_callback(data: bytes | None) -> bool:
    return data == _SEARCH_BACK_CALLBACK


def encode_search_new_callback() -> bytes:
    return _SEARCH_NEW_CALLBACK


def decode_search_new_callback(data: bytes | None) -> bool:
    return data == _SEARCH_NEW_CALLBACK


def encode_search_page_callback(query_type: str, query: str, page: int) -> bytes:
    return _SEARCH_PAGE_PREFIX + f"{query_type}:{query}:{page}".encode()


def decode_search_page_callback(data: bytes | None) -> tuple[str, str, int] | None:
    """None для чего угодно, кроме РОВНО трёх сегментов с query_type из
    _SEARCH_QUERY_TYPES (allowlist, тот же принцип, что и у
    decode_legacy_trusted_task_period_callback — не доверяет произвольному
    query_type/пустому query из чужого/подделанного callback_data)."""
    if not data or not data.startswith(_SEARCH_PAGE_PREFIX):
        return None
    try:
        remainder = data[len(_SEARCH_PAGE_PREFIX):].decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    parts = remainder.split(":")
    if len(parts) != 3:
        return None
    query_type, query, page_text = parts
    if query_type not in _SEARCH_QUERY_TYPES or not query:
        return None
    try:
        page = int(page_text)
    except ValueError:
        return None
    return query_type, query, page


def search_entry_keyboard() -> list[list[Button]]:
    """Экран ввода запроса (см. texts.SEARCH_ENTRY_TEXT) — единственная
    кнопка "↩️ Назад", возвращает в главное меню."""
    return [[Button.inline(SEARCH_BACK_LABEL, encode_search_back_callback())]]


def search_result_keyboard(
    *, query_type: str, query: str, page: int, total_pages: int,
) -> list[list[Button]]:
    """Экран результата (найден он или нет, см. texts.format_search_results/
    format_search_not_found) — пагинация (если total_pages > 1, тот же
    приём "Back на первой/Next на последней — no-op", что и у
    trusted_tasks_page_keyboard) + [🔎 Новый поиск][↩️ В меню]. "↩️ В
    меню" переиспользует ТОТ ЖЕ callback, что и "↩️ Назад" на экране
    ввода (encode_search_back_callback) — оба ведут в главное меню,
    разный текст кнопки под разный экран, одна и та же серверная логика
    (handle_search_back)."""
    rows = []
    if total_pages > 1:
        back_page = max(page - 1, 0)
        next_page = min(page + 1, total_pages - 1)
        rows.append([
            Button.inline("◀️ Назад", encode_search_page_callback(query_type, query, back_page)),
            Button.inline(f"{page + 1} / {total_pages}", encode_search_page_callback(query_type, query, page)),
            Button.inline("Вперёд ▶️", encode_search_page_callback(query_type, query, next_page)),
        ])
    rows.append([
        Button.inline(SEARCH_NEW_LABEL, encode_search_new_callback()),
        Button.inline(SEARCH_MENU_LABEL, encode_search_back_callback()),
    ])
    return rows


# ==== "📸 Проверить протокол" (см. задачу) — Georgia-only, не привязан ни
# к одному существующему автомобилю/подписке (см. задачу п.10) —
# callback_data несёт ТОЛЬКО выбор метода/направление "назад", никогда
# sensitive-значения (номер техпаспорта/протокола/ID-TAX нарушителя) — те
# вообще никогда не попадают ни в один callback_data (вводятся текстом, см.
# reader/public_bot/conversation.py). ====

_PROTOCOL_CHECK_METHOD_VEHICLE = b"pchk:method:vehicle"
_PROTOCOL_CHECK_METHOD_PROTOCOL = b"pchk:method:protocol"
_PROTOCOL_CHECK_BACK_TO_MENU = b"pchk:back:menu"
_PROTOCOL_CHECK_BACK_TO_METHOD = b"pchk:back:method"
_PROTOCOL_CHECK_BACK_TO_VEHICLE_STEP1 = b"pchk:back:v1"
_PROTOCOL_CHECK_BACK_TO_PROTOCOL_STEP1 = b"pchk:back:p1"


def protocol_check_method_keyboard() -> list[list[Button]]:
    """Экран выбора способа проверки (см. задачу п.1) — [🚗 По
    автомобилю][📄 По протоколу] отдельными строками + [◀️ Назад] в главное
    меню."""
    return [
        [Button.inline(PROTOCOL_CHECK_VEHICLE_METHOD_LABEL, _PROTOCOL_CHECK_METHOD_VEHICLE)],
        [Button.inline(PROTOCOL_CHECK_PROTOCOL_METHOD_LABEL, _PROTOCOL_CHECK_METHOD_PROTOCOL)],
        [Button.inline(PROTOCOL_CHECK_BACK_LABEL, _PROTOCOL_CHECK_BACK_TO_MENU)],
    ]


def decode_protocol_check_method_callback(data: bytes | None) -> str | None:
    """"vehicle"/"protocol" — None для чего угодно ещё (вызывающий код
    должен пробовать следующий decode_*, см. тот же принцип, что и у
    decode_add_client_decision_callback)."""
    if data == _PROTOCOL_CHECK_METHOD_VEHICLE:
        return "vehicle"
    if data == _PROTOCOL_CHECK_METHOD_PROTOCOL:
        return "protocol"
    return None


def decode_protocol_check_back_to_menu_callback(data: bytes | None) -> bool:
    return data == _PROTOCOL_CHECK_BACK_TO_MENU


def decode_protocol_check_back_to_method_callback(data: bytes | None) -> bool:
    return data == _PROTOCOL_CHECK_BACK_TO_METHOD


def decode_protocol_check_back_to_vehicle_step1_callback(data: bytes | None) -> bool:
    return data == _PROTOCOL_CHECK_BACK_TO_VEHICLE_STEP1


def decode_protocol_check_back_to_protocol_step1_callback(data: bytes | None) -> bool:
    return data == _PROTOCOL_CHECK_BACK_TO_PROTOCOL_STEP1


def protocol_check_back_to_method_keyboard() -> list[list[Button]]:
    """Экраны ввода ПЕРВОГО значения обоих вариантов (номер автомобиля/
    номер протокола, см. задачу п.6: "из первого input → Назад возвращает
    к выбору способа проверки") — единственная кнопка."""
    return [[Button.inline(PROTOCOL_CHECK_BACK_LABEL, _PROTOCOL_CHECK_BACK_TO_METHOD)]]


def protocol_check_back_to_vehicle_step1_keyboard() -> list[list[Button]]:
    """Экран ввода номера техпаспорта (см. задачу п.6: "из второго input →
    Назад возвращает к вводу первого значения")."""
    return [[Button.inline(PROTOCOL_CHECK_BACK_LABEL, _PROTOCOL_CHECK_BACK_TO_VEHICLE_STEP1)]]


def protocol_check_back_to_protocol_step1_keyboard() -> list[list[Button]]:
    """Экран ввода ID/TAX-номера нарушителя (см. задачу п.6)."""
    return [[Button.inline(PROTOCOL_CHECK_BACK_LABEL, _PROTOCOL_CHECK_BACK_TO_PROTOCOL_STEP1)]]


# "ВРЕМЕННЫЙ manager workflow для Georgia fines bot" (см. задачу) —
# car_number (УЖЕ нормализованный, см. reader/fines/validation.py::
# normalize_car_number — только [A-Z0-9], ascii-safe) вместо числового id в
# payload: тот же security-инвариант, что и везде в этом модуле (см.
# докстрок наверху файла) — car_number сам по себе публичен и НЕ является
# доказательством прав, ConversationController._is_fine_admin()
# перепроверяется на КАЖДОМ из этих callback'ов заново, а не только при
# показе кнопки. Кнопки для этих callback'ов строятся не здесь, а в
# conversation.py/handlers.py через общий BotReply.inline_buttons (тот же
# приём, что и у cta_buttons, см. conversation.py) — слишком много
# одноразовых экранов для отдельной функции-keyboard на каждый.
_MANUAL_BOOTSTRAP_NOFINE_PREFIX = b"mbnofine:"
_MANUAL_BOOTSTRAP_NOFINE_CONFIRM_PREFIX = b"mbnofineok:"
_MANUAL_BOOTSTRAP_NOFINE_CANCEL_PREFIX = b"mbnofinecancel:"
_MANUAL_BOOTSTRAP_ADDFINE_START_PREFIX = b"mbaddfine:"
_MANUAL_BOOTSTRAP_ADDFINE_SAVE_PREFIX = b"mbfinesave:"
_MANUAL_BOOTSTRAP_ADDFINE_EDIT_PREFIX = b"mbfineedit:"
_MANUAL_BOOTSTRAP_ADDFINE_CANCEL_PREFIX = b"mbfinecancel:"
_MANUAL_BOOTSTRAP_ADD_ANOTHER_PREFIX = b"mbaddanother:"
_MANUAL_BOOTSTRAP_FINISH_PROMPT_PREFIX = b"mbfinish:"
_MANUAL_BOOTSTRAP_FINISH_CONFIRM_PREFIX = b"mbfinishok:"
_MANUAL_BOOTSTRAP_FINISH_BACK_PREFIX = b"mbfinishback:"
_MANUAL_BOOTSTRAP_PENDING_OPEN_PREFIX = b"mbopen:"


def _encode_plate(prefix: bytes, car_number: str) -> bytes:
    return prefix + car_number.encode("ascii")


def _decode_plate(data: bytes | None, prefix: bytes) -> str | None:
    """None для чего угодно, кроме непустого ascii-хвоста после prefix —
    намеренно НЕ вызывает normalize_car_number() здесь (это keyboards.py,
    чистый кодек, см. модульный докстрок) — повторная проверка формата/
    существования car_number — забота вызывающего кода (тот же принцип,
    что и у subscription_id в my-car-* callback'ах: сам факт валидно
    декодированного значения ничего не доказывает)."""
    if not data or not data.startswith(prefix):
        return None
    raw = data[len(prefix):]
    if not raw:
        return None
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        return None


# Разовая проверка trusted-менеджера без сохранения (см. задачу "GE-2: UI
# менеджера") — у номера может не быть ни одной задачи, поэтому в payload
# номер (уже нормализованный, ascii, до 64 байт с префиксом), а не id — тот
# же _encode_plate/_decode_plate и тот же инвариант, что и у manual
# bootstrap выше: номер в callback_data ничего не доказывает, is_trusted()
# перепроверяется на КАЖДОМ из этих callback'ов. Кнопки строятся в
# conversation.py через BotReply.inline_buttons.
_TRUSTED_ONE_OFF_CHECK_PREFIX = b"toneoff:"
_TRUSTED_ONE_OFF_ADD_PREFIX = b"toneoffadd:"
_TRUSTED_ONE_OFF_ANOTHER = b"toneoffnew"


def encode_trusted_one_off_check_callback(car_number: str) -> bytes:
    return _encode_plate(_TRUSTED_ONE_OFF_CHECK_PREFIX, car_number)


def decode_trusted_one_off_check_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _TRUSTED_ONE_OFF_CHECK_PREFIX)


def encode_trusted_one_off_add_callback(car_number: str) -> bytes:
    return _encode_plate(_TRUSTED_ONE_OFF_ADD_PREFIX, car_number)


def decode_trusted_one_off_add_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _TRUSTED_ONE_OFF_ADD_PREFIX)


def encode_trusted_one_off_another_callback() -> bytes:
    return _TRUSTED_ONE_OFF_ANOTHER


def decode_trusted_one_off_another_callback(data: bytes | None) -> bool:
    return data == _TRUSTED_ONE_OFF_ANOTHER


def encode_manual_bootstrap_nofine_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_NOFINE_PREFIX, car_number)


def decode_manual_bootstrap_nofine_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_NOFINE_PREFIX)


def encode_manual_bootstrap_nofine_confirm_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_NOFINE_CONFIRM_PREFIX, car_number)


def decode_manual_bootstrap_nofine_confirm_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_NOFINE_CONFIRM_PREFIX)


def encode_manual_bootstrap_nofine_cancel_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_NOFINE_CANCEL_PREFIX, car_number)


def decode_manual_bootstrap_nofine_cancel_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_NOFINE_CANCEL_PREFIX)


def encode_manual_bootstrap_addfine_start_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_ADDFINE_START_PREFIX, car_number)


def decode_manual_bootstrap_addfine_start_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_ADDFINE_START_PREFIX)


def encode_manual_bootstrap_addfine_save_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_ADDFINE_SAVE_PREFIX, car_number)


def decode_manual_bootstrap_addfine_save_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_ADDFINE_SAVE_PREFIX)


def encode_manual_bootstrap_addfine_edit_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_ADDFINE_EDIT_PREFIX, car_number)


def decode_manual_bootstrap_addfine_edit_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_ADDFINE_EDIT_PREFIX)


def encode_manual_bootstrap_addfine_cancel_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_ADDFINE_CANCEL_PREFIX, car_number)


def decode_manual_bootstrap_addfine_cancel_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_ADDFINE_CANCEL_PREFIX)


def encode_manual_bootstrap_add_another_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_ADD_ANOTHER_PREFIX, car_number)


def decode_manual_bootstrap_add_another_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_ADD_ANOTHER_PREFIX)


def encode_manual_bootstrap_finish_prompt_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_FINISH_PROMPT_PREFIX, car_number)


def decode_manual_bootstrap_finish_prompt_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_FINISH_PROMPT_PREFIX)


def encode_manual_bootstrap_finish_confirm_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_FINISH_CONFIRM_PREFIX, car_number)


def decode_manual_bootstrap_finish_confirm_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_FINISH_CONFIRM_PREFIX)


def encode_manual_bootstrap_finish_back_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_FINISH_BACK_PREFIX, car_number)


def decode_manual_bootstrap_finish_back_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_FINISH_BACK_PREFIX)


def encode_manual_bootstrap_pending_open_callback(car_number: str) -> bytes:
    return _encode_plate(_MANUAL_BOOTSTRAP_PENDING_OPEN_PREFIX, car_number)


def decode_manual_bootstrap_pending_open_callback(data: bytes | None) -> str | None:
    return _decode_plate(data, _MANUAL_BOOTSTRAP_PENDING_OPEN_PREFIX)
