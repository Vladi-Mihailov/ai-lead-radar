"""Telethon-адаптер Turkey-бота — извлекает identity/текст/callback из
реальных Telethon-событий и делегирует всю логику
reader/turkey_bot/conversation.py::ConversationController (см. design
report "Перестроить UX Turkey test bot").

Identity — ВСЕГДА event.sender_id/event.chat_id (numeric), никогда из тела
callback_data (car_id/plate в callback сам по себе НЕ доказывает владение —
ConversationController перепроверяет заново на КАЖДОМ вызове)."""

import logging

from telethon import Button, TelegramClient, events
from telethon.errors.rpcerrorlist import MessageNotModifiedError, QueryIdInvalidError

from reader.turkey_bot.conversation import DEBT_REPORT_EXPIRED, BotReply, ConversationController
from reader.turkey_bot.keyboards import (
    BACK_TO_MY_CARS_CALLBACK_DATA,
    CANCEL_CALLBACK_DATA,
    HELP_BACK_TO_MAIN_CALLBACK_DATA,
    add_car_confirmation_keyboard,
    cancel_keyboard,
    car_card_keyboard,
    car_delete_confirm_keyboard,
    client_invite_screen_keyboard,
    client_link_back_keyboard,
    client_link_confirm_keyboard,
    client_link_pick_keyboard,
    client_link_screen_keyboard,
    client_link_unlink_confirm_keyboard,
    admin_link_search_keyboard,
    orphan_confirm_keyboard,
    orphan_list_keyboard,
    orphan_picker_keyboard,
    check_now_picker_keyboard,
    debt_refresh_button_keyboard,
    debt_refresh_confirm_keyboard,
    debt_report_keyboard,
    decode_car_action_callback,
    decode_car_open_by_plate_callback,
    decode_result_action_callback,
    decode_car_open_callback,
    decode_client_link_answer_callback,
    decode_client_link_callback,
    decode_admin_search_results_callback,
    decode_orphan_callback,
    decode_debt_refresh_cancel_callback,
    decode_debt_refresh_confirm_callback,
    decode_debt_refresh_pick_callback,
    decode_debt_report_page_callback,
    decode_help_callback,
    decode_manager_car_open_callback,
    decode_manager_car_toggle_callback,
    decode_manager_cars_page_callback,
    decode_search_back_callback,
    decode_search_new_callback,
    decode_search_page_callback,
    encode_car_open_callback,
    georgian_bot_link_keyboard,
    help_menu_keyboard,
    help_section_keyboard,
    main_menu_keyboard,
    result_screen_keyboard,
    manager_car_detail_keyboard,
    manager_cars_page_keyboard,
    monitoring_offer_row,
    my_cars_list_keyboard,
    search_entry_keyboard,
    search_result_keyboard,
)
from reader.turkey_bot.known_users_repository import TurkeyBotKnownUsersRepository
from reader.protocol_support.service import ProtocolSupportService
from reader.protocol_support.telethon_gateway import handle_private_support
from reader.turkey_bot.texts import (
    BACK_LABEL,
    DEBT_REFRESH_STARTED_TEXT,
    DEBT_REPORT_EXPIRED_TEXT,
    MAIN_MENU_TEXT,
    UNKNOWN_BUTTON_TEXT,
)

logger = logging.getLogger(__name__)


