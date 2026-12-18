"""Клавиатуры MAX-бота Грузии. Подписи — те же константы, что у Telegram-бота
(reader/public_bot/texts.py), чтобы клиенты видели одинаковый интерфейс.
Карточка автомобиля — как у Telegram-клиента: «🔎 Проверить штрафы»,
уведомления вкл/выкл, удалить, назад.

payload: "ge:<действие>[:<id>]" — id подписки публичен, права проверяются
по user_id отправителя (MaxGeorgiaRepository.get_owned).
"""

from __future__ import annotations

from reader.max_bot.georgia.repository import MaxGeSubscription
from reader.max_bot.keyboards import Keyboard, callback, link
from reader.public_bot import texts as ge_texts
from reader.public_bot.payable_amount_texts import REFRESH_BUTTON_LABEL

PREFIX = "ge:"

MENU = "ge:menu"
ADD = "ge:add"
ADD_CONFIRM = "ge:addok"
CARS = "ge:cars"
CHECK = "ge:check"
HELP = "ge:help"
CANCEL = "ge:cancel"

MENU_LABEL = "🏠 Главное меню"
PAYMENT_HELP_LABEL = "💳 Оплатить в рублях"
INSURANCE_LABEL = "🚗 ОСАГО Грузии"


def action(name: str, subscription_id: int) -> str:
    return f"{PREFIX}{name}:{subscription_id}"


def parse(payload: str | None) -> tuple[str, int | None] | None:
    """("cars", None) / ("chk", 12) / None — не payload этого бота."""
    if not payload or not payload.startswith(PREFIX):
        return None
    parts = payload[len(PREFIX):].split(":")
    if len(parts) == 1 and parts[0]:
        return parts[0], None
    if len(parts) == 2 and parts[1].isdigit():
        return parts[0], int(parts[1])
    return None


def main_menu() -> Keyboard:
    return [
        [callback(ge_texts.ADD_CAR_LABEL, ADD), callback(ge_texts.MY_CARS_LABEL, CARS)],
        [callback(ge_texts.CHECK_NOW_LABEL, CHECK)],
        [callback(ge_texts.HELP_LABEL, HELP)],
    ]


def back_to_menu() -> Keyboard:
    return [[callback(MENU_LABEL, MENU)]]


def cancel() -> Keyboard:
    return [[callback(ge_texts.CANCEL_BUTTON_LABEL, CANCEL)]]


def add_confirm() -> Keyboard:
    # Номер в payload не нужен: что добавлять, решает состояние диалога.
    return [[callback(ge_texts.ADD_CAR_CONFIRM_LABEL, ADD_CONFIRM), callback(ge_texts.CANCEL_BUTTON_LABEL, CANCEL)]]


def cars_list(subscriptions: list[MaxGeSubscription], *, prefix: str = "car") -> Keyboard:
    rows = []
    for subscription in subscriptions[:25]:
        state = "🟢" if subscription.is_active else "⚪"
        rows.append([callback(f"{state} {subscription.car_number}", action(prefix, subscription.id))])
    rows.append([callback(MENU_LABEL, MENU)])
    return rows


def car_card(subscription: MaxGeSubscription) -> Keyboard:
    toggle = (
        callback(ge_texts.TURN_OFF_BUTTON_LABEL, action("off", subscription.id))
        if subscription.is_active
        else callback(ge_texts.TURN_ON_BUTTON_LABEL, action("on", subscription.id))
    )
    return [
        [callback(ge_texts.CHECK_NOW_LABEL, action("chk", subscription.id))],
        [toggle],
        [callback(ge_texts.DELETE_CAR_BUTTON_LABEL, action("del", subscription.id))],
        [callback(ge_texts.BACK_BUTTON_LABEL, CARS)],
    ]


def delete_confirm(subscription_id: int) -> Keyboard:
    return [[
        callback(ge_texts.DELETE_CAR_CONFIRM_BUTTON_LABEL, action("delok", subscription_id)),
        callback(ge_texts.CANCEL_BUTTON_LABEL, action("car", subscription_id)),
    ]]


def payment_cta(url: str | None) -> Keyboard | None:
    """Те же две кнопки, что у Telegram (owner_fine_cta_buttons): обе ведут на
    контакт помощи с оплатой из настроек бота."""
    if not url:
        return None
    return [[link(PAYMENT_HELP_LABEL, url), link(INSURANCE_LABEL, url)]]


def amount_card(subscription_id: int, payment_url: str | None) -> Keyboard:
    rows = [[callback(REFRESH_BUTTON_LABEL, action("amt", subscription_id))]]
    rows.extend(payment_cta(payment_url) or [])
    return rows


def check_result(
    subscription_id: int, *, refresh: bool, payment: bool, payment_url: str | None,
) -> Keyboard:
    """refresh/payment — те же условия, что у Telegram (CheckNowView)."""
    rows = []
    if refresh:
        rows.append([callback(REFRESH_BUTTON_LABEL, action("amt", subscription_id))])
    if payment:
        rows.extend(payment_cta(payment_url) or [])
    rows.append([callback(ge_texts.BACK_BUTTON_LABEL, action("car", subscription_id))])
    return rows


def add_result(subscription_id: int, *, refresh: bool, payment: bool, payment_url: str | None) -> Keyboard:
    rows = []
    if refresh:
        rows.append([callback(REFRESH_BUTTON_LABEL, action("amt", subscription_id))])
    if payment:
        rows.extend(payment_cta(payment_url) or [])
    rows.append([callback(ge_texts.CHECK_NOW_LABEL, action("chk", subscription_id))])
    rows.append([callback(ge_texts.MY_CARS_LABEL, CARS), callback(MENU_LABEL, MENU)])
    return rows


def first_check_notice(subscription_id: int, *, has_fines: bool) -> Keyboard:
    rows = []
    if has_fines:
        rows.append([callback(ge_texts.CHECK_NOW_LABEL, action("chk", subscription_id))])
    rows.append([callback(MENU_LABEL, MENU)])
    return rows
