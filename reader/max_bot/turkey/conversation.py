"""Диалог MAX-бота Турции: события MAX -> MaxTurkeyService -> ответы.

Только клиентские функции (как у клиента Telegram-бота): добавить авто, мои
авто, проверить сейчас (KGM и Avrasya по выключателю; GİB — сохранённый
результат с датой), включить/отключить мониторинг (и предложение включить его
под результатом проверки), история своих проверок, удаление, справка.
Менеджерских функций и привязки к Telegram в MAX нет.

Права: user_id отправителя события; id машины из кнопки сверяется с ним на
каждом нажатии.
"""

from __future__ import annotations

import logging

from reader.max_bot.keyboards import callback
from reader.max_bot.runtime import MaxResponder, Reply
from reader.max_bot.storage import MaxBotStorage
from reader.max_bot.turkey import keyboards as kb
from reader.max_bot.turkey import texts as max_texts
from reader.max_bot.turkey.repository import MaxTrCar
from reader.max_bot.turkey.service import (
    CHECK_IN_PROGRESS,
    MAX_CARS_PER_USER,
    CarLimitReached,
    ManualCheckView,
    MaxTurkeyService,
    MonitoredPlatesLimitReached,
)
from reader.max_bot.updates import MaxEvent
from reader.turkey_bot import texts as tr_texts
from reader.turkey_bot.validation import normalize_plate

logger = logging.getLogger(__name__)

STEP_AWAITING_PLATE = "awaiting_plate"

_START_COMMANDS = {"/start", "/menu", "start", "меню", "старт"}