def register(
    client: TelegramClient,
    controller: ConversationController,
    known_users_repository: TurkeyBotKnownUsersRepository | None = None,
    support: ProtocolSupportService | None = None,
    esim=None,
) -> None:
    """esim — reader.esim_shop.EsimShop или None (раздел «📶 Интернет в Турции»
    выключен: обработчики ведут себя в точности как раньше).

    Регистрирует NewMessage/CallbackQuery handlers на уже
    сконфигурированном bot-mode TelegramClient (см.
    reader/turkey_bot/main.py)."""

    def _record_known_user(
        telegram_user_id: int,
        telegram_chat_id: int,
        username: str | None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> None:
        if known_users_repository is not None:
            known_users_repository.record_seen(
                telegram_user_id=telegram_user_id, telegram_chat_id=telegram_chat_id,
                telegram_username=username, first_name=first_name, last_name=last_name,
            )

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def _on_message(event: events.NewMessage.Event) -> None:
        # «👨‍💼 Оператор» / открытый диалог с оператором — раньше обычной
        # логики (в т.ч. раньше «голого номера» как запроса проверки).
        trusted = controller.is_trusted(event.sender_id)
        # Ссылка /start esim_<код> при открытом диалоге с оператором: допущенному — сразу в раздел eSIM,
        # остальным — менеджерам уходит только «/start» (одноразовый код в группу не попадает).
        if esim is not None and await esim.handle_claim_during_support(event, support, is_trusted=trusted):
            return
        if await handle_private_support(
            event, support, is_trusted=trusted, reset_state=lambda: controller.reset_conversation(event.chat_id),
            main_menu=main_menu_keyboard(is_trusted=trusted, user_id=event.sender_id), main_menu_text=MAIN_MENU_TEXT,
            forward_text=esim.support_forward_text if esim is not None else None,
        ):
            if esim is not None:
                esim.stop_waiting_question(event.sender_id)
            return

        text = event.raw_text
        if not text or not text.strip():
            return

        sender = await event.get_sender()
        username = getattr(sender, "username", None) if sender is not None else None
        first_name = getattr(sender, "first_name", None) if sender is not None else None
        last_name = getattr(sender, "last_name", None) if sender is not None else None
        _record_known_user(event.sender_id, event.chat_id, username, first_name, last_name)
        is_trusted = controller.is_trusted(event.sender_id)
        is_admin = _is_admin(controller, event.sender_id)

        # «📶 Интернет в Турции» и /start esim_<код> — раздел eSIM (без номера авто),
        # только для допущенных: у остальных текст идёт в логику штрафов как раньше.
        if esim is not None and esim.wants_message(text, event.sender_id):
            await esim.handle_message(event, is_trusted=is_trusted)
            return

        reply = await controller.handle_text(
            text, chat_id=event.chat_id, telegram_user_id=event.sender_id,
        )
        await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin)
        await _deliver_outgoing(event, reply)

    @client.on(events.CallbackQuery(func=lambda e: e.is_private))
    async def _on_callback(event: events.CallbackQuery.Event) -> None:
        sender = await event.get_sender()
        username = getattr(sender, "username", None) if sender is not None else None
        first_name = getattr(sender, "first_name", None) if sender is not None else None
        last_name = getattr(sender, "last_name", None) if sender is not None else None
        _record_known_user(event.sender_id, event.chat_id, username, first_name, last_name)
        is_trusted = controller.is_trusted(event.sender_id)
        is_admin = _is_admin(controller, event.sender_id)

        if esim is not None and isinstance(event.data, bytes) and event.data.startswith(b"esim:"):
            await esim.handle_callback(event, is_trusted=is_trusted)
            return
        if esim is not None:
            esim.stop_waiting_question(event.sender_id)

        if event.data == CANCEL_CALLBACK_DATA:
            # «❌ Отмена» под вводом имени/Telegram сама возвращает к «👤 Данные
            # клиента» этой машины — ей шаг нужен (см. handle_cancel).
            reply = await controller.handle_cancel(chat_id=event.chat_id, telegram_user_id=event.sender_id)
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin)
            return

        # Любая другая кнопка (в т.ч. устаревшая или чужая) закрывает
        # незавершённый ввод «👤 Данных клиента» до своей работы: текст, набранный
        # потом, не попадёт к машине, которую менеджер уже покинул, и не станет
        # новой машиной (подсказка «ввод закрыт»). ✏️/🔗 открывают ввод заново.
        _drop_client_data_step(controller, event.chat_id)

        if event.data == HELP_BACK_TO_MAIN_CALLBACK_DATA:
            reply = controller.handle_help_back_to_main()
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin)
            return

        help_section = decode_help_callback(event.data)
        if help_section is not None:
            reply = controller.handle_help_callback(help_section)
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin)
            return

        if event.data == BACK_TO_MY_CARS_CALLBACK_DATA:
            # ⬅️ Назад из карточки -> обновлённый список "🚗 Мои
            # автомобили" (см. задачу п.8: НЕ главное меню) — та же
            # ownership-проверка, что и у обычного handle_my_cars (список
            # уже отфильтрован по event.sender_id на уровне SQL).
            reply = controller.handle_my_cars(chat_id=event.chat_id, telegram_user_id=event.sender_id)
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        car_open_id = decode_car_open_callback(event.data)
        if car_open_id is not None:
            reply = controller.handle_car_open(car_open_id, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        car_open_plate = decode_car_open_by_plate_callback(event.data)
        if car_open_plate is not None:
            reply = controller.handle_car_open_by_plate(car_open_plate, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        result_action = decode_result_action_callback(event.data)
        if result_action is not None:
            # «📋 Подробнее» / «⬅️ Назад» к результату: та же сохранённая
            # проверка, без запроса к сайтам — правим сообщение на месте.
            # Длинные подробности (несколько сообщений) — новыми сообщениями:
            # экран результата остаётся, обрывков не будет.
            action, car_id, run_id = result_action
            reply = await controller.handle_result_action(
                action, car_id, run_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(
                event, reply, is_trusted=is_trusted, is_admin=is_admin,
                prefer_edit=len(_split_telegram_text(reply.text)) == 1,
            )
            return

        car_action = decode_car_action_callback(event.data)
        if car_action is not None:
            action, car_id = car_action
            if action == "check":
                # "check" запускает UnifiedTurkeyCheckService (Avrasya+KGM,
                # до 35 CAPTCHA-попыток на провайдера; GİB в ручной проверке
                # не запрашивается — только плановым проходом по очереди) —
                # это 9-34+ секунд реального времени (см. диагностику
                # "QueryIdInvalidError после долгой manual check"). К
                # моменту завершения Telegram callback-query токен уже
                # истекает, и event.answer() ПОСЛЕ проверки бросает
                # QueryIdInvalidError, которая (будучи непойманной) рушила
                # весь handler ДО _send_reply — итоговый ответ терялся,
                # хотя проверка успешно завершалась. Поэтому ack делаем
                # СРАЗУ, до начала проверки (тот же приём, что и у
                # debt_refresh_confirm выше), и ловим ИМЕННО ожидаемый
                # QueryIdInvalidError — остальные Telegram-ошибки не
                # маскируем.
                try:
                    await event.answer()
                except QueryIdInvalidError:
                    pass
                reply = await controller.handle_car_action(
                    action, car_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
                )
                if reply is None:
                    # Ответ уже отправлен выше (event.answer() нельзя
                    # вызвать дважды) — та же "неизвестная кнопка" ситуация
                    # (car_id удалён/чужой), но обычным сообщением вместо
                    # alert-попапа.
                    await event.respond(UNKNOWN_BUTTON_TEXT)
                    return
                await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=False)
                return
            reply = await controller.handle_car_action(
                action, car_id, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            # my-cars/card/toggle/delete flow -> редактируем СУЩЕСТВУЮЩЕЕ
            # сообщение (см. задачу п.5: "не создавать новое сообщение без
            # необходимости... повторить Georgian bot pattern") — "history"
            # даёт полноценный отчёт (та же логика, что раньше объединяла
            # его с "check": новое сообщение уместнее, чем правка карточки)
            # — back_to_car_id всё равно даёт путь назад к карточке (см.
            # _first_message_buttons). offer_monitor_on («▶️ Включить
            # мониторинг» под результатом проверки) — тоже новое сообщение:
            # результат проверки над ним остаётся на экране.
            await _send_reply(
                event, reply, is_trusted=is_trusted, is_admin=is_admin,
                prefer_edit=action not in ("history", "offer_monitor_on"),
            )
            await _deliver_outgoing(event, reply)  # удаление машины-якоря — уведомление клиенту
            return

        # manager/trusted-operator "🚗 Мои автомобили" (см. задачу
        # "Реализуем manager/trusted 'Мои автомобили' для Turkey bot") —
        # is_trusted перепроверяется ВНУТРИ controller-методов на каждый
        # вызов (см. задачу п.8.H), не только здесь через is_trusted
        # переменную выше (которая только решает layout main_menu_keyboard) —
        # None от controller означает либо НЕ trusted, либо car_id не
        # существует, в обоих случаях один и тот же безопасный отказ.
        manager_page = decode_manager_cars_page_callback(event.data)
        if manager_page is not None:
            reply = controller.handle_manager_cars_page(manager_page, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        manager_car_open = decode_manager_car_open_callback(event.data)
        if manager_car_open is not None:
            car_id, page = manager_car_open
            reply = controller.handle_manager_car_open(car_id, page, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        manager_car_toggle = decode_manager_car_toggle_callback(event.data)
        if manager_car_toggle is not None:
            car_id, page = manager_car_toggle
            reply = controller.handle_manager_car_toggle(car_id, page, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        # 👤 Привязка клиента — менеджерские действия (is_trusted и car_id
        # перепроверяются в controller) и ответ клиента ✅/❌.
        client_link = decode_client_link_callback(event.data)
        if client_link is not None:
            action, car_id, page, extra = client_link
            reply = controller.handle_client_link_action(
                action, car_id, page, extra, chat_id=event.chat_id, telegram_user_id=event.sender_id,
            )
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            # Ссылку-приглашение (менеджер её пересылает) и подсказки ввода
            # имени/Telegram — новым сообщением (экран остаётся выше), остальное —
            # правкой экрана.
            await _send_reply(
                event, reply, is_trusted=is_trusted, is_admin=is_admin,
                prefer_edit=action not in ("invite", "name", "telegram", "username"),
            )
            await _deliver_outgoing(event, reply)
            return

        search_plate = decode_admin_search_results_callback(event.data)
        if search_plate is not None:
            reply = controller.handle_admin_link_search_results(search_plate, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        orphan = decode_orphan_callback(event.data)
        if orphan is not None:
            action, first, extra, token = orphan
            reply = controller.handle_orphan_action(action, first, extra, token, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            await _deliver_outgoing(event, reply)
            return

        client_link_answer = decode_client_link_answer_callback(event.data)
        if client_link_answer is not None:
            link_id, confirm = client_link_answer
            reply = controller.handle_client_link_answer(link_id, confirm, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            await _deliver_outgoing(event, reply)
            return

        search_page = decode_search_page_callback(event.data)
        if search_page is not None:
            query_type, query, page = search_page
            reply = controller.handle_search_page(query_type, query, page, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        if decode_search_new_callback(event.data):
            reply = controller.handle_search_new(chat_id=event.chat_id, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        if decode_search_back_callback(event.data):
            reply = controller.handle_search_back(chat_id=event.chat_id, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        if decode_debt_refresh_pick_callback(event.data):
            reply = controller.handle_debt_refresh_pick(telegram_user_id=event.sender_id)
            await event.answer()
            # Подтверждение — отдельным сообщением: отчёт статистики, под
            # которым нажата кнопка, остаётся в чате, чтобы сравнить его с
            # отчётом после проверки (как у Georgia-бота).
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=False)
            return

        if decode_debt_refresh_confirm_callback(event.data):
            # Немедленный event.answer() ДО (а не после) долгой live-
            # проверки (см. задачу "TELEGRAM CALLBACK UX") — в отличие от
            # остальных callback'ов этого файла: refresh может проверять
            # много машин подряд (до 35 captcha-попыток на провайдера
            # каждая, см. TurkeyDebtRefreshService._REFRESH_MAX_ATTEMPTS) —
            # ждать этого перед снятием спиннера кнопки означало бы риск
            # "зависшего" индикатора загрузки у менеджера.
            await event.answer()
            if is_trusted:
                # Кнопки подтверждения снимаются сразу: повторное нажатие ✅
                # на этом сообщении — и во время проверки, и после неё —
                # вторую массовую проверку не запустит (во время проверки её
                # и так не даёт TurkeyDebtRefreshService). Итог придёт
                # отдельным сообщением — новым отчётом статистики.
                try:
                    await event.edit(DEBT_REFRESH_STARTED_TEXT, buttons=None)
                except MessageNotModifiedError:
                    pass
                except Exception:
                    logger.warning("Turkey debt refresh: не удалось снять кнопки подтверждения", exc_info=True)
            reply = await controller.handle_debt_refresh_confirm(telegram_user_id=event.sender_id)
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=False)
            return

        if decode_debt_refresh_cancel_callback(event.data):
            reply = controller.handle_debt_refresh_cancel(telegram_user_id=event.sender_id)
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        debt_report_page = decode_debt_report_page_callback(event.data)
        if debt_report_page is not None:
            report_id, page = debt_report_page
            reply = controller.handle_debt_report_page(report_id, page, telegram_user_id=event.sender_id)
            if reply is None:
                await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)
                return
            if reply is DEBT_REPORT_EXPIRED:
                # Отчёт уже не листается — сообщение остаётся как есть.
                await event.answer(DEBT_REPORT_EXPIRED_TEXT, alert=True)
                return
            await event.answer()
            await _send_reply(event, reply, is_trusted=is_trusted, is_admin=is_admin, prefer_edit=True)
            return

        await event.answer(UNKNOWN_BUTTON_TEXT, alert=True)

    async def _deliver_outgoing(event, reply: BotReply) -> None:
        """Сообщения в ДРУГИЕ приватные чаты (запрос клиенту, уведомление
        менеджеру) — после ответа текущему чату. Не дошло — короткая
        подсказка в текущий чат, если она задана."""
        for message in reply.outgoing_messages:
            buttons = client_link_confirm_keyboard(message.confirm_link_id) if message.confirm_link_id else None
            try:
                await client.send_message(message.chat_id, message.text, buttons=buttons)
            except Exception:
                logger.warning("Turkey client link: сообщение в другой чат не отправлено", exc_info=True)
                if message.on_failure_text:
                    await event.respond(message.on_failure_text)

    logger.info("✔ Turkey bot handlers зарегистрированы")


def _is_admin(controller, telegram_user_id: int) -> bool:
    """Администратор бота (см. ConversationController.is_admin); контроллер
    без этого метода — администраторов нет."""
    check = getattr(controller, "is_admin", None)
    return bool(check(telegram_user_id)) if check is not None else False


def _car_result_rows(reply: BotReply) -> list[list[Button]]:
    """Под результатом проверки: [▶️ Включить мониторинг] (только если
    нажатие действительно его включит, см. ConversationController.
    _gib_state_and_offer), затем [⬅️ Назад] к карточке автомобиля."""
    rows = []
    if reply.offer_monitoring_car_id is not None:
        rows.append(monitoring_offer_row(reply.offer_monitoring_car_id))
    if reply.back_to_car_id is not None:
        rows.append([Button.inline(BACK_LABEL, encode_car_open_callback(reply.back_to_car_id))])
    return rows


def _drop_client_data_step(controller, chat_id: int) -> None:
    """См. ConversationController.drop_client_data_step; контроллер без этого
    метода — шагов «👤 Данных клиента» нет."""
    drop = getattr(controller, "drop_client_data_step", None)
    if drop is not None:
        drop(chat_id)


def _first_message_buttons(
    reply: BotReply, *, is_trusted: bool, has_extra: bool, is_admin: bool = False, user_id: int | None = None,
):
    """Приоритет клавiатур на ПЕРВОМ отправленном сообщении (Telethon не
    может совместить несколько видов сразу) — show_cancel_button >
    my_cars/check-picker > manager_cars_page_options > manager_car_detail_page >
    car_delete_confirm > car_card > check_now_confirmation > cta_buttons
    (+ offer_monitoring_car_id и back_to_car_id, если заданы) >
    offer_monitoring_car_id/back_to_car_id >
    show_georgian_bot_link > help_keyboard > отчёт статистики (листание +
    🔄, см. debt_report_keyboard) > подтверждение проверки > 🔄 >
    show_main_menu (если нет extra_texts). manager_cars_page_options/manager_car_detail_page — см.
    задачу "Реализуем manager/trusted 'Мои автомобили' для Turkey bot" —
    ОТДЕЛЬНЫЕ поля от my_cars выше, никогда не заданы одновременно с ним
    (см. ConversationController: self-service и manager — разные ветки
    handle_text)."""
    if reply.show_cancel_button:
        return cancel_keyboard()
    if reply.my_cars is not None:
        cars = list(reply.my_cars)
        if reply.is_check_picker:
            return check_now_picker_keyboard(cars)
        return my_cars_list_keyboard(cars, reply.my_cars_monitoring_active or {})
    if reply.manager_cars_page_options is not None:
        return manager_cars_page_keyboard(
            reply.manager_cars_page_options,
            page=reply.manager_cars_page or 0,
            total_pages=reply.manager_cars_total_pages or 1,
        )
    if reply.manager_car_detail_page is not None:
        return manager_car_detail_keyboard(reply.manager_car_detail_page, car_id=reply.manager_car_detail_car_id)
    if reply.client_link_confirm_id is not None:
        return client_link_confirm_keyboard(reply.client_link_confirm_id)
    if reply.orphan_confirm is not None:
        return orphan_confirm_keyboard(*reply.orphan_confirm)
    if reply.orphan_picker is not None:
        link_id, options, action, back = reply.orphan_picker
        return orphan_picker_keyboard(link_id, list(options), action=action, back=back)
    if reply.admin_link_search:
        return admin_link_search_keyboard(list(reply.admin_link_search))
    if reply.orphan_list is not None:
        page, total_pages, options = reply.orphan_list
        return orphan_list_keyboard(page, total_pages, list(options))
    if reply.client_link_unlink_confirm is not None:
        return client_link_unlink_confirm_keyboard(*reply.client_link_unlink_confirm)
    if reply.client_link_pick is not None:
        car_id, page, options, pick_page, total_pages = reply.client_link_pick
        return client_link_pick_keyboard(car_id, page, list(options), pick_page=pick_page, total_pages=total_pages)
    if reply.client_link_screen is not None:
        screen = reply.client_link_screen
        return client_link_screen_keyboard(
            screen.car_id, screen.page, has_name=screen.has_name, has_contact=screen.has_contact,
            invite_pending=screen.invite_pending, link_active=screen.link_active,
        )
    if reply.client_invite_screen is not None:
        car_id, page, request_username, new_invite = reply.client_invite_screen
        return client_invite_screen_keyboard(car_id, page, request_username=request_username, new_invite=new_invite)
    if reply.client_link_back is not None:
        # Под ссылкой-приглашением и «запрос отправлен» — только «⬅️ Назад».
        return client_link_back_keyboard(*reply.client_link_back)
    if reply.car_delete_confirm_car_id is not None:
        return car_delete_confirm_keyboard(reply.car_delete_confirm_car_id)
    if reply.car_card is not None:
        return car_card_keyboard(reply.car_card, monitoring_active=reply.car_card_monitoring_active)
    if reply.check_now_confirmation_car_id is not None:
        return add_car_confirmation_keyboard(
            reply.check_now_confirmation_car_id, offer_client_link=reply.offer_client_link,
            offer_monitoring=reply.offer_monitoring_car_id is not None,
        )
    if reply.result_screen is not None and not has_extra:
        screen = reply.result_screen
        return result_screen_keyboard(
            car_id=screen.car_id, run_id=screen.run_id, has_debt=screen.has_debt, details=screen.details,
            cta_buttons=reply.cta_buttons, offer_monitoring_car_id=reply.offer_monitoring_car_id,
        )
    if reply.cta_buttons and not has_extra:
        return [[Button.url(label, url) for label, url in reply.cta_buttons], *_car_result_rows(reply)]
    if reply.back_to_car_id is not None or reply.offer_monitoring_car_id is not None:
        return _car_result_rows(reply)
    if reply.show_georgian_bot_link:
        return georgian_bot_link_keyboard()
    if reply.search_prompt:
        # Manager/trusted Search (см. задачу) — экран ввода запроса.
        return search_entry_keyboard()
    if reply.search_result_shown:
        return search_result_keyboard(
            query_type=reply.search_query_type, query=reply.search_query,
            page=reply.search_page, total_pages=reply.search_total_pages,
        )
    if reply.help_keyboard == "menu":
        return help_menu_keyboard()
    if reply.help_keyboard == "section":
        return help_section_keyboard()
    if reply.debt_report_id is not None and not has_extra:
        report_buttons = debt_report_keyboard(
            report_id=reply.debt_report_id, page=reply.debt_list_page, total_pages=reply.debt_list_total_pages,
            refresh_button=reply.debt_refresh_available,
        )
        if report_buttons is not None:
            return report_buttons
    if reply.debt_refresh_confirm_car_count is not None:
        return debt_refresh_confirm_keyboard(reply.debt_refresh_confirm_car_count)
    if reply.debt_refresh_available and not has_extra:
        return debt_refresh_button_keyboard()
    if reply.show_main_menu and not has_extra:
        return main_menu_keyboard(is_trusted=is_trusted, is_admin=is_admin, user_id=user_id)
    return None


# Production bug (см. журнал/diagnostic report "expired Georgia Check Now
# UX"/K935EC07 — 2026-10-21): event.respond(reply.text, ...) падал с
# telethon.errors.rpcerrorlist.MessageTooLongError для машин с большим
# количеством штрафов (K935EC07: 40 combined debt items по gib+kgm+avrasya,
# ₺6265) — unified check успевал завершиться, но СГЕНЕРИРОВАННЫЙ текст
# ответа превышал предел Telegram, exception падал unhandled в Telethon
# _dispatch_update, пользователь не получал вообще никакого ответа. ТОТ ЖЕ
# proven pattern, что уже чинил идентичный баг на Georgia (см.
# reader/public_bot/handlers.py::_TELEGRAM_SAFE_TEXT_LIMIT/
# _split_telegram_text, commit 6869009 "fix: split long Telegram replies")
# — те же имя/значение/алгоритм, никакой новой реализации.
_TELEGRAM_SAFE_TEXT_LIMIT = 3900


def _split_telegram_text(text: str, *, limit: int = _TELEGRAM_SAFE_TEXT_LIMIT) -> list[str]:
    """Режет text на куски <= limit символов, НИКОГДА не теряя и не
    дублируя ни одного символа ("".join(_split_telegram_text(text)) ==
    text всегда, см. тесты) — байт-в-байт тот же алгоритм, что и
    reader/public_bot/handlers.py::_split_telegram_text (см. design report
    "не придумывай другой chunking algorithm без необходимости").
    Предпочитает границы строк (splitlines(keepends=True) сохраняет
    исходные символы конца строки ровно как они были, что и даёт лёгкое
    "join без потерь"). Если ОДНА строка сама по себе длиннее limit —
    режется жёстко, по limit символов, без попытки угадать "красивую"
    границу внутри неё."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(line), limit):
                chunks.append(line[start:start + limit])
            continue
        if current and len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks


async def _send_reply(
    event, reply: BotReply, *, is_trusted: bool = False, prefer_edit: bool = False, is_admin: bool = False,
) -> None:
    """extra_texts — дополнительные сообщения ПОСЛЕ основного; cta_buttons/
    show_main_menu (если установлены) прикрепляются к ПОСЛЕДНЕМУ из них, а
    не к первому — кнопки должны появиться там, где разговор реально
    завершился.

    prefer_edit=True — редактирует СУЩЕСТВУЮЩЕЕ сообщение (event.edit)
    вместо отправки нового (см. reader/public_bot/handlers.py::_send_reply
    — тот же Georgian pattern "не создавать новое сообщение без
    необходимости"), с safe fallback на event.respond, если редактирование
    невозможно (например, сообщение слишком старое для Telegram edit-
    window).

    Длинный reply.text/extra_text (см. production bug K935EC07 —
    MessageTooLongError) безопасно режется _split_telegram_text() на
    несколько Telegram-сообщений — короткий текст (подавляющее
    большинство случаев) даёт РОВНО один chunk, и поведение бит в бит
    совпадает с прежним (один edit/respond на блок). Кнопки, вычисленные
    для блока (first_buttons для основного текста, extra_buttons для
    extra_text), вешаются ТОЛЬКО на ПОСЛЕДНИЙ chunk ЭТОГО блока — ни один
    chunk не дублирует чужую клавиатуру, независимо от того, разрезан он
    или нет."""
    has_extra = bool(reply.extra_texts)

    user_id = getattr(event, "sender_id", None)
    first_buttons = _first_message_buttons(
        reply, is_trusted=is_trusted, is_admin=is_admin, has_extra=has_extra, user_id=user_id,
    )
    # Отчёт статистики (debt_report_id задан: 📊 Статистика, листание, итог
    # проверки) печатает имена пользователей из Telegram-профиля как есть, а в
    # имени бывает ссылка — Telegram построил бы из неё карточку-превью внутри
    # отчёта. Предпросмотр ссылок в отчёте отключён и при отправке, и при
    # редактировании; @логины остаются кликабельными. Так же без превью —
    # ответы с link_preview=False (подсказка ввода Telegram клиента с примером
    # «t.me/username»). Остальные ответы отправляются как раньше, без нового
    # аргумента.
    no_preview = (
        {"link_preview": False}
        if getattr(reply, "debt_report_id", None) is not None or not getattr(reply, "link_preview", True)
        else {}
    )
    main_chunks = _split_telegram_text(reply.text)
    main_last_index = len(main_chunks) - 1

    send_from = 0
    if prefer_edit:
        try:
            await event.edit(
                main_chunks[0], buttons=first_buttons if main_last_index == 0 else None, **no_preview,
            )
            send_from = 1
        except MessageNotModifiedError:
            # Сообщение уже показывает ровно этот текст и кнопки (например,
            # кнопка текущей страницы «2 / 5» или «◀️ Назад» на первой
            # странице) — копия новым сообщением не нужна.
            send_from = 1
        except Exception:
            # Как и у event.respond ниже — редактирование могло стать
            # недоступным (сообщение слишком старое для Telegram edit-
            # window), но результат всё равно должен дойти: send_from
            # остаётся 0, весь main_chunks (включая chunks[0]) уходит через
            # respond ниже, ничего не потеряно и не задвоено (edit выше
            # либо не отправил ничего вовсе, либо сам упал с исключением
            # до применения).
            logger.warning("Не удалось отредактировать сообщение Turkey test bot, отправляю новое", exc_info=True)

    for index in range(send_from, len(main_chunks)):
        await event.respond(
            main_chunks[index], buttons=first_buttons if index == main_last_index else None, **no_preview,
        )

    for extra_index, extra_text in enumerate(reply.extra_texts):
        is_last_extra = extra_index == len(reply.extra_texts) - 1
        if is_last_extra and reply.cta_buttons:
            extra_buttons = [[Button.url(label, url) for label, url in reply.cta_buttons]]
        elif is_last_extra and reply.debt_refresh_available:
            extra_buttons = debt_refresh_button_keyboard()
        elif is_last_extra and reply.show_main_menu:
            extra_buttons = main_menu_keyboard(is_trusted=is_trusted, is_admin=is_admin, user_id=user_id)
        else:
            extra_buttons = None

        extra_chunks = _split_telegram_text(extra_text)
        extra_last_index = len(extra_chunks) - 1
        for chunk_index, chunk in enumerate(extra_chunks):
            is_last_chunk_of_last_extra = is_last_extra and chunk_index == extra_last_index
            await event.respond(
                chunk, buttons=extra_buttons if is_last_chunk_of_last_extra else None, **no_preview,
            )
