"""Тексты MAX-бота Грузии, которых нет у Telegram-бота: справка без
Telegram-ссылок, пометки о правилах уведомлений MAX, сообщение о первой
полной проверке, «недоступно в MAX». Всё общее (результат проверки, суммы,
сроки, ⏳, карточка суммы, уведомления о штрафах и увеличениях) берётся из
reader/public_bot (texts.py, delivery_texts.py, ConversationController) без
изменений.

Разметка — как у общих текстов (Telethon md), в MAX её переводит в HTML
reader/max_bot/formatting.py.
"""

from __future__ import annotations

from reader.max_bot.georgia.repository import MaxGeSubscription
from reader.plate_display import format_plate_for_telegram
from reader.public_bot import texts as ge_texts

GREETING_TEXT = ge_texts.START_GREETING_TEXT
MENU_TEXT = ge_texts.MAIN_MENU_TEXT
MAX_CARS_SHOWN = 25
UNKNOWN_TEXT = "Не понял сообщение. Отправьте номер авто или выберите действие в меню."
STALE_BUTTON_TEXT = "Кнопка устарела — откройте меню заново."
NOT_YOURS_TEXT = ge_texts.CALLBACK_NOT_AUTHORIZED_TEXT
IN_PROGRESS_TEXT = "⏳ Проверка этого автомобиля уже выполняется, дождитесь результата."
CHECKING_TEXT = "⏳ Проверяю штрафы…"
ADDING_TEXT = "⏳ Добавляю автомобиль и проверяю штрафы…"
REFRESHING_TEXT = "⏳ Уточняю сумму к оплате…"
ALREADY_ADDED_LINE = "ℹ️ Этот автомобиль уже есть в вашем списке."
DELETED_TEXT = "🗑 Автомобиль удалён из списка. Уведомлений по нему больше не будет."
PAYABLE_DISABLED_TEXT = "Уточнение суммы к оплате сейчас недоступно."
# Экраны, которых нет у Telegram-клиента (и которые в MAX показывали бы
# данные номера, а не клиента), — старые кнопки из PR #74.
UNAVAILABLE_IN_MAX_TEXT = (
    "Этот раздел в MAX недоступен. Неоплаченные штрафы и суммы к оплате — "
    "кнопкой «🔎 Проверить штрафы» в карточке автомобиля."
)

NOTIFICATIONS_NOTE = (
    "ℹ️ В MAX уведомления приходят только о новых штрафах, найденных после "
    "добавления автомобиля. Уже выписанные штрафы показаны выше и всегда "
    "доступны кнопкой «🔎 Проверить штрафы»."
)
BASELINE_PENDING_NOTE = (
    "ℹ️ Уведомления о новых штрафах начнут приходить после первой полной "
    "проверки — мы сообщим её результат отдельным сообщением."
)
# Своя проверка не дождалась очереди (номер долго проверялся другим
# запросом) или номер ещё ни разу не проверен, а police.ge сейчас не отвечает.
# Без подробностей: чужие проверки номера клиенту не раскрываются.
CHECK_SKIPPED_TEXT = (
    "⚠️ Проверить штрафы сейчас не удалось. Попробуйте чуть позже — кнопкой «🔎 Проверить штрафы»."
)

HELP_TEXT = (
    "ℹ️ Справка\n\n"
    "В боте можно:\n\n"
    "• ➕ Добавить авто — сохранить автомобиль и получать уведомления о новых штрафах.\n"
    "• 📋 Мои авто — сохранённые автомобили: проверка штрафов, включение и выключение уведомлений, удаление.\n"
    "• 🔎 Проверить штрафы — все неоплаченные штрафы по автомобилю и суммы к оплате; "
    "«🔄 Уточнить сумму» — актуальная сумма к оплате.\n\n"
    "Уведомления приходят только о штрафах, найденных после добавления автомобиля. "
    "Уведомления в MAX и в Telegram настраиваются отдельно."
)