class MaxTurkeyBot:
    def __init__(self, service: MaxTurkeyService, storage: MaxBotStorage, *, payment_help_url: str | None):
        self._service = service
        self._storage = storage
        self._payment_url = payment_help_url

    def _menu(self, text: str = max_texts.MENU_TEXT) -> Reply:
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
        plate = normalize_plate(text)
        if plate is not None:
            # Голый ввод номера — то же «➕ Добавить авто», как у Telegram-бота.
            await responder.answer(event, self._add_car(plate, user_id=user_id))
            return
        if state is not None and state.step == STEP_AWAITING_PLATE:
            await responder.answer(event, Reply(text=tr_texts.INVALID_PLATE_TEXT, keyboard=kb.cancel()))
            return
        await responder.answer(event, self._menu(max_texts.UNKNOWN_TEXT))

    def _add_car(self, plate: str, *, user_id: int) -> Reply:
        self._storage.clear_state(user_id)
        try:
            car, created = self._service.add_car(max_user_id=user_id, plate=plate)
        except CarLimitReached:
            return Reply(text=max_texts.CAR_LIMIT_TEXT.format(limit=MAX_CARS_PER_USER),
                         keyboard=[[callback(tr_texts.MY_CARS_LABEL, kb.CARS)], *kb.back_to_menu()])
        monitoring_active = self._service.monitoring_active(user_id, car.plate)
        return Reply(
            text=max_texts.format_car_added(car, created=created, monitoring_active=monitoring_active),
            keyboard=kb.car_card(car, monitoring_active=monitoring_active),
        )

    # ---- кнопки ----

    async def _on_callback(self, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        parsed = kb.parse(event.payload)
        if parsed is None:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)
            return
        action, car_id = parsed
        if car_id is None:
            await self._on_menu_action(action, event, responder)
            return

        car = self._service.get_owned_car(car_id, max_user_id=user_id)
        if car is None:
            await responder.notify(event, max_texts.NOT_YOURS_TEXT)
            return

        if action == "car":
            await responder.answer(event, self._car_card(car))
        elif action == "chk":
            await self._run_check(event, responder, car)
        elif action == "on":
            try:
                self._service.enable_monitoring(car)
            except MonitoredPlatesLimitReached:
                card = self._car_card(car)
                await responder.answer(event, Reply(
                    text=f"{max_texts.MONITORED_PLATES_LIMIT_TEXT}\n\n{card.text}", keyboard=card.keyboard,
                ))
                return
            await responder.answer(event, self._car_card(car))
        elif action == "offeron":
            # Под результатом проверки: результат остаётся на экране, карточка —
            # новым сообщением (как у Telegram-бота).
            try:
                self._service.enable_monitoring(car)
                header = tr_texts.MONITORING_OFFER_ENABLED_TEXT
            except MonitoredPlatesLimitReached:
                header = max_texts.MONITORED_PLATES_LIMIT_TEXT
            card = self._car_card(car)
            await responder.send(user_id, Reply(text=f"{header}\n\n{card.text}", keyboard=card.keyboard))
            await responder.notify(event, "✅" if header == tr_texts.MONITORING_OFFER_ENABLED_TEXT else "🔒")
        elif action == "off":
            self._service.disable_monitoring(car)
            await responder.answer(event, self._car_card(car))
        elif action == "hist":
            messages = tr_texts.format_history_messages(car.plate, self._service.history(user_id, car.plate))
            await responder.answer(event, Reply(
                text=messages[0], extra_texts=tuple(messages[1:]), keyboard=kb.back_to_car(car.id),
            ))
        elif action == "del":
            await responder.answer(event, Reply(
                text=tr_texts.format_delete_confirm_prompt(car.plate), keyboard=kb.delete_confirm(car.id),
            ))
        elif action == "delok":
            self._service.delete_car(car)
            await responder.answer(event, self._cars_list(user_id))
        else:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)

    async def _on_menu_action(self, action: str, event: MaxEvent, responder: MaxResponder) -> None:
        user_id = event.user.user_id
        if action in ("menu", "cancel"):
            self._storage.clear_state(user_id)
            await responder.answer(event, self._menu())
        elif action == "add":
            self._storage.set_state(user_id, STEP_AWAITING_PLATE)
            await responder.answer(event, Reply(
                text=tr_texts.ASK_PLATE_FOR_NEW_CAR_TEXT, keyboard=kb.cancel(),
            ))
        elif action == "cars":
            self._storage.clear_state(user_id)
            await responder.answer(event, self._cars_list(user_id))
        elif action == "check":
            cars = self._service.list_cars(user_id)
            if not cars:
                await responder.answer(event, Reply(
                    text=tr_texts.EMPTY_MY_CARS_TEXT, keyboard=[[callback(tr_texts.ADD_CAR_LABEL, kb.ADD)]],
                ))
            elif len(cars) == 1:
                await self._run_check(event, responder, cars[0])
            else:
                await responder.answer(event, Reply(
                    text=max_texts.CHECK_PICK_PROMPT,
                    keyboard=kb.cars_list(cars, self._car_labels(user_id, cars), prefix="chk"),
                ))
        elif action == "help":
            await responder.answer(event, Reply(text=max_texts.HELP_TEXT, keyboard=kb.back_to_menu()))
        else:
            await responder.notify(event, max_texts.STALE_BUTTON_TEXT)

    # ---- экраны ----

    def _car_labels(self, user_id: int, cars: list[MaxTrCar]) -> dict[int, str]:
        return {
            car.id: max_texts.format_car_button(
                car, monitoring_active=self._service.monitoring_active(user_id, car.plate),
            )
            for car in cars
        }

    def _cars_list(self, user_id: int) -> Reply:
        cars = self._service.list_cars(user_id)
        if not cars:
            return Reply(text=tr_texts.EMPTY_MY_CARS_TEXT, keyboard=[
                [callback(tr_texts.ADD_CAR_LABEL, kb.ADD)], [callback(kb.MENU_LABEL, kb.MENU)],
            ])
        return Reply(text=tr_texts.MY_CARS_HEADER, keyboard=kb.cars_list(cars, self._car_labels(user_id, cars)))

    def _car_card(self, car: MaxTrCar) -> Reply:
        monitoring_active = self._service.monitoring_active(car.max_user_id, car.plate)
        return Reply(
            text=max_texts.format_car_card(car, monitoring_active=monitoring_active),
            keyboard=kb.car_card(car, monitoring_active=monitoring_active),
        )

    def _check_reply(self, car: MaxTrCar, view: ManualCheckView) -> Reply:
        return Reply(
            text=tr_texts.format_unified_check_result(
                view.result, gib_not_requested=True, saved_gib=view.saved_gib, gib_state=view.gib_state,
                next_pass=view.next_pass, last_known=view.last_known,
            ),
            keyboard=kb.check_result(
                car.id, payment_url=self._payment_url, show_payment=view.has_debt,
                offer_monitoring=view.offer_monitoring,
            ),
        )

    async def _run_check(self, event: MaxEvent, responder: MaxResponder, car: MaxTrCar) -> None:
        async def work() -> Reply:
            view = await self._service.check_now(car)
            if view is CHECK_IN_PROGRESS:
                return Reply(text=max_texts.IN_PROGRESS_TEXT, keyboard=kb.back_to_car(car.id))
            return self._check_reply(car, view)

        await responder.run_slow(event, max_texts.CHECKING_TEXT, work)
