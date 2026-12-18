"""Диалог MAX-бота Грузии: события MAX -> MaxGeorgiaService -> ответы.

Только клиентские функции Telegram-бота (этап 1): добавить авто (бессрочно),
мои авто, «🔎 Проверить штрафы» (все текущие штрафы, суммы, сроки, ⏳ — тем
же кодом, что у Telegram: ConversationController.check_now_view), «🔄
Уточнить сумму» (те же сессии и лимиты Georgian Card: ConversationController.
payable_amount_card_view), уведомления вкл/выкл, удаление, ссылки помощи с
оплатой, справка. Экранов менеджера, привязки Telegram и переноса машин из
Telegram нет; экраны «💰 К оплате» / «🟢 Оплаченные» (PR #74) отвечают
«недоступно в MAX».

Права: user_id отправителя события; id подписки из кнопки сверяется с ним
на каждом нажатии.
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable

from reader.fines.suppression import is_fine_output_suppressed
from reader.fines.validation import FineValidationError, looks_like_car_number, normalize_car_number
from reader.max_bot.georgia import keyboards as kb
from reader.max_bot.georgia import texts as max_texts
from reader.max_bot.georgia.service import CHECK_SKIPPED, MaxGeorgiaService
from reader.max_bot.keyboards import callback
from reader.max_bot.runtime import MaxResponder, Reply
from reader.max_bot.storage import MaxBotStorage
from reader.max_bot.updates import MaxEvent
from reader.public_bot import texts as ge_texts
from reader.public_bot.subscription_service import CHECK_ALREADY_IN_PROGRESS

logger = logging.getLogger(__name__)

STEP_AWAITING_PLATE = "awaiting_plate"
STEP_AWAITING_CONFIRM = "awaiting_confirm"

_START_COMMANDS = {"/start", "/menu", "start", "меню", "старт"}
# Кнопки из PR #74, которых в MAX больше нет: ответ «недоступно», без данных.
_UNAVAILABLE_CAR_ACTIONS = {"pay", "paid"}
_UNAVAILABLE_MENU_ACTIONS = {"link", "linkcode", "import", "stats", "search"}

# (текст, номер для кнопок первичной проверки или None) -> отправка в группу
# менеджеров Telegram (см. embedded.py).
ManagerAlert = Callable[[str, str | None], Awaitable[None]]


class MaxGeorgiaBot:
    def __init__(
        self,
        service: MaxGeorgiaService,
        storage: MaxBotStorage,
        controller,
        *,
        payment_help_url: str | None,
        manager_alert: ManagerAlert | None = None,
    ):
        self._service = service
        self._storage = storage
        # ConversationController Telegram-бота — только чтение (тексты
        # результата проверки и карточки суммы), без его состояний диалога.
        self._controller = controller
        self._payment_url = payment_help_url
        self._manager_alert = manager_alert

    @staticmethod
    def _menu(text: str = max_texts.MENU_TEXT) -> Reply:
        return Reply(text=text, keyboard=kb.main_menu())

    async def handle(self, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        if event.kind == "started":
            self._storage.clear_state(user_id)
            await responder.send(user_id, self._menu(max_texts.GREETING_TEXT))
        elif event.kind == "message":
            await self._on_text(event, responder)
        elif event.kind == "callback":
            await self._on_callback(event, responder)

    # ---- текст ----

    async def _on_text(self, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        text = (event.text or "").strip()
        if not text:
            return
        lowered = text.lower()
        if lowered in _START_COMMANDS:
            self._storage.clear_state(user_id)
            await responder.answer(event, self._menu(max_texts.GREETING_TEXT))
            return
        if lowered in ("/help", "справка"):
            await responder.answer(event, Reply(text=max_texts.HELP_TEXT, keyboard=kb.back_to_menu()))
            return
        if lowered in ("/cancel", "отмена"):
            self._storage.clear_state(user_id)
            await responder.answer(event, self._menu())
            return
        state = self._storage.get_state(user_id)
        if (state is not None and state.step == STEP_AWAITING_PLATE) or looks_like_car_number(text):
            # Прямой ввод номера из меню — как у Telegram-бота: подтверждение
            # перед добавлением, опечатка не включает уведомления молча.
            await responder.answer(event, self._plate_input(text, user_id=user_id))
            return
        await responder.answer(event, self._menu(max_texts.UNKNOWN_TEXT))

    def _plate_input(self, text: str, *, user_id: int) -> Reply:
        try:
            car_number = normalize_car_number(text)
        except FineValidationError as exc:
            self._storage.set_state(user_id, STEP_AWAITING_PLATE)
            return Reply(text=f"❌ {exc}\n\n{ge_texts.CAR_NUMBER_PROMPT}", keyboard=kb.cancel(), markdown=False)
        self._storage.set_state(user_id, STEP_AWAITING_CONFIRM, {"car_number": car_number})
        return Reply(text=ge_texts.format_add_car_confirm_prompt(car_number), keyboard=kb.add_confirm())

    # ---- кнопки ----

    async def _on_callback(self, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        parsed = kb.parse(event.payload)
        if parsed is None:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)
            return
        action, subscription_id = parsed
        if subscription_id is None:
            await self._on_menu_action(action, event, responder)
            return

        subscription = self._service.get_owned(subscription_id, max_user_id=user_id)
        if subscription is None:
            await responder.notify(event, max_texts.NOT_YOURS_TEXT)
            return

        if action == "car":
            await responder.answer(event, self._car_card(subscription))
        elif action == "chk":
            await self._run_check(event, responder, subscription.id)
        elif action == "off":
            updated = self._service.turn_off(subscription.id, max_user_id=user_id)
            await responder.answer(event, Reply(text=max_texts.format_turn_off(updated), keyboard=kb.car_card(updated)))
        elif action == "on":
            updated = self._service.turn_on(subscription.id, max_user_id=user_id)
            await responder.answer(event, Reply(text=max_texts.format_turn_on(updated), keyboard=kb.car_card(updated)))
        elif action == "del":
            await responder.answer(event, Reply(
                text=ge_texts.format_delete_confirm_prompt(subscription.car_number),
                keyboard=kb.delete_confirm(subscription.id),
            ))
        elif action == "delok":
            self._service.delete(subscription.id, max_user_id=user_id)
            cars = self._service.list_cars(user_id)
            await responder.answer(event, Reply(
                text=f"{max_texts.DELETED_TEXT}\n\n{max_texts.format_cars_list(cars)}",
                keyboard=kb.cars_list(cars),
            ))
        elif action == "amt":
            await self._run_refresh(event, responder, subscription.id)
        elif action in _UNAVAILABLE_CAR_ACTIONS:
            await responder.answer(event, Reply(
                text=max_texts.UNAVAILABLE_IN_MAX_TEXT, keyboard=kb.car_card(subscription), markdown=False,
            ))
        else:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)

    async def _on_menu_action(self, action: str, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        if action in ("menu", "cancel"):
            self._storage.clear_state(user_id)
            await responder.answer(event, self._menu())
        elif action == "add":
            self._storage.set_state(user_id, STEP_AWAITING_PLATE)
            await responder.answer(event, Reply(text=ge_texts.CAR_NUMBER_PROMPT, keyboard=kb.cancel()))
        elif action == "addok":
            await self._confirm_add(event, responder)
        elif action == "cars":
            cars = self._service.list_cars(user_id)
            await responder.answer(event, Reply(text=max_texts.format_cars_list(cars), keyboard=kb.cars_list(cars)))
        elif action == "check":
            cars = self._service.list_cars(user_id)
            if not cars:
                await responder.answer(event, Reply(
                    text=ge_texts.NO_CARS_TEXT, keyboard=[[callback(ge_texts.ADD_CAR_LABEL, kb.ADD)]],
                ))
            elif len(cars) == 1:
                await self._run_check(event, responder, cars[0].id)
            else:
                await responder.answer(event, Reply(
                    text=ge_texts.CHECK_NOW_PICK_PROMPT, keyboard=kb.cars_list(cars, prefix="chk"),
                ))
        elif action == "help":
            await responder.answer(event, Reply(text=max_texts.HELP_TEXT, keyboard=kb.back_to_menu()))
        elif action in _UNAVAILABLE_MENU_ACTIONS:
            await responder.answer(event, Reply(
                text=max_texts.UNAVAILABLE_IN_MAX_TEXT, keyboard=kb.main_menu(), markdown=False,
            ))
        else:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)

    # ---- добавление ----

    async def _confirm_add(self, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        state = self._storage.get_state(user_id)
        car_number = (state.payload or {}).get("car_number") if state and state.step == STEP_AWAITING_CONFIRM else None
        if not car_number:
            await responder.answer(event, self._menu(ge_texts.STALE_DIALOG_TEXT))
            return
        # Диалог закрывается ДО медленной проверки: повторное нажатие
        # «✅ Добавить» уже ничего не находит.
        self._storage.clear_state(user_id)

        async def work() -> Reply:
            outcome = await self._service.add_car(max_user_id=user_id, car_number=car_number)
            subscription = outcome.subscription
            check = outcome.check
            view = self._controller.check_now_view(check) if check is not None and check.check_ok else None
            text = max_texts.format_add_result(
                car_number=car_number,
                check_text=view.text if view is not None else ("" if check is not None else None),
                check_ok=view is not None,
                provider_unavailable=bool(check is not None and check.provider_unavailable),
                already_added=outcome.already_added,
                # Скрытый номер (suppression) police.ge не проверяется — обещать
                # «итог первой проверки» ему нечего.
                baseline_pending=subscription.baseline_pending and not is_fine_output_suppressed(car_number),
            )
            keyboard = kb.add_result(
                subscription.id,
                refresh=bool(view and view.refresh_offered), payment=bool(view and view.payment_offered),
                payment_url=self._payment_url,
            )
            if outcome.is_first_car:
                await self._alert_manager(event, car_number, bootstrap_pending=outcome.bootstrap_pending)
            return Reply(text=text, keyboard=keyboard)

        await responder.run_slow(event, max_texts.ADDING_TEXT, work)

    async def _alert_manager(self, event: MaxEvent, car_number: str, *, bootstrap_pending: bool) -> None:
        """Первый автомобиль MAX-пользователя — то же короткое сообщение
        группе менеджеров, что у Telegram (с кнопками первичной проверки,
        если номер её ждёт). Сбой не мешает ответу клиенту."""
        if self._manager_alert is None:
            return
        text = max_texts.format_manager_car_added_alert(
            max_user_id=event.user.user_id, first_name=event.user.first_name, last_name=event.user.last_name,
            car_number=car_number, bootstrap_pending=bootstrap_pending,
        )
        try:
            await self._manager_alert(text, car_number if bootstrap_pending else None)
        except Exception:
            logger.exception("MAX GE: сообщение менеджерам о новом автомобиле не отправлено")

    # ---- карточка, проверка, суммы ----

    @staticmethod
    def _car_card(subscription) -> Reply:
        return Reply(text=max_texts.format_car_card(subscription), keyboard=kb.car_card(subscription))

    async def _run_check(self, event: MaxEvent, responder: MaxResponder, subscription_id: int) -> None:
        user_id = event.user.user_id

        async def work() -> Reply:
            outcome = await self._service.check_now(subscription_id, max_user_id=user_id)
            if outcome is None:
                return Reply(text=max_texts.NOT_YOURS_TEXT, keyboard=kb.back_to_menu(), markdown=False)
            if outcome is CHECK_ALREADY_IN_PROGRESS or outcome is CHECK_SKIPPED:
                return Reply(
                    text=max_texts.IN_PROGRESS_TEXT if outcome is CHECK_ALREADY_IN_PROGRESS
                    else max_texts.CHECK_SKIPPED_TEXT,
                    keyboard=[[callback(ge_texts.BACK_BUTTON_LABEL, kb.action("car", subscription_id))]],
                    markdown=False,
                )
            view = self._controller.check_now_view(outcome)
            keyboard = kb.check_result(
                subscription_id, refresh=view.refresh_offered, payment=view.payment_offered,
                payment_url=self._payment_url,
            )
            return Reply(text=view.text, keyboard=keyboard)

        await responder.run_slow(event, max_texts.CHECKING_TEXT, work)

    async def _run_refresh(self, event: MaxEvent, responder: MaxResponder, subscription_id: int) -> None:
        user_id = event.user.user_id

        async def work() -> Reply:
            result = await self._service.refresh_amount(subscription_id, max_user_id=user_id)
            if result is None:
                return Reply(text=max_texts.PAYABLE_DISABLED_TEXT, keyboard=kb.back_to_menu(), markdown=False)
            if result is CHECK_ALREADY_IN_PROGRESS:
                return Reply(text=max_texts.IN_PROGRESS_TEXT, markdown=False)
            subscription, outcome = result
            text, has_receipts = self._controller.payable_amount_card_view(subscription.car_number, outcome)
            rows = kb.amount_card(subscription.id, self._payment_url) if has_receipts else []
            rows.append([callback(ge_texts.BACK_BUTTON_LABEL, kb.action("car", subscription.id))])
            return Reply(text=text, keyboard=rows)

        await responder.run_slow(event, max_texts.REFRESHING_TEXT, work)