def format_car_card(subscription: MaxGeSubscription) -> str:
    lines = [
        f"🚗 {format_plate_for_telegram(subscription.car_number)}",
        "",
        "🔎 Проверить штрафы — покажем все неоплаченные штрафы, которые сейчас числятся "
        "по автомобилю, в том числе выписанные ранее.",
        "",
        ge_texts.NOTIFICATIONS_ON_LINE if subscription.is_active else ge_texts.NOTIFICATIONS_OFF_LINE,
    ]
    if subscription.is_active and subscription.baseline_pending:
        lines += ["", BASELINE_PENDING_NOTE]
    return "\n".join(lines)


def format_cars_list(subscriptions: list[MaxGeSubscription]) -> str:
    if not subscriptions:
        return ge_texts.NO_CARS_TEXT
    text = f"{ge_texts.MY_CARS_HEADER}\n\n{ge_texts.MY_CARS_HINT_TEXT}"
    if len(subscriptions) > MAX_CARS_SHOWN:
        text += f"\n\nПоказаны первые {MAX_CARS_SHOWN} из {len(subscriptions)}."
    return text


def format_turn_off(subscription: MaxGeSubscription) -> str:
    return ge_texts.format_turn_off_success(subscription.car_number) + "\n\n" + format_car_card(subscription)


def format_turn_on(subscription: MaxGeSubscription) -> str:
    return ge_texts.format_turn_on_success(subscription.car_number) + "\n\n" + format_car_card(subscription)


def format_add_result(
    *, car_number: str, check_text: str | None, check_ok: bool, provider_unavailable: bool,
    already_added: bool, baseline_pending: bool,
) -> str:
    """Итог добавления: при успешной проверке — общий результат «🔎»
    (все текущие штрафы, суммы, сроки, ⏳), иначе общий итог добавления
    Telegram с причиной; плюс правило уведомлений MAX."""
    if check_text is not None and check_ok:
        parts = [ge_texts.ADD_CAR_DONE_LINE, "", check_text]
    elif check_text is not None:
        parts = [ge_texts.format_add_car_summary(
            car_number=car_number, check_ok=False, new_fines_count=0, provider_unavailable=provider_unavailable,
        )]
    else:
        parts = [ge_texts.ADD_CAR_DONE_LINE, "", f"🚗 {format_plate_for_telegram(car_number)}", "", CHECK_SKIPPED_TEXT]
    if already_added:
        parts = [ALREADY_ADDED_LINE, "", *parts]
    parts += ["", BASELINE_PENDING_NOTE if baseline_pending else NOTIFICATIONS_NOTE]
    return "\n".join(parts)


def format_first_check_notice(car_number: str, *, unpaid_count: int) -> str:
    """Итог первой полной проверки, прошедшей не в ответ клиенту (police.ge
    был недоступен при добавлении): «штрафов не найдено» — общий текст
    Telegram (как после «✅ Штрафов нет» менеджера); иначе — число
    неоплаченных штрафов без списка (список и суммы — «🔎»)."""
    if unpaid_count == 0:
        return ge_texts.format_no_fines_found(car_number)
    return "\n".join([
        f"🔎 Первичная проверка {format_plate_for_telegram(car_number)} выполнена.",
        f"Неоплаченных штрафов: {unpaid_count}.",
        "",
        "Список и суммы к оплате — кнопкой «🔎 Проверить штрафы». "
        "Дальше пришлём уведомления только о новых штрафах.",
    ])


def format_manager_car_added_alert(
    *, max_user_id: int, first_name: str | None, last_name: str | None, car_number: str, bootstrap_pending: bool,
) -> str:
    """Как manager_alerts.format_car_added_alert, но для клиента MAX: MAX ID
    вместо Telegram ID (идентификаторы не смешиваются)."""
    name = " ".join(part for part in (first_name, last_name) if part) or "—"
    lines = [
        "🚗 Пользователь MAX добавил автомобиль",
        "",
        name,
        f"MAX ID: {max_user_id}",
        f"Авто: {format_plate_for_telegram(car_number)}",
    ]
    if bootstrap_pending:
        lines += ["", "Статус первичной проверки:", "⏳ Ожидает проверки"]
    return "\n".join(lines)
