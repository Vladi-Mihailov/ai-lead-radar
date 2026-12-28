"""Пользовательские тексты Turkey-бота. Русский язык — та же аудитория,
что и у @ProtocolGEbot (см. design report Stage 1).

ВАЖНО (см. задачу): сюда НИКОГДА не попадает GibSubmitOutcome.raw_data как
есть — format_has_debt_messages() ниже строит текст ТОЛЬКО из уже
типизированных GibFineRecord (см. reader/turkey_bot/gib/fine_parser.py),
которые сами по себе никогда не содержат KK_HASH/KK_KIMLIK (платёжные
токены GIB — этих полей нет в самом dataclass, не только "не показаны").
raw_data/messages целиком уходят только в TurkeyCheckRepository
(server-side), никогда в текст, который увидит пользователь.

location_ru/violation_description_ru (см. reader/turkey_bot/gib/
translation.py) показываются вместо турецкого оригинала, КОГДА они
заполнены — `location_ru or location` (та же логика для violation_
description) — тихий fallback на турецкий текст, если перевод недоступен/
не выполнялся (не пустая строка, не ошибка, см. conversation.py::
_translate_fines)."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from reader.plate_display import format_plate_for_telegram
from reader.telegram_markdown import escape_telethon_markdown, safe_telegram_username
from reader.turkey_bot.avrasya.models import AvrasyaDebtItem
from reader.turkey_bot.debt_refresh_service import TurkeyRefreshOutcome
from reader.turkey_bot.gib.models import GibFineRecord
from reader.turkey_bot.kgm.models import OPERATOR_DISPLAY_NAMES, KgmOperatorResult
from reader.turkey_bot.models import TurkeyUserCar
from reader.turkey_bot.statistics_service import (
    TurkeyProviderDebtState,
    TurkeyProviderFreshness,
    TurkeyStatistics,
)
from reader.turkey_bot.unified.categories import (
    CATEGORY_FINES,
    CATEGORY_ROADS,
    CATEGORY_TUNNEL,
    GIB_NOT_REQUESTED_ERROR_TYPE,
    Category,
    CategoryState,
    ResultView,
    build_result_view,
    kgm_item_operator,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt
from reader.turkey_bot.unified.models import (
    DebtItem,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    unchecked_sections,
    unchecked_sections_from_error_type,
)

# Тот же Europe/Istanbul, что и reader/turkey_bot/monitoring/
# scheduler_job.py::TURKEY_MONITORING_TZ — НЕ импортируется оттуда напрямую
# (texts.py — leaf-модуль, monitoring/ на него не завязан ни в одну
# сторону), значение продублировано намеренно как константа отображения.
_DISPLAY_TZ = ZoneInfo("Europe/Istanbul")

# Telegram режет сообщение на границе 4096 символов — см. format_has_debt_
# messages()/_split_into_telegram_messages() про то, как несколько штрафов
# безопасно распределяются по нескольким сообщениям, не разрывая ни один
# штраф пополам (см. задачу: "preserve fine boundaries when splitting").
_TELEGRAM_MESSAGE_LIMIT = 4096

_KEYCAP_DIGITS = {
    "0": "0️⃣", "1": "1️⃣", "2": "2️⃣",
    "3": "3️⃣", "4": "4️⃣", "5": "5️⃣",
    "6": "6️⃣", "7": "7️⃣", "8": "8️⃣",
    "9": "9️⃣",
}

WELCOME_TEXT = (
    "🇹🇷 Проверка задолженностей по гос. номеру в Турции: штрафы ГИБДД, "
    "Евразийский тоннель, платные дороги и мосты.\n\n"
    "«🔎 Проверить сейчас» сразу проверяет тоннель, платные дороги и мосты. "
    "Штрафы проверяются автоматически раз в день — для автомобилей с включённым "
    "мониторингом.\n\n"
    "➕ Добавьте автомобиль, и бот предложит проверить его сразу и "
    "включить мониторинг (раз в день, 21:00 по времени Турции)."
)

ASK_PLATE_FOR_NEW_CAR_TEXT = (
    "Отправьте гос. номер автомобиля, который нужно добавить (например, А123АА123)."
)

CAR_ADDED_TEMPLATE = "🚗 {plate} добавлен."
CAR_ALREADY_EXISTS_TEMPLATE = "🚗 {plate} уже есть в вашем списке."

EMPTY_MY_CARS_TEXT = (
    "📋 У вас пока нет добавленных автомобилей.\n\n"
    "Нажмите «➕ Добавить авто», чтобы добавить первый."
)
# "🚗 Мои автомобили" (см. design report "Адаптация car-centric UX
# Georgian bot") — та же строка, что и reader/public_bot/texts.py::
# MY_CARS_HEADER (см. car_monitoring_state/format_car_button_label ниже —
# тот же ON/OFF-паттерн, адаптированный под Turkey: без периодов/дат
# окончания, только active: bool, см. TurkeyMonitoringSubscription).
MY_CARS_HEADER = "🚗 Мои автомобили"

# manager/trusted-operator "🚗 Мои автомобили" (см. задачу "Реализуем
# manager/trusted 'Мои автомобили' для Turkey bot" — референс: Georgian
# bot TRUSTED_TASKS_HEADER/format_trusted_tasks_page) — сознательно
# ОТДЕЛЬНЫЙ текст от MY_CARS_HEADER выше, чтобы оператору было сразу
# видно, что он смотрит на ВСЕ машины, а не только свои.
MANAGER_CARS_HEADER = "🚗 Все автомобили"
MANAGER_CARS_EMPTY_TEXT = "Автомобилей пока нет ни у одного пользователя."


def format_manager_cars_page(*, page: int, total_pages: int) -> str:
    """Заголовок manager-списка — та же схема "Страница N из M" (1-indexed
    для человека), что и Georgian bot::format_trusted_tasks_page — список
    машин/владельцев ТОЛЬКО в inline-клавиатуре (см.
    keyboards.py::manager_cars_page_keyboard), не в этом тексте."""
    return f"{MANAGER_CARS_HEADER}\nСтраница {page + 1} из {total_pages}"

MONITORING_STOPPED_ALL_TEMPLATE = "⛔ Мониторинг остановлен для всех подписок ({count})."

HISTORY_EMPTY_TEMPLATE = "📜 История {plate}\n\nПроверок пока не было."

CAR_NOT_FOUND_TEXT = "Автомобиль не найден или принадлежит другому пользователю."

INVALID_PLATE_TEXT = (
    "Не похоже на гос. номер. Отправьте номер буквами (кириллица или "
    "латиница) и цифрами, например: А123АА123."
)

# Провайдер-агностичный текст (см. design report Stage 2B) — одинаково
# уместен и для GIB, и для Avrasya CAPTCHA: ни то, ни другое не упоминается
# по имени, поэтому переиспользуется для обоих провайдеров без дублирования.
ASK_CAPTCHA_TEXT = "Введите код с картинки (регистр — как на картинке)."

CAPTCHA_FETCH_FAILED_TEXT = (
    "Не удалось получить CAPTCHA с сайта GIB (сбой соединения). "
    "Попробуйте ещё раз через минуту."
)

AVRASYA_CAPTCHA_FETCH_FAILED_TEXT = (
    "Не удалось получить CAPTCHA с сайта Avrasya Tüneli (сбой соединения). "
    "Попробуйте ещё раз через минуту."
)

AVRASYA_RATE_LIMITED_TEXT = (
    "Сайт Avrasya Tüneli временно ограничивает частоту запросов. "
    "Попробуйте ещё раз через минуту."
)

KGM_CAPTCHA_FETCH_FAILED_TEXT = (
    "Не удалось получить CAPTCHA с сайта KGM (сбой соединения). "
    "Попробуйте ещё раз через минуту."
)

# Провайдер-агностичный (см. ASK_CAPTCHA_TEXT выше) — переиспользуется для
# обоих провайдеров.
CAPTCHA_REJECTED_RETRY_TEXT = "Код введён неверно. Вот новая CAPTCHA — попробуйте ещё раз."

# Провайдер-агностичный (не упоминает GIB по имени) — переиспользуется для
# обоих провайдеров, см. design report Stage 2B.
SESSION_EXPIRED_RETRY_TEXT = (
    "Предыдущая CAPTCHA-сессия больше не действительна (бот перезапускался "
    "или сессия истекла). Вот новая CAPTCHA для того же номера — введите код."
)

# Провайдер-агностичный — переиспользуется для обоих провайдеров.
SESSION_LOST_TEXT = (
    "Не удалось восстановить проверку. Отправьте гос. номер ещё раз, чтобы начать заново."
)

TRANSPORT_ERROR_TEXT = "Не удалось связаться с сайтом GIB. Попробуйте ещё раз через минуту."

AVRASYA_TRANSPORT_ERROR_TEXT = (
    "Не удалось связаться с сайтом Avrasya Tüneli. Попробуйте ещё раз через минуту."
)

KGM_TRANSPORT_ERROR_TEXT = "Не удалось связаться с сайтом KGM. Попробуйте ещё раз через минуту."

UNEXPECTED_ERROR_TEXT = (
    "GIB вернул ответ в формате, который бот пока не понимает. Мы уже знаем "
    "об этом — попробуйте позже."
)

# Используется и для реально "unexpected", и для (пока никогда не
# наблюдавшегося вживую) has_debt (см. design report Stage 2B: "do not
# guess its schema or expose raw JSON to the user") — сырой ответ уходит
# ТОЛЬКО в TurkeyTollCheckRepository (server-side), пользователь видит
# одинаковое безопасное сообщение для обоих случаев, пока реальная форма
# has_debt не будет захвачена вживую (см. avrasya/parser.py).
AVRASYA_UNEXPECTED_TEXT = (
    "Avrasya Tüneli вернул ответ, который бот пока не понимает. Мы уже "
    "знаем об этом — попробуйте позже."
)

# Тот же принцип, что и AVRASYA_UNEXPECTED_TEXT — покрывает и реально
# "unexpected" (см. reader/turkey_bot/kgm/parser.py про fail-closed
# правила), и (пока не подтверждённый вживую) has_debt без единой
# распарсенной записи.
KGM_UNEXPECTED_TEXT = (
    "KGM вернул ответ, который бот пока не понимает. Мы уже знаем об "
    "этом — попробуйте позже."
)

# Возврат в главное меню из диалога с оператором (тот же приём, что у GE).
MAIN_MENU_TEXT = "🚗 Штрафы Турции 🇹🇷"
CANCEL_CONFIRM_TEXT = "Проверка отменена. Отправьте гос. номер, чтобы начать заново."
NOTHING_TO_CANCEL_TEXT = "Сейчас нет активной проверки для отмены."

CANCEL_BUTTON_LABEL = "❌ Отмена"

# Главное reply-меню (см. reader/turkey_bot/keyboards.py::main_menu_keyboard) -
# GARAGE_LABEL/CHECK_FINES_LABEL/CHECK_TOLLS_LABEL видны ВСЕМ,
# STATISTICS_LABEL — ТОЛЬКО trusted-менеджерам (см. design report: "reuse
# the same trusted manager IDs... already used by ProtocolGEbot" —
# settings.public_bot.trusted_operator_user_ids). CHECK_FINES_LABEL/
# CHECK_TOLLS_LABEL ТАКЖЕ переиспользуются как текст inline-кнопок в
# garage_keyboard() (см. design report Stage 2B: "Saved cars must show
# both actions" — те же две подписи, одна константа на каждую, не
# дублируются под другим именем).
# НОВОЕ главное меню (см. design report "Перестроить UX Turkey test bot",
# reader/turkey_bot/keyboards.py::main_menu_keyboard) — GİB/Avrasya/KGM
# больше не выбираются пользователем явно (см. UnifiedTurkeyCheckService),
# поэтому CHECK_FINES_LABEL/CHECK_TOLLS_LABEL ниже сохранены как константы
# (ссылки на них могут остаться в старых текстах справки), но БОЛЬШЕ НЕ
# используются в главном меню/клавиатурах.
ADD_CAR_LABEL = "➕ Добавить авто"
MY_CARS_LABEL = "📋 Мои авто"
CHECK_NOW_LABEL = "🔎 Проверить сейчас"
# ⛔ Остановить мониторинг — БОЛЬШЕ НЕ показывается в manager main menu
# (см. задачу "manager/trusted Search" п.1/п.16: заменена на SEARCH_LABEL
# ниже, см. reader/turkey_bot/keyboards.py::main_menu_keyboard) —
# константа и её underlying-логика (handle_stop_monitoring/
# TurkeyMonitoringSubscriptionRepository.deactivate_all) сознательно НЕ
# удалены (задача явно требует "underlying functionality не удалять").
STOP_MONITORING_LABEL = "⛔ Остановить мониторинг"
# Manager/trusted Search (см. задачу) — заменяет STOP_MONITORING_LABEL в
# manager main menu.
SEARCH_LABEL = "🔎 Поиск"
# Play/stop-иконки (см. задачу "Адаптация car-centric UX Georgian bot") —
# ОТЛИЧАЮТСЯ от буквальной формулировки Georgian bot (TURN_OFF_BUTTON_LABEL
# = "⏸ Выключить мониторинг", pause-иконка) — здесь используется точный
# текст, явно и многократно заданный в задаче для карточки Turkey-авто.
ENABLE_MONITORING_LABEL = "▶️ Включить мониторинг"
DISABLE_MONITORING_LABEL = "⏹ Отключить мониторинг"
# Ответ на «▶️ Включить мониторинг» под результатом «🔎 Проверить сейчас» и
# под «🚗 … добавлен» (новое сообщение над карточкой автомобиля).
MONITORING_OFFER_ENABLED_TEXT = (
    "✅ Мониторинг включён. Штрафы будут проверены автоматически в ближайшие 21:00 по времени "
    "Турции (проверка — раз в день). Уведомления о новых задолженностях придут сюда."
)
HISTORY_LABEL = "📜 История"
DELETE_CAR_LABEL = "🗑 Удалить автомобиль"
BACK_LABEL = "⬅️ Назад"
# Под результатом проверки (задача 28.12.2026): повторная проверка и экран
# «Подробнее» той же проверки.
RECHECK_LABEL = "🔄 Проверить повторно"
DETAILS_LABEL = "📋 Подробнее"

# Двухшаговое подтверждение удаления (см. reader/public_bot/texts.py::
# DELETE_CAR_CONFIRM_BUTTON_LABEL/CANCEL_BUTTON_LABEL — тот же Georgian
# pattern, отдельная константа отмены, НЕ переиспользует CANCEL_BUTTON_LABEL
# выше — та привязана к другому flow (отмена ➕ Добавить авто) и к другому
# callback_data).
DELETE_CAR_CONFIRM_BUTTON_LABEL = "🗑 Да, удалить"
DELETE_CANCEL_LABEL = "Отмена"

# Общий, намеренно НЕИНФОРМАТИВНЫЙ отказ для ON/OFF/Delete confirm/cancel
# (см. UNKNOWN_BUTTON_TEXT ниже про тот же принцип для "не найдено/чужое")
# — используется, когда владение НА МОМЕНТ действия подтверждено, но само
# действие не может быть выполнено (гоночное состояние между двумя
# действиями одного пользователя).
CAR_ACTION_FAILED_TEXT = "⚠️ Не удалось выполнить действие — откройте автомобиль заново через «📋 Мои авто»."

GARAGE_LABEL = "🚗 Мои авто"
STATISTICS_LABEL = "📊 Статистика"
CHECK_FINES_LABEL = "🚔 Штрафы"
CHECK_TOLLS_LABEL = "🛣 Платные дороги"

# Подменю CHECK_TOLLS_LABEL (см. design report "Реализация KGM provider"
# п.10) — выбор конкретного провайдера платных дорог ДО ввода номера, а
# не сразу Avrasya (см. reader/turkey_bot/keyboards.py::
# toll_provider_keyboard). Avrasya НЕ удалена и НЕ изменена — только
# появился явный выбор рядом.
# Отображаемый текст — "🚇 Туннели" (не "Avrasya Tüneli", см. задачу:
# "изменить только отображаемый текст кнопки") — provider/callback
# по-прежнему буквально "avrasya" везде (см. keyboards.py::
# encode_toll_provider_callback/encode_garage_check_callback) — эта
# константа НЕ участвует в кодировании callback_data, только в тексте
# кнопки.
CHECK_TOLLS_AVRASYA_LABEL = "🚇 Туннели"
CHECK_TOLLS_KGM_LABEL = "🛣 Все дороги и мосты (KGM)"

# Укороченные подписи ТОЛЬКО для инлайн-кнопок гаража (см.
# reader/turkey_bot/keyboards.py::garage_keyboard, design report
# "унификация UI") — ОТДЕЛЬНЫЕ константы, НЕ переиспользуют
# CHECK_FINES_LABEL/CHECK_TOLLS_KGM_LABEL, потому что те показываются и в
# других местах (главное меню/подменю платных дорог), где текст менять не
# просили. callback_data/provider routing НЕ меняются вовсе (gib/avrasya/
# kgm остаются буквально теми же строками) — эти константы влияют
# ИСКЛЮЧИТЕЛЬНО на отображаемый текст кнопки.
GARAGE_CHECK_FINES_LABEL = "🚔 Штрафы"
GARAGE_CHECK_TOLLS_KGM_LABEL = "🛣 Дороги"
# ℹ️ Справка (см. design report) — видна ВСЕМ, как и CHECK_FINES_LABEL/
# CHECK_TOLLS_LABEL/GARAGE_LABEL (НЕ trusted-gated, в отличие от
# STATISTICS_LABEL).
HELP_LABEL = "ℹ️ Справка"

# Переход в Georgian-бот (см. design report "унификация UI") —
# GEORGIAN_BOT_LINK_LABEL теперь ОБЫЧНАЯ reply-кнопка в главном меню (ROW
# 2, см. reader/turkey_bot/keyboards.py::main_menu_keyboard), видна ВСЕМ
# пользователям одинаково (не trusted-gated). Нажатие распознаётся как
# текст (см. reader/turkey_bot/conversation.py::handle_text) и отвечает
# ОТДЕЛЬНЫМ сообщением (GEORGIAN_BOT_LINK_TEXT) с inline URL-кнопкой (см.
# georgian_bot_link_keyboard) — Telegram reply-кнопки физически не могут
# сами быть URL-кнопками. ProtocolGEbot — реальный username Georgian-бота,
# взят из reader/public_bot/main.py::_BOT_USERNAME (тот же приём
# отдельного hardcode на каждой стороне — оба бота полностью независимые
# процессы, не импортируют друг у друга).
GEORGIAN_BOT_LINK_LABEL = "🇬🇪 Штрафы Грузии"
GEORGIAN_BOT_LINK_TEXT = "🇬🇪 Проверка штрафов в Грузии"
GEORGIAN_BOT_URL = "https://t.me/ProtocolGEbot"

# Переход в страховой Turkey-бот @OSAGOTRbot (см. reader/public_bot/
# texts.py::OSAGO_LABEL/OSAGO_LINK_TEXT/OSAGO_BOT_URL — тот же приём,
# буквально воспроизведённый для Turkey: ОБЫЧНАЯ reply-кнопка в главном
# меню, видна ВСЕМ (не trusted-gated), использует УЖЕ существующий
# BotReply.cta_buttons (см. reader/turkey_bot/conversation.py::
# _debt_cta_buttons про тот же механизм) — отдельная inline-разметка
# (georgian_bot_link_keyboard-style) не заводится, она не нужна при одной
# кнопке. Вся логика оформления (цены, документы, заказ, оплата, полис) —
# только там; здесь лишь переход. start=turkey_bot — deep-link payload,
# который @OSAGOTRbot сохраняет как acquisition_source (см.
# app.telegram_bot.sessions.parse_source в auto-insurance — родовой,
# НЕ привязан к конкретному payload, "turkey_bot" уже работает без
# изменений на той стороне).
#
# НЕ ПУТАТЬ с _debt_cta_buttons()'s "🚗 ОСАГО Турции" (см. conversation.py)
# — та кнопка ведёт на человека-оператора (payment_help_contact_username)
# под результатом проверки задолженности, это ОТДЕЛЬНАЯ, уже существующая
# фича, которую эта задача не трогает.
OSAGO_TR_LABEL = "🛡 ОСАГО Турция"
OSAGO_TR_LINK_TEXT = (
    "🛡 ОСАГО Турция\n\n"
    "Оформление страховки происходит в нашем страховом боте.\n\n"
    "Нажмите кнопку ниже:"
)
OSAGO_TR_LINK_BUTTON_LABEL = "🚗 Оформить ОСАГО Турция"
OSAGO_TR_BOT_URL = "https://t.me/OSAGOTRbot?start=turkey_bot"

# One-off сообщение существующим пользователям после production
# deployment (см. задачу "Перенос Unified Turkey функционала в
# production" п.8, reader/turkey_bot/migration_notify.py::notify_all) —
# ТОЛЬКО production-бот когда-либо отправляет этот текст (test-бот у
# существующих пользователей не было, переносить нечего).
MIGRATION_NOTIFICATION_TEXT = (
    "🚗 Бот обновлён\n"
    "Ваши ранее проверенные автомобили добавлены в «Мои авто»"
)

# Подписи 4 разделов ℹ️ Справка + общая "⬅️ Назад" (см.
# reader/turkey_bot/keyboards.py::help_menu_keyboard/help_section_keyboard).
# HELP_GIB_LABEL/HELP_AVRASYA_LABEL — внутренние ключи секций ("gib"/
# "avrasya", см. conversation.py::handle_help_callback) НЕ переименованы
# (чисто техническая деталь маршрутизации, пользователю не видна), но сами
# подписи и содержимое обновлены под актуальный unified-UX (см. задачу
# "исправь справку в соответствии с актуальным функционалом" — раньше
# описывали provider-by-provider выбор через "🚔 Штрафы"/"🛣 Платные
# дороги" и видимую CAPTCHA, которых в текущем UI больше нет).
HELP_TERMS_LABEL = "📖 Термины"
HELP_GIB_LABEL = "❓ Как проверить авто"
HELP_AVRASYA_LABEL = "🔔 Мои авто и мониторинг"
HELP_PAYMENT_LABEL = "💳 Как оплатить"
HELP_BACK_LABEL = "⬅️ Назад"

# Показывается сразу после нажатия CHECK_FINES_LABEL/CHECK_TOLLS_LABEL в
# главном меню — armит соответствующего провайдера для СЛЕДУЮЩЕГО
# введённого номера (см. conversation.py::_STEP_AWAITING_PLATE). Голое
# ввод номера БЕЗ предварительного нажатия кнопки по-прежнему сразу
# начинает GIB-проверку (см. design report: "bare plate still defaults to
# GİB" — регрессия, не новое поведение).
ASK_PLATE_FOR_FINES_TEXT = (
    "Отправьте гос. номер автомобиля для проверки штрафов (например, А123АА123)."
)
ASK_PLATE_FOR_TOLLS_TEXT = (
    "Отправьте гос. номер автомобиля для проверки Евразийского тоннеля, платных "
    "дорог и мостов (например, А123АА123)."
)

# Показывается после нажатия CHECK_TOLLS_LABEL — ДО выбора конкретного
# провайдера (см. keyboards.py::toll_provider_keyboard).
CHOOSE_TOLL_PROVIDER_TEXT = "🛣 Проверить платные дороги — выберите, что проверить:"

ASK_PLATE_FOR_KGM_TEXT = (
    "Отправьте гос. номер автомобиля для проверки всех платных дорог и "
    "мостов Турции через KGM (например, А123АА123)."
)

GARAGE_HEADER = "🚗 Мои автомобили"
EMPTY_GARAGE_TEXT = (
    "🚗 У вас пока нет автомобилей.\n\n"
    "Проверьте автомобиль по номеру — после успешной проверки он появится здесь."
)

# Одна строка про OSAGO_TR_LABEL добавлена здесь (не в отдельный раздел
# ниже, см. задачу) — вся логика оформления находится в @OSAGOTRbot, не
# в этом боте, подробный раздел справки тут не нужен.
HELP_MENU_TEXT = (
    "ℹ️ Справка\n\n"
    "• 🛡 ОСАГО Турция — оформить страховку для поездки по Турции.\n\n"
    "Выберите раздел:"
)

HELP_TERMS_TEXT = (
    "📖 Термины\n\n"
    "👮 Штрафы ГИБДД Турции — дорожные штрафы из государственной системы "
    "Турции (GİB), в том числе штрафы за неоплаченный проезд по платным "
    "дорогам (HGS).\n\n"
    "🚇 Евразийский тоннель — платный автомобильный тоннель под Босфором "
    "(Avrasya Tüneli).\n\n"
    "🛣 Платные дороги и мосты — остальные платные дороги и мосты Турции.\n\n"
    "Тоннель, дороги и мосты проверяются по общей системе платных дорог Турции "
    "(KGM); долг за тоннель входит в итог один раз.\n\n"
    "💵 Стоимость — стоимость проезда, которую нужно было оплатить.\n\n"
    "⚠️ Штраф — дополнительная сумма за несвоевременную оплату проезда.\n\n"
    "💰 Итого к оплате — сумма найденных задолженностей. «Не менее» — часть "
    "источников не ответила, долг может быть больше.\n\n"
    "🕐 «Данные на …» — сумма из последней успешной проверки, а не только что "
    "полученная."
)

# См. задачу "исправь справку в соответствии с актуальным функционалом" —
# провайдер-by-провайдер выбор (отдельные кнопки "🚔 Штрафы"/"🛣 Платные
# дороги", видимая CAPTCHA) убран из UI (см. UnifiedTurkeyCheckService/
# CaptchaResolver — CAPTCHA решается сервером, пользователь её не видит,
# см. conversation.py docstring), текст справки обновлён под РЕАЛЬНЫЙ
# текущий flow: добавление номера -> ОДИН unified-результат сразу по всем
# трём источникам.
HELP_GIB_TEXT = (
    "❓ Как проверить авто\n\n"
    "1. Нажмите «➕ Добавить авто» и отправьте гос. номер (например, "
    "A123AA123) — или просто отправьте номер.\n"
    "2. Бот добавит автомобиль и предложит проверить его сразу.\n"
    "3. «🔎 Проверить сейчас» проверит Евразийский тоннель, платные дороги и "
    "мосты и покажет общий результат. Штрафы показываются по последней "
    "плановой проверке (раз в день, 21:00 по времени Турции) — для автомобилей "
    "с включённым мониторингом.\n"
    "4. «📋 Подробнее» под результатом — все найденные задолженности: даты, "
    "суммы и сроки оплаты."
)

HELP_AVRASYA_TEXT = (
    "🔔 Мои авто и мониторинг\n\n"
    "В разделе «📋 Мои авто» каждый автомобиль — отдельная кнопка: "
    "🟢 — мониторинг включён, ⚪ — выключен.\n\n"
    "Откройте автомобиль, чтобы:\n"
    "🔎 Проверить сейчас — сразу проверяет тоннель, платные дороги и мосты "
    "(штрафы — по последней плановой проверке);\n"
    "▶️/⏹ Включить/Отключить мониторинг — автоматическая проверка "
    "раз в день (21:00 по времени Турции) с уведомлением при "
    "появлении, исчезновении или изменении суммы задолженности;\n"
    "📜 История — прошлые проверки;\n"
    "🗑 Удалить автомобиль — с подтверждением."
)

# CTA ("💳 Оплатить в рублях"/"🚗 ОСАГО Турции") появляется после ЛЮБОГО
# unified-результата с has_debt — по GİB, Avrasya Tüneli ИЛИ KGM (см.
# reader/turkey_bot/conversation.py::_debt_cta_buttons/
# _run_manual_check — НЕ только Avrasya, как было раньше при
# provider-специфичном UX). URL кнопок НЕ повторяется здесь текстом
# (settings.public_bot.payment_help_contact_username остаётся единственным
# источником) — этот текст только объясняет, что кнопки делают.
HELP_PAYMENT_TEXT = (
    "💳 Как оплатить\n\n"
    "Бот сам не принимает оплату.\n\n"
    "Если при проверке будет найдена задолженность (штрафы, Евразийский "
    "тоннель, платные дороги или мосты), под результатом появятся кнопки:\n\n"
    "💳 Оплатить в рублях\n"
    "🚗 ОСАГО Турции\n\n"
    "Они откроют чат с оператором, который поможет с оплатой/оформлением."
)

# Общий, намеренно НЕИНФОРМАТИВНЫЙ текст — и для реально неизвестного
# callback_data, и для garage-callback'а с чужим/несуществующим car_id (см.
# design report: одинаковый ответ в обоих случаях — НЕ раскрывает,
# существует ли машина вообще, просто принадлежит не этому пользователю,
# см. задачу: "A normal user must not be able to inspect another user's
# garage by forging callback data").
UNKNOWN_BUTTON_TEXT = "Неизвестная или устаревшая кнопка"


def no_debt_text(plate: str) -> str:
    return f"✅ {plate}: штрафов и задолженности в GIB не найдено."


def avrasya_no_debt_text(plate: str) -> str:
    """См. design report Stage 2B: "clear user-facing success message
    that no unpaid Avrasya passages were found" — HTTP 404 + пустое тело
    (см. avrasya/parser.py — реально увиденная вживую форма)."""
    return f"✅ {plate}: неоплаченных проездов по Avrasya Tüneli не найдено."


def kgm_no_debt_text(plate: str) -> str:
    """См. reader/turkey_bot/kgm/parser.py::parse_result_panel — "общий
    no_debt" требует, чтобы ВСЕ 10 операторов страницы явно сообщили
    "Kayıt yok." — ПОДТВЕРЖДЕНО вживую (design report "KGM no_debt live
    confirmation", plate A123AA180, см. tests/fixtures/
    kgm_sorgulama_a123aa180_no_debt.html)."""
    return f"✅ {plate}: неоплаченных проездов по платным дорогам и мостам Турции (KGM) не найдено."


def _format_try_amount(amount: Decimal) -> str:
    """Российский числовой формат (пробел — разделитель тысяч), суффикс
    "₺" (см. design report Stage 2C, желаемый вывод: "780 ₺"/"1 800 ₺") —
    БЕЗ дробной части, когда сумма целая (реально увиденные вживую суммы
    все целые, см. parser.py), иначе — 2 знака после запятой (Decimal-safe,
    см. avrasya/parser.py::_parse_decimal_amount про то, откуда приходит
    Decimal без float-артефактов)."""
    quantized = amount.quantize(Decimal("0.01"))
    if quantized == quantized.to_integral_value():
        return f"{int(quantized):,}".replace(",", " ") + " ₺"
    formatted = f"{quantized:,.2f}".replace(",", " ").replace(".", ",")
    return f"{formatted} ₺"


def format_avrasya_has_debt_message(plate: str, debt_items: tuple[AvrasyaDebtItem, ...]) -> str:
    """См. design report Stage 2C — строит текст ТОЛЬКО из уже
    типизированных AvrasyaDebtItem (см. reader/turkey_bot/avrasya/
    models.py), НИКОГДА из raw_data напрямую (см. модуль docstring про тот
    же принцип у GIB). НИКОГДА не показывает ExitDate/ExitStation/
    DebtorContactFullName/UniqueId/сырой JSON — AvrasyaDebtItem их вообще
    не несёt (не только "не показаны", см. models.py). "Начисленные
    штрафы" — строка показывается, ТОЛЬКО когда суммарный штраф > 0 (см.
    задачу: "when explicitly supplied") — тот же принцип "не показывать
    поле вовсе, когда оно отсутствует/пусто", что и у GIB
    _format_fine_block. Подписи "Стоимость проездов"/"Начисленные штрафы"
    (см. design report: "Improve Avrasya result terminology" — те же
    термины, что и в ℹ️ Справка -> 📖 Термины, см. HELP_TERMS_TEXT) —
    ТОЛЬКО текст меток изменился, расчёты (_format_try_amount/суммы)
    остались прежними."""
    total_principal = sum((item.principal_amount for item in debt_items), Decimal(0))
    total_penalty = sum(
        (item.penalty_amount for item in debt_items if item.penalty_amount is not None),
        Decimal(0),
    )
    total_payable = sum((item.total_amount for item in debt_items), Decimal(0))

    lines = [
        f"⚠️ {plate}: найдены неоплаченные проезды по Avrasya Tüneli.",
        "",
        f"Проездов: {len(debt_items)}",
        f"Стоимость проездов: {_format_try_amount(total_principal)}",
    ]
    if total_penalty > 0:
        lines.append(f"Начисленные штрафы: {_format_try_amount(total_penalty)}")
    lines.append(f"Итого к оплате: {_format_try_amount(total_payable)}")
    return "\n".join(lines)


# Эмодзи по operator_key (см. design report примера вывода: "🚧 KGM"/
# "🚇 Avrasya Tüneli") — для остальных 8 приватных операторов один общий
# 🛣 (см. задачу: конкретный emoji для них не был указан отдельно).
_KGM_OPERATOR_EMOJI = {"kgm": "🚧", "avrasya": "🚇"}
_KGM_DEFAULT_OPERATOR_EMOJI = "🛣"


def _kgm_operator_emoji(operator_key: str) -> str:
    return _KGM_OPERATOR_EMOJI.get(operator_key, _KGM_DEFAULT_OPERATOR_EMOJI)


def _format_kgm_item_block(item) -> str:
    """Одна запись ОДНОГО оператора (см. design report примера вывода) —
    entry_station/exit_station/penalty_free_deadline пропускаются, если
    их нет вовсе (см. reader/turkey_bot/kgm/models.py::KgmDebtItem — None
    означает "буквально пусто на сайте", не ошибку разбора)."""
    lines = [item.date_time.strftime("%d.%m.%Y %H:%M")]
    if item.entry_station and item.exit_station:
        lines.append(f"{item.entry_station} → {item.exit_station}")
    elif item.exit_station:
        lines.append(item.exit_station)
    elif item.entry_station:
        lines.append(item.entry_station)
    lines.append(f"Стоимость: {_format_try_amount(item.base_toll)}")
    lines.append(f"К оплате: {_format_try_amount(item.payable_amount)}")
    if item.penalty_free_deadline is not None:
        lines.append(f"Без штрафа до: {item.penalty_free_deadline.strftime('%d.%m.%Y')}")
    return "\n".join(lines)


def _format_kgm_operator_block(operator: KgmOperatorResult) -> str:
    header = f"{_kgm_operator_emoji(operator.operator_key)} {operator.operator_name}"
    item_blocks = [_format_kgm_item_block(item) for item in operator.items]
    return header + "\n" + "\n\n".join(item_blocks)


def format_kgm_has_debt_messages(
    plate: str, operators: tuple[KgmOperatorResult, ...], *,
    kgm_total: Decimal, yid_total: Decimal, grand_total: Decimal,
) -> list[str]:
    """См. design report примера вывода — строит текст ТОЛЬКО из уже
    типизированных KgmOperatorResult/KgmDebtItem (см.
    reader/turkey_bot/kgm/models.py), НИКОГДА из сырого HTML напрямую
    (тот же принцип, что и у GIB/Avrasya, см. модуль docstring). Пустые
    (без задолженности) операторы сюда вообще не попадают (см.
    reader/turkey_bot/kgm/parser.py — outcome.operators уже содержит
    ТОЛЬКО операторов с реальной задолженностью, "Не показывать пустые
    operator sections"). Возвращает СПИСОК готовых Telegram-сообщений
    (см. format_has_debt_messages выше — тот же _split_into_telegram_
    messages, KGM может агрегировать записи сразу нескольких операторов,
    потенциально больше, чем у одного GIB/Avrasya)."""
    blocks = [f"🛣 {plate}: платные дороги Турции — найдена задолженность."]
    blocks.extend(_format_kgm_operator_block(operator) for operator in operators)

    footer_lines = [
        f"Итого KGM: {_format_try_amount(kgm_total)}",
        f"Итого YİD: {_format_try_amount(yid_total)}",
        f"Всего: {_format_try_amount(grand_total)}",
    ]
    blocks.append("\n".join(footer_lines))

    return _split_into_telegram_messages(blocks)


HAS_DEBT_NO_PARSED_FINES_TEXT_TEMPLATE = (
    "⚠️ {plate}: по данным GIB, задолженность НАЙДЕНА, но бот не смог "
    "разобрать ни одной записи. За подробностями обратитесь на "
    "официальный сайт GIB (dijital.gib.gov.tr)."
)


def _keycap_number(n: int) -> str:
    return "".join(_KEYCAP_DIGITS[digit] for digit in str(n))


def _format_amount(amount: Decimal) -> str:
    return f"{amount.quantize(Decimal('0.01'))} TRY"


def _format_date_ru(value) -> str:
    return value.strftime("%d.%m.%Y")


def _format_fine_block(index: int, fine: GibFineRecord, *, show_authority: bool) -> str:
    """Ни одна строка не выводится, если соответствующее поле
    отсутствует/не распознано (см. задачу: "do not show a field at all
    when it is absent/empty rather than printing None, null, —, etc.")."""
    header = f"{_keycap_number(index)} Штраф"
    if fine.protocol_no:
        header += f" № {fine.protocol_no}"
    lines = [header]

    if fine.amount is not None:
        lines.append(f"💰 Сумма: {_format_amount(fine.amount)}")

    # Структурные поля (см. reader/turkey_bot/gib/fine_parser.py) - ЕСЛИ
    # хотя бы одно из двух распарсено, показываем их отдельно (с переводом
    # на русский, если доступен, см. `_ru or original` fallback ниже) и
    # НЕ дублируем сырой KK_ACIKLAMA целиком (см. задачу: "do not display
    # the raw combined KK_ACIKLAMA when structured fields were parsed
    # successfully"). Иначе - безопасный fallback на исходное поведение
    # (сырое описание целиком), см. задачу: "If structured parsing fails,
    # fall back gracefully to: 📍 Нарушение: <original KK_ACIKLAMA>".
    if fine.location is not None or fine.violation_description is not None:
        if fine.location:
            lines.append(f"📍 Место: {fine.location_ru or fine.location}")
        if fine.violation_description:
            lines.append(
                f"📝 Нарушение: {fine.violation_description_ru or fine.violation_description}"
            )
        if fine.law_article:
            lines.append(f"📜 Статья: {fine.law_article}")
    elif fine.description:
        lines.append(f"📍 Нарушение: {fine.description}")

    if fine.violation_date is not None:
        lines.append(f"📅 Дата нарушения: {_format_date_ru(fine.violation_date)}")
    if show_authority and fine.authority:
        lines.append(f"🏛 Орган: {fine.authority}")
    if fine.late_fee is not None and fine.late_fee > 0:
        lines.append(f"⚠️ Пеня: {_format_amount(fine.late_fee)}")
    if fine.discount is not None and fine.discount > 0:
        lines.append(f"🏷 Скидка: -{_format_amount(fine.discount)}")

    return "\n".join(lines)


def _split_into_telegram_messages(
    blocks: list[str], *, limit: int = _TELEGRAM_MESSAGE_LIMIT,
) -> list[str]:
    """Пакует блоки (уже готовые, атомарные куски текста) в минимальное
    число сообщений, каждое не длиннее limit, НИКОГДА не разрывая один
    блок между двумя сообщениями (см. задачу: "preserve fine boundaries
    when splitting") — если единственный блок сам по себе длиннее limit
    (на практике не наблюдалось — реальные описания заметно короче),
    он становится отдельным, единственным пере-лимитным сообщением, а не
    обрезается молча (см. задачу: "do not silently truncate fines")."""
    messages: list[str] = []
    current: list[str] = []
    current_len = 0

    for block in blocks:
        addition = len(block) if not current else len(block) + 2  # +2 = "\n\n"
        if current and current_len + addition > limit:
            messages.append("\n\n".join(current))
            current = []
            current_len = 0
            addition = len(block)
        current.append(block)
        current_len += addition

    if current:
        messages.append("\n\n".join(current))

    return messages


def format_has_debt_messages(plate: str, fines: tuple[GibFineRecord, ...]) -> list[str]:
    """Заменяет старую заглушку-плейсхолдер (см. задачу) реальным,
    структурированным результатом — построено ТОЛЬКО из GibFineRecord
    (см. reader/turkey_bot/gib/fine_parser.py), никогда из raw_data
    напрямую (см. модуль docstring). Возвращает СПИСОК готовых
    Telegram-сообщений (см. _split_into_telegram_messages) — вызывающий
    код (conversation.py) отправляет messages[0] как основной ответ и
    остальные как дополнительные сообщения (см. BotReply.extra_texts)."""
    if not fines:
        # Защитный случай: has_debt без единой распарсенной записи не
        # должен происходить в норме (см. reader/turkey_bot/gib/parser.py),
        # но лучше безопасная заглушка, чем пустое/сломанное сообщение.
        return [HAS_DEBT_NO_PARSED_FINES_TEXT_TEMPLATE.format(plate=plate)]

    authorities = {fine.authority for fine in fines if fine.authority}
    shared_authority = next(iter(authorities)) if len(authorities) == 1 else None
    show_per_fine_authority = shared_authority is None

    blocks = [f"⚠️ {plate}: найдены штрафы — {len(fines)}"]

    total = Decimal(0)
    for index, fine in enumerate(fines, start=1):
        blocks.append(_format_fine_block(index, fine, show_authority=show_per_fine_authority))
        if fine.amount is not None:
            total += fine.amount
        if fine.late_fee is not None:
            total += fine.late_fee
        if fine.discount is not None:
            total -= fine.discount

    footer_lines = []
    if shared_authority:
        footer_lines.append(f"🏛 Орган: {shared_authority}")
    footer_lines.append(f"💰 Общая задолженность: {_format_amount(total)}")
    blocks.append("\n".join(footer_lines))

    return _split_into_telegram_messages(blocks)


def format_generated_at(moment: datetime, *, tz: ZoneInfo) -> str:
    """«🕒 Сформировано: dd.mm в HH:MM» под заголовком отчёта статистики —
    по ней менеджер отличает отчёт до проверки от отчёта после неё (тот же
    текст, что и у Georgia-бота)."""
    local = moment.astimezone(tz)
    return f"🕒 Сформировано: {local:%d.%m} в {local:%H:%M}"


def format_statistics_header(
    stats: TurkeyStatistics, *, generated_at: datetime | None = None, tz: ZoneInfo | None = None,
) -> str:
    """"👥 Пользователи" — верхняя часть "📊 Статистика", ПЕРЕД debt-блоком
    (см. format_debt_summary_block/format_statistics_footer ниже) —
    вынесена отдельно, чтобы ConversationController мог переиспользовать
    ТОЛЬКО debt-блок в результате "🔄 Проверить авто с задолженностью" (см.
    задачу "manager Statistics / refresh для обоих ботов" п.7 — там НЕ
    нужны 👥 Пользователи/🔎 Проверки, только сам факт проверки + актуальный
    debt-блок). generated_at — строка «🕒 Сформировано» под заголовком."""
    lines = [STATISTICS_LABEL]
    if generated_at is not None and tz is not None:
        lines.append(format_generated_at(generated_at, tz=tz))
    return "\n".join([
        *lines,
        "",
        "👥 Пользователи",
        f"Всего: {stats.total_users}",
        f"Новых сегодня: {stats.new_users_today}",
        f"Новых за 7 дней: {stats.new_users_7d}",
        f"Новых за 30 дней: {stats.new_users_30d}",
    ])


def format_debt_summary_block(
    *, debt_car_count: int, debt_total_amount: Decimal,
    confirmed_amount: Decimal | None = None, last_known_amount: Decimal = Decimal(0),
    no_data_car_count: int = 0,
) -> str:
    """"🚨 Задолженность по последней проверке" (debt_car_count/
    debt_total_amount — см. TurkeyStatisticsService.get_debt_rows():
    последние УСПЕШНЫЕ результаты GİB и KGM по номеру). Переиспользуется И
    обычным 📊 Статистика, И результатом "🔄 Проверить авто с
    задолженностью" (см. ConversationController._build_debt_section) —
    один и тот же блок в обоих местах. БЕЗ "≥"-пометки PARTIAL (см. задачу
    "manager Statistics / refresh для обоих ботов").

    См. задачу "Turkey debt list: последний успешный результат отдельно по
    каждому провайдеру и госномеру" — когда часть суммы известна только по
    более ранней проверке (last_known_amount > 0, провайдер не ответил),
    сумма делится на подтверждённую последними проверками и последнюю
    известную — последняя известная НИКОГДА не выдаётся за подтверждённую
    сегодня. confirmed_amount по умолчанию = debt_total_amount -
    last_known_amount (тождество по построению: NO_DATA-провайдеры в сумму
    не входят). no_data_car_count > 0 — отдельная строка про машины без
    достоверных данных (см. TurkeyStatisticsService.
    count_plates_without_reliable_data). Без этих аргументов блок — ровно
    прежние три строки."""
    lines = [
        "🚨 Задолженность по последней проверке",
        f"Автомобилей: {debt_car_count}",
        f"Общая сумма: {_format_try_amount(debt_total_amount)}",
    ]
    if last_known_amount > 0:
        if confirmed_amount is None:
            confirmed_amount = debt_total_amount - last_known_amount
        lines.append(f"✅ Подтверждено последними проверками: {_format_try_amount(confirmed_amount)}")
        lines.append(f"⚠️ Последняя известная (провайдер не ответил): {_format_try_amount(last_known_amount)}")
    if no_data_car_count > 0:
        lines.append(f"❔ Нет достоверных данных GİB/KGM: {no_data_car_count} авто")
    return "\n".join(lines)


def format_statistics_footer(stats: TurkeyStatistics) -> str:
    """"🔎 Проверки"/подписки/ошибки провайдеров — НИЖНЯЯ часть "📊
    Статистика", ПОСЛЕ debt-блока — НЕ показывается в результате "🔄
    Проверить авто с задолженностью" (см. задачу п.7 — там только факт
    проверки + debt-блок, без остальной статистики)."""
    provider_names = {"gib": "GİB", "avrasya": "Avrasya", "kgm": "KGM"}
    lines = [
        "🔎 Проверки",
        f"Всего: {stats.total_checks}",
        f"Сегодня: {stats.checks_today}",
        f"За 7 дней: {stats.checks_7d}",
        f"За 30 дней: {stats.checks_30d}",
        f"Ручных: {stats.manual_checks}",
        f"По расписанию: {stats.scheduled_checks}",
        "",
        f"🔔 Активных подписок мониторинга: {stats.active_monitoring_subscriptions}",
        "",
        "Ошибки провайдеров:",
    ]
    for provider_key, count in stats.provider_error_counts.items():
        lines.append(f"  {provider_names.get(provider_key, provider_key)}: {count}")
    return "\n".join(lines)


def format_statistics(
    stats: TurkeyStatistics, *, debt_car_count: int, debt_total_amount: Decimal,
) -> str:
    """См. reader/turkey_bot/statistics_service.py::
    TurkeyStatisticsService — теперь на основе unified-check (все три
    провайдера одинаково, см. design report "Перестроить UX Turkey test
    bot" п.13), плюс мониторинг-метрики.

    Список username УБРАН целиком (см. задачу "доработать 📊 Статистика
    Turkey bot" п.1 — для просмотра конкретных пользователей есть
    "🚗 Мои авто"/"🔎 Поиск", агрегаты 👥 Пользователи остаются как были)."""
    return "\n\n".join([
        format_statistics_header(stats),
        format_debt_summary_block(debt_car_count=debt_car_count, debt_total_amount=debt_total_amount),
        format_statistics_footer(stats),
    ])


DEBT_OWNER_NOT_LINKED_LINE = "👤 Пользователь не привязан"
_DEBT_OWNER_NAME_MISSING_TEXT = "Имя не указано"
_DEBT_OWNER_USERNAME_MISSING_TEXT = "Логин не указан"


@dataclass(frozen=True)
class DebtOwner:
    """Один владелец машины в debt-списке 📊 Статистика (см. задачу
    "дополнить статистику штрафов информацией о пользователях", тот же
    принцип, что и reader/public_bot/texts.py::DebtOwner) — уже выбранные
    для показа значения: name — Telegram first_name + last_name (см.
    debt_owner_name), username — Telegram username как он есть (без "@"),
    НИКОГДА не собранный из имени. None — значение неизвестно
    (format_debt_row покажет "Имя не указано"/"Логин не указан")."""

    name: str | None
    username: str | None


def debt_owner_name(first_name: str | None, last_name: str | None) -> str | None:
    """Имя для DebtOwner — Telegram first_name + last_name с тем же
    отсевом placeholder-мусора, что и у Search (см. _sanitize_name_part);
    None — показывать нечего."""
    return _full_name(first_name, last_name)


def _format_debt_owner_lines(owner: DebtOwner) -> list[str]:
    """Имя — произвольный пользовательский текст, поэтому обезвреживается
    для Telethon markdown; username показывается, только если это
    настоящий Telegram username (см. reader/telegram_markdown.py)."""
    username = safe_telegram_username(owner.username)
    name_text = escape_telethon_markdown(owner.name) if owner.name else _DEBT_OWNER_NAME_MISSING_TEXT
    username_text = f"@{username}" if username else _DEBT_OWNER_USERNAME_MISSING_TEXT
    return [f"👤 Пользователь: {name_text}", f"🔗 Telegram: {username_text}"]


def _russian_plural(count: int, one: str, few: str, many: str) -> str:
    """Форма существительного после числа: 1, 21, 101 -> one ("штраф");
    2–4, 22–24 -> few ("штрафа"); 0, 5–20, 25–30, 111–114 -> many ("штрафов").
    Тот же алгоритм, что и в reader/public_bot/texts.py (боты не
    импортируют друг друга)."""
    last_two = abs(count) % 100
    last = last_two % 10
    if last == 1 and last_two != 11:
        return one
    if 2 <= last <= 4 and not 12 <= last_two <= 14:
        return few
    return many


# Как называть записи долга провайдера рядом с числом (см. format_debt_row):
# у GİB — штрафы, у KGM — неоплаченные проезды (штраф за проезд начисляется
# только после срока «Без штрафа до», см. HELP_TERMS_TEXT), поэтому KGM
# штрафами не называется.
_DEBT_RECORD_FORMS = {
    "gib": ("штраф", "штрафа", "штрафов"),
    "kgm": ("неоплаченный проезд", "неоплаченных проезда", "неоплаченных проездов"),
}
_DEBT_RECORD_FALLBACK_FORMS = ("запись", "записи", "записей")


def _format_debt_record_counts(provider_states: tuple[TurkeyProviderDebtState, ...]) -> str | None:
    """"3 штрафа GİB, 4 неоплаченных проезда KGM" — записи долга за суммой
    строки, по провайдерам, чья сумма в неё вошла (amount > 0): записи
    провайдера без суммы (например, штрафы GİB, у которых сумма не
    разобралась) за суммой строки не стоят и не считаются. None — число
    ненадёжно: ни у одного провайдера нет суммы или у провайдера с суммой
    нет числа записей."""
    with_amount = [state for state in provider_states if state.amount > 0]
    if not with_amount or any(state.debt_count <= 0 for state in with_amount):
        return None
    parts = []
    for state in with_amount:
        forms = _DEBT_RECORD_FORMS.get(state.provider, _DEBT_RECORD_FALLBACK_FORMS)
        name = _DEBT_PROVIDER_DISPLAY.get(state.provider, state.provider)
        parts.append(f"{state.debt_count} {_russian_plural(state.debt_count, *forms)} {name}")
    return ", ".join(parts)


def format_debt_row(
    *, car_number: str, owners: list[DebtOwner], total_amount: Decimal,
    provider_states: tuple[TurkeyProviderDebtState, ...] = (),
) -> str:
    """Блок одной машины debt-списка (см. задачу "дополнить статистику
    штрафов информацией о пользователях"):
        🚗 Госномер: <номер>
        🔴 Неоплаченные записи: <сумма> ₺ — <N штрафов GİB>, <M неоплаченных проездов KGM>
        👤 Пользователь: <имя>
        🔗 Telegram: @<username>
    БЕЗ даты/checked_at/"сегодня"/"вчера"/"N дней назад" и БЕЗ "≥"/"·
    частично" (см. задачу "manager Statistics / refresh для обоих ботов"
    п.1). total_amount — уже готовая сумма (см. TurkeyDebtCarGroup), НЕ
    пересчитывается здесь. owners — см. задачу "Turkey manager debt
    statistics aggregation": один физический car_number может
    принадлежать нескольким владельцам — пара 👤/🔗 на каждого, сумма
    печатается РОВНО один раз. Пустой owners -> "👤 Пользователь не
    привязан".

    provider_states — см. задачу "Turkey debt list: последний успешный
    результат отдельно по каждому провайдеру и госномеру": если ВСЕ
    провайдеры CURRENT (или состояния не переданы), строка суммы — без
    дат. Иначе сумма помечается "⚠️" (подтверждена не полностью), и сразу
    под ней по одной строке на GİB и KGM — что подтверждено последней
    проверкой, что известно только по более ранней успешной проверке (с
    её датой и датой неответа), по какому провайдеру достоверных данных
    нет.

    После суммы — сколько за ней записей, отдельно по провайдерам
    (_format_debt_record_counts): debt_count тех же состояний GİB и KGM, из
    которых сложена сумма (см. TurkeyProviderDebtState; Avrasya не
    прибавляется — её долг уже внутри KGM, как и в сумме). GİB — штрафы,
    KGM — неоплаченные проезды. Считаются только провайдеры, чья сумма вошла
    в строку; число показывается, только если оно есть у каждого из них;
    иначе — только сумма, число не выдумывается. Строки "оплачено" у Turkey
    нет: источники не сообщают об оплате."""
    debt_text = _format_try_amount(total_amount)
    record_counts = _format_debt_record_counts(provider_states)
    if record_counts:
        debt_text = f"{debt_text} — {record_counts}"
    lines = [f"🚗 Госномер: {format_plate_for_telegram(car_number)}"]
    if all(state.freshness == TurkeyProviderFreshness.CURRENT for state in provider_states):
        lines.append(f"🔴 Неоплаченные записи: {debt_text}")
    else:
        lines.append(f"🔴 Неоплаченные записи: ⚠️ {debt_text}")
        lines.extend(f"   {_format_debt_provider_state(state)}" for state in provider_states)
    if not owners:
        lines.append(DEBT_OWNER_NOT_LINKED_LINE)
    for owner in owners:
        lines.extend(_format_debt_owner_lines(owner))
    return "\n".join(lines)


_DEBT_PROVIDER_DISPLAY = {"gib": "GİB", "avrasya": "Avrasya", "kgm": "KGM"}


def _format_debt_date(moment: datetime) -> str:
    return moment.astimezone(_DISPLAY_TZ).strftime("%d.%m.%Y")


def _format_debt_provider_state(state: TurkeyProviderDebtState) -> str:
    """Одна строка-пояснение под строкой задолженности (см. format_debt_row):
    ✅ — подтверждено последней проверкой провайдера, ⚠️ — последняя
    известная сумма (последняя попытка — ошибка), ❔ — достоверных данных
    нет. Последняя попытка, ответившая частично (см.
    reader/turkey_bot/unified/models.py::partial_error_type), сумму не
    меняет — показывается только, какие секции не проверены."""
    name = _DEBT_PROVIDER_DISPLAY.get(state.provider, state.provider)
    amount_text = _format_try_amount(state.amount) if state.amount > 0 else "без долга"
    unchecked = unchecked_sections_from_error_type(state.last_attempt_error_type)
    if state.last_attempt_at is None:
        attempt_text = "не проверялся"
    elif unchecked:
        attempt_text = (
            f"{_format_debt_date(state.last_attempt_at)} проверено частично, "
            f"не проверено: {_unchecked_sections_display(unchecked)}"
        )
    else:
        attempt_text = f"не ответил {_format_debt_date(state.last_attempt_at)}"
    if state.freshness == TurkeyProviderFreshness.CURRENT:
        return f"✅ {name}: {amount_text} — проверка {_format_debt_date(state.last_success_at)}"
    if state.freshness == TurkeyProviderFreshness.STALE:
        return (
            f"⚠️ {name}: {amount_text} — последняя известная "
            f"(успешная проверка {_format_debt_date(state.last_success_at)}), {attempt_text}"
        )
    return f"❔ {name}: нет достоверных данных ({attempt_text})"


def format_debt_list_page(rows: list[str], *, page: int, total_pages: int) -> str:
    """Одна страница списка автомобилей с задолженностью (см.
    reader/turkey_bot/debt_report.py — страницы режутся по числу машин и
    длине, блок машины никогда не разрывается). Блоки многострочные —
    между ними пустая строка. БЕЗ отдельного заголовка: строки идут сразу
    после сводки задолженности. «Страница N из M» — только когда страниц
    больше одной (тот же текст, что у 🔎 Поиск и у Georgia-бота)."""
    parts = ["\n\n".join(rows)]
    if total_pages > 1:
        parts.append(format_search_pagination_footer(page=page, total_pages=total_pages))
    return "\n\n".join(parts)


# Ответ на листание отчёта статистики, которого бот уже не помнит (после
# перезапуска бота или когда отчёт вытеснен более новыми): сообщение не
# меняется — его данные остаются такими, какими были при формировании.
DEBT_REPORT_EXPIRED_TEXT = (
    "Этот отчёт больше нельзя листать — его данные остаются как есть. "
    "Откройте «📊 Статистика» заново."
)


# ---- "🔄 Проверить авто с задолженностью" (см. задачу "manual Turkey
# debt refresh") — trusted-manager-only, см. reader/turkey_bot/
# debt_refresh_service.py ----

DEBT_REFRESH_BUTTON_LABEL = "🔄 Проверить авто с задолженностью"
DEBT_REFRESH_NONE_TEXT = "✅ Автомобилей с задолженностью нет."
DEBT_REFRESH_IN_PROGRESS_TEXT = "⚠️ Проверка автомобилей уже выполняется."
DEBT_REFRESH_CANCELLED_TEXT = "Отменено."
# Подтверждение после нажатия «✅ Проверить N авто» — без кнопок (повторное
# нажатие не запускает вторую проверку). Нейтрально: если проверку уже
# запустил другой менеджер, этот ответ — «уже выполняется», а не итог.
DEBT_REFRESH_STARTED_TEXT = "⏳ Запускаю проверку автомобилей…"
# Суточная очередь GİB (см. reader/turkey_bot/gib/daily_queue.py): массовое
# обновление GİB не запрашивает.
DEBT_REFRESH_GIB_NOT_REQUESTED_LINE = (
    "ℹ️ GİB не запрашивался: суммы GİB — по последней успешной плановой проверке."
)


def format_debt_refresh_prompt(car_count: int) -> str:
    return f"🔄 Будет проверено автомобилей: {car_count}"


def debt_refresh_confirm_button_label(car_count: int) -> str:
    return f"✅ Проверить {car_count} авто"


def format_debt_refresh_summary(
    outcome: TurkeyRefreshOutcome, *, generated_at: datetime | None = None, tz: ZoneInfo | None = None,
) -> str:
    """См. задачу "manager Statistics / refresh для обоих ботов" п.7 —
    БЕЗ "Задолженность погашена"/"Задолженность осталась"/Было-Стало-
    аналитики: только факт проверки, актуальный список — заново
    построенный "🚨 Задолженность по последней проверке" блок (см.
    ConversationController._build_debt_section), склеиваемый вызывающим
    кодом ПОСЛЕ этого текста, а не здесь (тот же принцип, что и у Georgia,
    см. reader/public_bot/texts.py::format_debt_refresh_summary — единый
    формат результата для обеих стран).

    См. задачу "Turkey debt-refresh counter/UI fix" — считает по UNIQUE
    physical plate (outcome.successful_plates/partial_plates/error_plates),
    а НЕ по owner-row (outcome.checked/failed, которые остаются owner-row
    семантикой для persistence-слоя/других тестов, см. TurkeyRefreshOutcome
    docstring). При нулевых partial/error ⚠️/❌ строки не показываются
    вовсе (ранее "⚠️ Не удалось проверить: 0" показывалось всегда — см.
    задачу). PARTIAL и ERROR остаются различимы: PARTIAL — "⚠️ Проверено
    частично" (часть провайдеров успешна), ERROR — "❌ Не удалось
    проверить" (полный провал), один не подменяет другой. У частично
    проверенных номеров в скобках — какие провайдеры не ответили (см.
    TurkeyRefreshOutcome.partial_failed_providers). generated_at — строка
    «🕒 Сформировано» под заголовком (итог — новый отчёт статистики)."""
    lines = ["🔄 Проверка завершена"]
    if generated_at is not None and tz is not None:
        lines.append(format_generated_at(generated_at, tz=tz))
    lines.append("")
    gib_note = [DEBT_REFRESH_GIB_NOT_REQUESTED_LINE] if outcome.gib_not_requested else []

    if outcome.partial_plates == 0 and outcome.error_plates == 0:
        lines.append(f"✅ Проверено: {outcome.successful_plates}")
        return "\n".join(lines + gib_note)

    lines.append(f"✅ Проверено полностью: {outcome.successful_plates}")
    if outcome.partial_plates:
        lines.append(f"⚠️ Проверено частично: {outcome.partial_plates}")
    if outcome.error_plates:
        lines.append(f"❌ Не удалось проверить: {outcome.error_plates}")

    detail_lines = []
    if outcome.partial_car_numbers:
        detail_lines.append("Частично: " + _join_capped_plates(_format_partial_plates(outcome)))
    if outcome.error_car_numbers:
        detail_lines.append(
            "Не удалось проверить: "
            + _join_capped_plates([format_plate_for_telegram(p) for p in outcome.error_car_numbers])
        )
    if detail_lines:
        lines.append("")
        lines.extend(detail_lines)

    return "\n".join(lines + gib_note)


# Итог проверки — заголовок нового отчёта статистики (см.
# reader/turkey_bot/debt_report.py): при сбое провайдера у многих машин
# полный список номеров не дал бы странице уместиться в одно сообщение.
# Как у Georgia-бота — не больше стольких номеров в списке, дальше «и ещё N»
# (число частично/не проверенных машин всегда показано строкой выше).
_DEBT_REFRESH_PLATES_SHOWN = 20


def _join_capped_plates(items: list[str]) -> str:
    shown = items[:_DEBT_REFRESH_PLATES_SHOWN]
    hidden_count = len(items) - len(shown)
    return ", ".join(shown) + (f" и ещё {hidden_count}" if hidden_count else "")


def _format_partial_plates(outcome: TurkeyRefreshOutcome) -> list[str]:
    """"PLATE (KGM — последняя успешная проверка DD.MM.YYYY)" для каждого
    частично проверенного номера (см. задачу: при частичной проверке
    показывать, какой провайдер не ответил, и дату его последней успешной
    проверки — в том числе для номера, который после refresh из списка
    выпал); "успешных проверок не было" — провайдер не отвечал никогда.
    partial_failed_providers/partial_last_success_at могут отсутствовать
    (outcome, собранный без них) — тогда, как раньше, "PLATE (KGM)" или
    только номер."""
    count = len(outcome.partial_car_numbers)
    failed_by_index = (
        outcome.partial_failed_providers if len(outcome.partial_failed_providers) == count else ((),) * count
    )
    dates_by_index = (
        outcome.partial_last_success_at if len(outcome.partial_last_success_at) == count else (None,) * count
    )
    formatted = []
    for plate, failed_providers, dates in zip(outcome.partial_car_numbers, failed_by_index, dates_by_index):
        text = format_plate_for_telegram(plate)
        if failed_providers and dates is not None and len(dates) == len(failed_providers):
            text += " (" + "; ".join(
                f"{_DEBT_PROVIDER_DISPLAY.get(provider, provider)} — "
                + (f"последняя успешная проверка {_format_debt_date(moment)}" if moment else "успешных проверок не было")
                for provider, moment in zip(failed_providers, dates)
            ) + ")"
        elif failed_providers:
            text += " (" + ", ".join(_DEBT_PROVIDER_DISPLAY.get(p, p) for p in failed_providers) + ")"
        formatted.append(text)
    return formatted


# ---- Результат проверки (задача 28.12.2026 «понятный результат
# проверки»): главный экран — три категории (штрафы, Евразийский тоннель,
# платные дороги и мосты), итог к оплате и время проверки; построчная
# детализация и технические пояснения — экран «📋 Подробнее». Раскладка по
# категориям и итог — reader/turkey_bot/unified/categories.py: тоннель —
# раздел Avrasya внутри ответа KGM, дороги — остальные разделы KGM, поэтому
# долг тоннеля никогда не задваивается; выключенная прямая проверка Avrasya
# не показывается вовсе. Не ответивший источник — «⚠️ не удалось
# проверить», никогда не 0 ₺. ----

# Названия разделов KGM в сводке «🔄 Проверить авто с задолженностью»
# (manager, см. _format_partial_plates) — секция самого KGM подписана полным
# названием: «не проверено: KGM» читалось бы как «не проверен весь KGM».
_UNCHECKED_SECTION_NAMES = {**OPERATOR_DISPLAY_NAMES, "kgm": "Karayolları Genel Müdürlüğü"}


def _unchecked_sections_display(keys: tuple[str, ...]) -> str:
    return ", ".join(_UNCHECKED_SECTION_NAMES.get(key, key) for key in keys)


# Понятная причина ошибки провайдера по error_type (см. reader/turkey_bot/
# unified/check_service.py) — только в «📋 Подробнее». Сам error_type —
# технический код с «_»: в текст он не попадает никогда (Telethon markdown
# прочитал бы «_» как разметку). Неизвестный error_type (и None) — без
# причины.
_PROVIDER_ERROR_REASONS = {
    "transport_error": "сайт не отвечает",
    "captcha_unavailable": "сайт не пропустил автоматическую проверку",
    "captcha_rejected": "сайт не пропустил автоматическую проверку",
    "unexpected": "сайт вернул ответ, который не удалось разобрать",
    "internal_error": "сбой при обработке ответа",
    "rate_limited": "сайт временно ограничил число проверок",
}
# Только GİB (суточная очередь, см. reader/turkey_bot/gib/daily_queue.py).
_GIB_ERROR_REASONS = {
    "daily_quota": "на сегодня исчерпан лимит проверок штрафов",
}


def _provider_error_reason(result: ProviderCheckResult) -> str | None:
    specific = _GIB_ERROR_REASONS if result.provider == "gib" else {}
    return specific.get(result.error_type) or _PROVIDER_ERROR_REASONS.get(result.error_type)


RESULT_CATEGORY_LABELS = {
    CATEGORY_FINES: "👮 Штрафы ГИБДД Турции",
    CATEGORY_TUNNEL: "🚇 Евразийский тоннель",
    CATEGORY_ROADS: "🛣 Платные дороги и мосты",
}
RESULT_STATUS_NO_DEBT = "✅ Задолженностей не обнаружено"
RESULT_STATUS_HAS_DEBT = "🔴 Обнаружены задолженности"
RESULT_STATUS_INCOMPLETE = "⚠️ Проверка выполнена не полностью"
RESULT_STATUS_FAILED = "❌ Не удалось выполнить проверку"
CATEGORY_UNAVAILABLE_TEXT = "⚠️ не удалось проверить"
CATEGORY_NOT_CHECKED_TEXT = "не проверялись"
CATEGORY_NOT_CHECKED_TEXTS = {
    CATEGORY_FINES: "не проверялись",
    CATEGORY_TUNNEL: "не проверялся",
    CATEGORY_ROADS: "не проверялись",
}
CATEGORY_NO_DATA_TEXT = "нет данных"
CATEGORY_NO_DATA_MONITORING_OFF_TEXT = "нет данных · нужен мониторинг"
CATEGORY_WAITING_TEXT = "⏳ ждёт плановой проверки"
RESULT_INCOMPLETE_WARNING = "⚠️ Не все источники ответили — итог может быть неполным."
RESULT_FINES_NO_DATA_WARNING = "⚠️ Данных о штрафах пока нет — итог может быть неполным."
RESULT_NOT_ALL_CHECKED_WARNING = "⚠️ Проверено не всё — итог может быть неполным."
UNCHECKED_IS_NOT_NO_DEBT_LINE = "⚠️ «Не удалось проверить» не означает, что задолженности нет."
LAST_KNOWN_NOTE_LINE = (
    "ℹ️ Данные прошлой проверки показаны с датой: сейчас они не подтверждены и в итог не входят."
)
TUNNEL_SOURCE_NOTE = (
    "ℹ️ Долг за Евразийский тоннель берётся из общей системы платных дорог Турции (KGM): "
    "в итог он входит один раз."
)
TUNNEL_SOURCES_DIFFER_NOTE = (
    "⚠️ Сайт Евразийского тоннеля показывает другую сумму — {amount}. В итог входит сумма из "
    "системы платных дорог (KGM)."
)
DETAILS_HEADER = "📋 Подробнее"

# Название раздела KGM в «Подробнее» (дороги — по операторам). Строки,
# сохранённые до 28.12.2026, оператора не знают — они идут последними, под
# общим заголовком.
_ROAD_OPERATOR_TITLES = {**OPERATOR_DISPLAY_NAMES, "kgm": "Государственные дороги и мосты (KGM)"}
_ROAD_UNKNOWN_OPERATOR_TITLE = "Другие проезды"
_TUNNEL_DIRECTIONS = {"ASYA": "в Азию", "AVRUPA": "в Европу"}
_AVRASYA_FILE_TYPES = {
    "COLLECTION_FILE": "Неоплаченный проезд",
    "EARLY_COLLECTION_FILE": "Проезд, срок оплаты ещё не истёк",
}


def _format_saved_moment(moment: datetime) -> str:
    return moment.astimezone(_DISPLAY_TZ).strftime("%d.%m.%Y %H:%M")


def _format_saved_date(moment: datetime) -> str:
    return moment.astimezone(_DISPLAY_TZ).strftime("%d.%m.%Y")


def _format_next_pass(next_pass: datetime) -> str:
    """Ближайший плановый проход (21:00 Europe/Istanbul, см.
    reader/turkey_bot/monitoring/scheduler_job.py::next_monitoring_slot)."""
    return f"{_format_saved_moment(next_pass)} (по времени Турции)"


def _format_short_date(moment: datetime, *, checked_at: datetime) -> str:
    """«20.12» — год только если он не совпадает с годом этой проверки."""
    local, now = moment.astimezone(_DISPLAY_TZ), checked_at.astimezone(_DISPLAY_TZ)
    return local.strftime("%d.%m") if local.year == now.year else local.strftime("%d.%m.%Y")


def _format_as_of(moment: datetime, *, checked_at: datetime) -> str:
    """«данные на 21:10» — время сохранённой проверки; дата — только если
    она не совпадает с датой этой проверки (Europe/Istanbul)."""
    local, now = moment.astimezone(_DISPLAY_TZ), checked_at.astimezone(_DISPLAY_TZ)
    if local.date() == now.date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m %H:%M") if local.year == now.year else local.strftime("%d.%m.%Y %H:%M")


def _gib_shown_from_saved(result: UnifiedCheckResult, gib_not_requested: bool) -> bool:
    """Штрафы — по сохранённому результату: GİB в этой проверке не
    запрашивался (строки нет или «не запрашивался» вне плановой очереди)."""
    gib = result.provider_result("gib")
    return gib_not_requested and (gib is None or gib.error_type == GIB_NOT_REQUESTED_ERROR_TYPE)


def _result_view(
    result: UnifiedCheckResult, *, gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> ResultView:
    from_saved = _gib_shown_from_saved(result, gib_not_requested)
    return build_result_view(
        result,
        saved_gib=saved_gib.result if from_saved and saved_gib is not None else None,
        saved_gib_at=saved_gib.result.checked_at if from_saved and saved_gib is not None else None,
        gib_not_requested=from_saved,
        last_known={provider: (saved.result, saved.result.checked_at) for provider, saved in (last_known or {}).items()},
    )


def unified_result_has_debt(
    result: UnifiedCheckResult, *, gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> bool:
    """Есть ли на экране результата задолженность — найденная сейчас,
    сохранённые штрафы или данные прошлой проверки не ответившего
    источника: кнопки оплаты и порядок кнопок под результатом."""
    view = _result_view(result, gib_not_requested=gib_not_requested, saved_gib=saved_gib, last_known=last_known)
    return view.has_debt or any(
        c.last_known_amount is not None and c.last_known_amount > 0 for c in view.categories
    )


def _result_status_line(view: ResultView) -> str:
    if view.has_debt:
        return RESULT_STATUS_HAS_DEBT
    if view.complete and view.covers_all:
        return RESULT_STATUS_NO_DEBT
    if view.any_answer:
        return RESULT_STATUS_INCOMPLETE
    return RESULT_STATUS_FAILED


def _category_value(category: Category, *, checked_at: datetime, gib_state: str | None = None) -> str:
    if category.state == CategoryState.OK:
        value = _format_try_amount(category.amount)
        if category.as_of is not None:
            value += f" · данные на {_format_as_of(category.as_of, checked_at=checked_at)}"
        return value
    if category.state == CategoryState.PARTIAL:
        found = f" · найдено {_format_try_amount(category.amount)}" if category.amount > 0 else ""
        return f"⚠️ проверены не все дороги{found}"
    if category.state == CategoryState.UNKNOWN:
        if category.last_known_amount is not None and category.last_known_at is not None:
            day = _format_short_date(category.last_known_at, checked_at=checked_at)
            if category.last_known_amount > 0:
                return f"{CATEGORY_UNAVAILABLE_TEXT} (на {day} — {_format_try_amount(category.last_known_amount)})"
            return f"{CATEGORY_UNAVAILABLE_TEXT} ({day} долга не было)"
        return CATEGORY_UNAVAILABLE_TEXT
    if category.state == CategoryState.NO_DATA:
        if gib_state == "on":
            return CATEGORY_WAITING_TEXT
        return CATEGORY_NO_DATA_MONITORING_OFF_TEXT if gib_state == "off" else CATEGORY_NO_DATA_TEXT
    return CATEGORY_NOT_CHECKED_TEXTS.get(category.key, CATEGORY_NOT_CHECKED_TEXT)


def _category_line(category: Category, *, checked_at: datetime, gib_state: str | None = None) -> str:
    value = _category_value(category, checked_at=checked_at, gib_state=gib_state)
    return f"{RESULT_CATEGORY_LABELS[category.key]} — {value}"


def _result_total_line(view: ResultView) -> str:
    if view.complete and view.covers_all:
        return f"💰 Итого к оплате — {_format_try_amount(view.total)}"
    if view.total > 0:
        return f"💰 Итого к оплате — не менее {_format_try_amount(view.total)}"
    return "💰 Итого к оплате — не определено"


def _result_warning_line(view: ResultView) -> str | None:
    if view.complete and view.covers_all:
        return None
    states = {c.state for c in view.categories}
    if states & {CategoryState.UNKNOWN, CategoryState.PARTIAL}:
        return RESULT_INCOMPLETE_WARNING
    if CategoryState.NO_DATA in states:
        return RESULT_FINES_NO_DATA_WARNING
    return RESULT_NOT_ALL_CHECKED_WARNING


def _result_footer(view: ResultView) -> str:
    moment = view.checked_at.astimezone(_DISPLAY_TZ)
    stamp = f"{moment:%d.%m.%Y} в {moment:%H:%M}"
    return f"🕐 Проверено {stamp}" if view.any_answer else f"🕐 Попытка проверки {stamp}"


def format_unified_check_result(
    result: UnifiedCheckResult, *, gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    gib_state: str | None = None, next_pass: datetime | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> str:
    """Главный экран результата: номер, статус, три категории, итог к
    оплате, предупреждение о неполном итоге (только когда он неполный) и
    время проверки. Построчная детализация и пояснения —
    format_unified_check_details («📋 Подробнее»).

    gib_not_requested/saved_gib — GİB в этой проверке не запрашивался
    (суточная очередь GİB, см. reader/turkey_bot/gib/daily_queue.py):
    штрафы — по последнему сохранённому успешному результату, с его временем
    («· данные на …»), и он входит в итог, как раньше; без него — «нет
    данных», итог неполный. gib_state ("on" | "off" | "anchor_off") —
    подпись, когда данных нет; next_pass — только в «Подробнее».

    last_known — {провайдер: последний успешный результат} для провайдеров,
    которые в ЭТОЙ проверке не ответили: сумма с датой рядом с «не удалось
    проверить»; в итог не входит никогда."""
    view = _result_view(result, gib_not_requested=gib_not_requested, saved_gib=saved_gib, last_known=last_known)
    lines = [f"🚗 {format_plate_for_telegram(result.plate)}", "", _result_status_line(view), ""]
    lines += [_category_line(c, checked_at=view.checked_at, gib_state=gib_state) for c in view.categories]
    lines += ["", _result_total_line(view)]
    warning = _result_warning_line(view)
    if warning:
        lines.append(warning)
    lines += ["", _result_footer(view)]
    return "\n".join(lines)


def format_unified_check_details(
    result: UnifiedCheckResult, *, gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    gib_state: str | None = None, next_pass: datetime | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> str:
    """«📋 Подробнее»: те же категории и итог, что на главном экране, с
    построчной детализацией — штрафы; проезды по тоннелю (дата, направление,
    стоимость, штраф, срок оплаты без штрафа — что есть на сайте); дороги по
    операторам — и пояснениями: откуда взяты штрафы, почему источник не
    проверен, какие разделы не ответили, данные прошлой проверки. Длинный
    текст отправка сама режет на несколько сообщений
    (handlers.py::_send_reply)."""
    from_saved = _gib_shown_from_saved(result, gib_not_requested)
    view = _result_view(result, gib_not_requested=gib_not_requested, saved_gib=saved_gib, last_known=last_known)
    blocks = [f"{DETAILS_HEADER}\n\n🚗 {format_plate_for_telegram(result.plate)}\n{_result_footer(view)}"]
    blocks += _category_details_blocks(
        view, result=result, from_saved=from_saved, saved_gib=saved_gib, gib_state=gib_state, next_pass=next_pass,
    )
    blocks.append(_total_with_warning(view))
    notes = _result_detail_notes(view)
    if notes:
        blocks.append("\n".join(notes))
    return "\n\n".join(blocks)


def format_unified_check_full(
    result: UnifiedCheckResult, *, gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    gib_state: str | None = None, next_pass: datetime | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> str:
    """Результат одним сообщением — там, где кнопки «📋 Подробнее» нет
    (MAX-бот, 🔎 Поиск менеджера): статус, категории с построчной
    детализацией и пояснениями, итог и время проверки — как главный экран
    и «Подробнее» вместе."""
    from_saved = _gib_shown_from_saved(result, gib_not_requested)
    view = _result_view(result, gib_not_requested=gib_not_requested, saved_gib=saved_gib, last_known=last_known)
    blocks = [f"🚗 {format_plate_for_telegram(result.plate)}\n\n{_result_status_line(view)}"]
    blocks += _category_details_blocks(
        view, result=result, from_saved=from_saved, saved_gib=saved_gib, gib_state=gib_state, next_pass=next_pass,
    )
    blocks += [_total_with_warning(view), _result_footer(view)]
    notes = _result_detail_notes(view)
    if notes:
        blocks.append("\n".join(notes))
    return "\n\n".join(blocks)


def _total_with_warning(view: ResultView) -> str:
    total = _result_total_line(view)
    warning = _result_warning_line(view)
    return f"{total}\n{warning}" if warning else total


def _category_details_blocks(
    view: ResultView, *, result: UnifiedCheckResult, from_saved: bool, saved_gib: ProviderResultAt | None,
    gib_state: str | None, next_pass: datetime | None,
) -> list[str]:
    return [
        _category_details_block(
            category, view=view, result=result, from_saved=from_saved, saved_gib=saved_gib,
            gib_state=gib_state, next_pass=next_pass,
        )
        for category in view.categories
    ]


def _category_details_block(
    category: Category, *, view: ResultView, result: UnifiedCheckResult, from_saved: bool,
    saved_gib: ProviderResultAt | None, gib_state: str | None, next_pass: datetime | None,
) -> str:
    lines = [_category_line(category, checked_at=view.checked_at, gib_state=gib_state)]
    if category.state == CategoryState.UNKNOWN:
        reason = _category_failure_reason(category, result)
        if reason:
            lines.append(f"Причина: {reason}.")
        if category.last_known_amount is not None and category.last_known_at is not None:
            lines.append(
                f"Прошлая успешная проверка — {_format_saved_moment(category.last_known_at)}: "
                f"{_format_try_amount(category.last_known_amount)}."
            )
    if category.state == CategoryState.PARTIAL and category.unchecked_operators:
        lines.append(f"Не ответили: {_road_operators_display(category.unchecked_operators)}.")
    if category.key == CATEGORY_FINES and from_saved:
        lines.append(_format_saved_gib_note(saved_gib, gib_state=gib_state, next_pass=next_pass))
    if category.from_direct_source:
        lines.append("Данные — с сайта Евразийского тоннеля.")
    items = _category_item_blocks(category.key, category.items, direct=category.from_direct_source)
    if not items and category.last_known_items and category.last_known_at is not None:
        items = _category_item_blocks(category.key, category.last_known_items, direct=False)
        if items:
            lines.append(f"Задолженности по прошлой проверке ({_format_saved_date(category.last_known_at)}):")
    if items:
        lines.append("")
        lines.append("\n\n".join(items))
    return "\n".join(lines)


def _road_operators_display(keys: tuple[str, ...]) -> str:
    return ", ".join(_ROAD_OPERATOR_TITLES.get(key, key) for key in keys)


def _category_failure_reason(category: Category, result: UnifiedCheckResult) -> str | None:
    provider_result = result.provider_result("gib" if category.key == CATEGORY_FINES else "kgm")
    if provider_result is None or provider_result.status != ProviderStatus.ERROR:
        return None
    if unchecked_sections(provider_result):
        return "раздел тоннеля не ответил" if category.key == CATEGORY_TUNNEL else None
    return _provider_error_reason(provider_result)


def _category_item_blocks(key: str, items: tuple[DebtItem, ...], *, direct: bool) -> list[str]:
    described = [item for item in items if item.description]
    if key == CATEGORY_FINES:
        return [_gib_item_text(item) for item in described]
    if direct:
        return [_avrasya_direct_item_text(item) for item in described]
    if key == CATEGORY_TUNNEL:
        return [_kgm_item_text(item) for item in described]
    order = {operator: index for index, operator in enumerate(OPERATOR_DISPLAY_NAMES)}
    groups: dict[str | None, list[DebtItem]] = {}
    for item in described:
        groups.setdefault(kgm_item_operator(item), []).append(item)
    blocks = []
    for operator in sorted(groups, key=lambda op: order.get(op, len(order)) if op else len(order) + 1):
        title = _ROAD_OPERATOR_TITLES.get(operator, operator) if operator else _ROAD_UNKNOWN_OPERATOR_TITLE
        group_texts = [_kgm_item_text(item) for item in groups[operator]]
        group_texts[0] = f"{title}:\n{group_texts[0]}"
        blocks.extend(group_texts)
    return blocks


# Штраф GİB за неоплаченный проезд по платной дороге: у такой записи нет
# даты, места и описания нарушения — только строка
# «HGS-дд.мм.гггг чч:мм:сс-<дорога и станция выезда> Cikis[ Istasyonu]-<станция
# въезда> Giris[ Istasyonu]-» (так её отдаёт сайт; переводить в ней нечего —
# это названия станций). Показывается разобранной; не разобралась — как есть.
_HGS_LINE_RE = re.compile(r"^HGS-(?P<date>\d{2}\.\d{2}\.\d{4}) (?P<time>\d{2}:\d{2}):\d{2}-(?P<rest>.*)$")
_HGS_ROUTE_RE = re.compile(
    r"^(?P<exit>.*?)\s*Cikis(?: [İI]stasyonu)?-\s*(?P<entry>.*?)\s*Giris(?: [İI]stasyonu)?-?$"
)
_DATE_LINE_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")


def _gib_item_text(item: DebtItem) -> str:
    """Штраф для «Подробнее»: описание — check_service.py::
    _gib_fine_description (дата, место, нарушение, суммы, №); запись HGS
    (неоплаченный проезд) — разобранной: дата и время, въезд, выезд."""
    lines = (item.description or "").splitlines()
    if not lines:
        return ""
    first = lines[0].strip()
    hgs = _HGS_LINE_RE.match(first)
    if hgs is None:
        if _DATE_LINE_RE.match(first):
            lines[0] = f"📅 {first}"
        return "\n".join(lines)
    head = ["Неоплаченный проезд по платной дороге (HGS)", f"📅 {hgs['date']} {hgs['time']}"]
    rest = hgs["rest"].strip()
    route = _HGS_ROUTE_RE.match(rest)
    if route is None:
        if rest.strip(" -"):
            head.append(rest.strip(" -"))
    elif route["entry"]:
        head += [f"Въезд: {route['entry']}", f"Выезд: {route['exit']}"] if route["exit"] else [f"Въезд: {route['entry']}"]
    elif route["exit"]:
        head.append(f"Участок: {route['exit']}")
    return "\n".join(head + lines[1:])


def _kgm_item_text(item: DebtItem) -> str:
    """Строка KGM: 📅 дата и время проезда, направление (тоннель) или
    участок, стоимость, штраф (если начислен), к оплате, срок оплаты без
    штрафа. Описание — check_service.py::_kgm_item_description (у строк,
    сохранённых до 28.12.2026, нет строки «Штраф»)."""
    out = []
    for index, raw in enumerate((item.description or "").splitlines()):
        line = raw.strip()
        if not line:
            continue
        if index == 0:
            out.append(f"📅 {line}")
        elif index == 1 and line in _TUNNEL_DIRECTIONS:
            out.append(f"Направление: {_TUNNEL_DIRECTIONS[line]}")
        elif line.startswith("Без штрафа до:"):
            out.append("Оплатить без штрафа до:" + line[len("Без штрафа до:"):])
        else:
            out.append(line)
    return "\n".join(out)


def _avrasya_direct_item_text(item: DebtItem) -> str:
    lines = (item.description or "").splitlines()
    if lines:
        lines[0] = _AVRASYA_FILE_TYPES.get(lines[0].strip(), lines[0])
    return "\n".join(lines)


def _result_detail_notes(view: ResultView) -> list[str]:
    notes = []
    tunnel = view.category(CATEGORY_TUNNEL)
    if tunnel.known and not tunnel.from_direct_source:
        notes.append(TUNNEL_SOURCE_NOTE)
    if view.direct_tunnel_amount is not None:
        notes.append(TUNNEL_SOURCES_DIFFER_NOTE.format(amount=_format_try_amount(view.direct_tunnel_amount)))
    if any(c.state in (CategoryState.UNKNOWN, CategoryState.PARTIAL) for c in view.categories):
        notes.append(UNCHECKED_IS_NOT_NO_DEBT_LINE)
    if any(c.last_known_amount is not None for c in view.categories):
        notes.append(LAST_KNOWN_NOTE_LINE)
    return notes


_FINES_SCHEDULE_TEXT = "Штрафы проверяются автоматически раз в день (около 21:00 по времени Турции)"


def _format_saved_gib_note(
    saved_gib: ProviderResultAt | None, *, gib_state: str | None = None, next_pass: datetime | None = None,
) -> str:
    """Пояснение к штрафам в «Подробнее», когда GİB в этой проверке не
    запрашивался (суточная очередь). gib_state — мониторинг этого
    автомобиля для того, кто смотрит (см. conversation.py::
    _gib_state_and_offer): "on" | "off" | "anchor_off"; None — 🔎 Поиск
    менеджера и подтверждение привязки."""
    if saved_gib is not None:
        note = (
            "ℹ️ В этой проверке штрафы не запрашивались: показан результат последней проверки штрафов — "
            f"{_format_saved_moment(saved_gib.result.checked_at)}."
        )
        if gib_state == "on" and next_pass is not None:
            return f"{note} Следующая — {_format_next_pass(next_pass)}."
        if gib_state == "anchor_off":
            return f"{note} Мониторинг этого автомобиля выключен у менеджера — штрафы больше не обновляются."
        if gib_state == "off":
            return f"{note} Мониторинг выключен — штрафы больше не обновляются. Включите мониторинг автомобиля."
        return note
    if gib_state == "on":
        note = f"ℹ️ {_FINES_SCHEDULE_TEXT}. Мониторинг включён, но успешной проверки штрафов ещё не было."
        return f"{note} Ближайшая — {_format_next_pass(next_pass)}." if next_pass else note
    if gib_state == "anchor_off":
        return (
            f"ℹ️ {_FINES_SCHEDULE_TEXT} — только при включённом мониторинге. Мониторинг этого автомобиля "
            "выключен у менеджера, поэтому данных о штрафах нет. Обратитесь к менеджеру."
        )
    if gib_state == "off":
        return (
            f"ℹ️ {_FINES_SCHEDULE_TEXT} — только при включённом мониторинге. Мониторинг этого автомобиля "
            "выключен, поэтому данных о штрафах нет. Включите мониторинг автомобиля."
        )
    return f"ℹ️ В этой проверке штрафы не запрашивались, сохранённых данных о штрафах нет. {_FINES_SCHEDULE_TEXT}."


# ---- "🚗 Мои автомобили" — car-centric ON/OFF (см. задачу "Адаптация
# car-centric UX Georgian bot", reader/public_bot/texts.py::
# car_monitoring_state/format_car_button_label/format_car_details —
# СТРУКТУРНО тот же паттерн, но БЕЗ третьего "ИСТЁК" состояния и БЕЗ
# "📅 До DATE" (у Turkey monitoring нет периода/даты окончания — только
# active: bool, см. TurkeyMonitoringSubscription, бессрочно до ручного
# отключения) ----

def format_car_button_label(car: TurkeyUserCar, *, monitoring_active: bool) -> str:
    emoji = "🟢" if monitoring_active else "⚪"
    state = "ON" if monitoring_active else "OFF"
    return f"{emoji} {car.car_number} — {state}"


def format_owner_username_button(username: str | None) -> str:
    """Средняя из трёх кнопок manager-строки "🚗 Все автомобили" —
    [CAR_NUMBER] [@username/—] [STATUS] (см. задачу "унифицировать оба
    интерфейса", тот же формат, что и у Georgian bot
    reader/public_bot/texts.py::format_owner_username_button).
    "@username", если владелец известен (auto-captured, см.
    turkey_bot_known_users), иначе "—" (задача явно требует "никогда
    @None/None/пустая кнопка" — Telegram inline-кнопка не может быть
    пустой строкой)."""
    return f"@{username}" if username else "—"


def format_manager_car_status_label(*, monitoring_active: bool) -> str:
    """Правая кнопка manager-строки — ТОЛЬКО 🟢/⚪ (см. задачу пример
    "[M295YB196 @Mihailov_vm] [🟢]") — БЕЗ "ON"/"OFF"-текста и БЕЗ даты
    (в отличие от format_car_button_label выше, который остаётся
    НЕТРОНУТЫМ и продолжает использоваться self-service списком)."""
    return "🟢" if monitoring_active else "⚪"


def format_manager_car_detail(
    car: TurkeyUserCar, *, owner_username: str | None, monitoring_active: bool,
) -> str:
    """Read-only карточка ОДНОЙ строки manager-списка (см. задачу,
    референс — Georgian bot format_trusted_task_detail) — никаких действий
    с этого экрана, только просмотр (см. design report этой задачи: "не
    придумывай новую бизнес-логику" — check/monitor toggle/delete чужого
    автомобиля здесь сознательно не предлагаются, ТОЛЬКО просмотр +
    toggle мониторинга остаётся на самом списке, см.
    keyboards.py::manager_cars_page_keyboard)."""
    owner_line = f"👤 @{owner_username}" if owner_username else "👤 Владелец неизвестен"
    emoji, state = ("🟢", "ON") if monitoring_active else ("⚪", "OFF")
    return "\n".join([
        f"🚗 {format_plate_for_telegram(car.car_number)}",
        owner_line,
        f"Мониторинг: {emoji} {state}",
    ])


def format_car_card_text(car: TurkeyUserCar, *, monitoring_active: bool) -> str:
    """Карточка одного автомобиля (см. задачу, п.2): РОВНО две строки,
    БЕЗ даты/периода — Turkey monitoring бессрочен до ручного отключения."""
    emoji = "🟢" if monitoring_active else "⚪"
    state = "ON" if monitoring_active else "OFF"
    return f"🚗 {format_plate_for_telegram(car.car_number)}\nМониторинг: {emoji} {state}"


def format_delete_confirm_prompt(plate: str) -> str:
    """См. reader/public_bot/texts.py::format_delete_confirm_prompt — тот
    же Georgian pattern двухшагового подтверждения удаления (см. задачу,
    п.7: "Если Georgian bot использует confirmation перед удалением —
    повторить этот pattern")."""
    return (
        f"⚠️ Удалить {format_plate_for_telegram(plate)} из списка?\n"
        "Мониторинг будет отключён, автомобиль исчезнет из «🚗 Мои автомобили»."
    )


# ---- 📜 История (см. design report п.7) — по тем же категориям, что и
# экран результата: неполная проверка никогда не показывается как
# «задолженностей нет» и не как 0 ₺ ----

_HISTORY_SHORT_NAMES = {CATEGORY_FINES: "штрафы", CATEGORY_TUNNEL: "тоннель", CATEGORY_ROADS: "дороги и мосты"}


def _history_scope(view: ResultView) -> str:
    """Что эта проверка НЕ проверяла: «✅ задолженностей нет» относится
    только к проверенному."""
    skipped = [c.key for c in view.categories if c.state == CategoryState.NOT_CHECKED]
    checked = [c.key for c in view.categories if c.state != CategoryState.NOT_CHECKED]
    if not skipped or not checked:
        return ""
    if skipped == [CATEGORY_FINES]:
        # Ручная проверка (штрафы — плановой очередью) или повтор дорог.
        return " · штрафы не проверялись"
    if checked == [CATEGORY_FINES]:
        return " · проверялись только штрафы"
    if checked == [CATEGORY_TUNNEL]:
        return " · проверялся только тоннель"
    if checked == [CATEGORY_ROADS]:
        return " · проверялись только дороги и мосты"
    return " · не проверялись: " + ", ".join(_HISTORY_SHORT_NAMES[key] for key in skipped)


def _format_history_line(run: UnifiedCheckResult) -> str:
    view = build_result_view(run)
    stamp = run.finished_at.astimezone(_DISPLAY_TZ).strftime("%d.%m %H:%M")
    if view.has_debt:
        amount = _format_try_amount(view.total)
        value = f"🔴 {amount}" if view.complete else f"🔴 не менее {amount}, проверено не всё"
    elif view.complete:
        value = "✅ задолженностей нет"
    elif view.any_answer:
        value = "⚠️ проверено не всё"
    else:
        value = "❌ не удалось проверить"
    return f"{stamp} — {value}{_history_scope(view)}"


def format_history_messages(plate: str, runs: list[UnifiedCheckResult]) -> list[str]:
    """PARTIAL/ERROR отображаются честно (см. design report п.7: "не как
    0 ₺"), никогда не подменяются на "нет задолженности"."""
    formatted_plate = format_plate_for_telegram(plate)
    if not runs:
        return [HISTORY_EMPTY_TEMPLATE.format(plate=formatted_plate)]
    header = f"📜 История {formatted_plate}"
    lines = [_format_history_line(run) for run in runs]
    return _split_into_telegram_messages([header, "\n".join(lines)])


# ==== manager/trusted Search (см. задачу "manager/trusted Search") —
# ТОЛЬКО manager/trusted-operator, self-service вообще не затронут ====

# Компактный prompt (см. задачу "add name search to trusted bot search"
# п.1: "не добавлять дополнительные пояснения") — заменяет прежний
# развёрнутый вариант целиком.
SEARCH_ENTRY_TEXT = (
    "🔎 Поиск\n\n"
    "Введите имя, @логин или номер авто\n"
    "Например: Иван, @Mihailov_vm, AA123BB"
)
SEARCH_BACK_LABEL = "↩️ Назад"
SEARCH_NEW_LABEL = "🔎 Новый поиск"
SEARCH_MENU_LABEL = "↩️ В меню"
# Та же формулировка, что и reader/public_bot/texts.py::CALLBACK_NOT_AUTHORIZED_TEXT
# (см. задачу п.14: forged/устаревшее состояние — безопасный отказ, а не
# падение/раскрытие данных).
SEARCH_NOT_AUTHORIZED_TEXT = "Это действие недоступно — начните заново через меню."


def format_search_not_found(query: str) -> str:
    return f"🔎 Ничего не найдено\n\nПо запросу:\n{query}"


# Telegram first_name/last_name иногда содержит placeholder-мусор вместо
# реального имени (см. задачу "manager Statistics / refresh для обоих
# ботов" п.2, тот же принцип, что и у reader/public_bot/texts.py::
# _sanitize_name_part) — ТОЛЬКО пунктуация/whitespace, без единой буквы/
# цифры, не является человеческим именем и не должно показываться как имя
# (username при этом НЕ теряется).
_MEANINGLESS_NAME_RE = re.compile(r"^[\s.\-_]*$")


def _sanitize_name_part(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped or _MEANINGLESS_NAME_RE.fullmatch(stripped):
        return None
    return stripped


def _full_name(first_name: str | None, last_name: str | None) -> str | None:
    parts = [part for part in (_sanitize_name_part(first_name), _sanitize_name_part(last_name)) if part]
    return " ".join(parts) if parts else None


def format_search_owner_display(
    *, first_name: str | None, last_name: str | None, username: str | None,
) -> str:
    """Owner-строка Search-результата (см. задачу "add name search to
    trusted bot search" п.7, тот же принцип, что и
    reader/public_bot/texts.py::format_search_owner_display):
      имя + username -> "Имя Фамилия (@username)";
      только имя     -> "Имя Фамилия" (или просто "Имя");
      только username -> "@username";
      ничего         -> "—".
    ОТДЕЛЬНАЯ функция от format_owner_username_button (manager car list,
    задача явно требует его НЕ менять) — другой набор случаев (имя)."""
    name = _full_name(first_name, last_name)
    if name and username:
        return f"{name} (@{username})"
    if name:
        return name
    if username:
        return f"@{username}"
    return "—"


def format_search_monitoring_line(*, monitoring_active: bool) -> str:
    return f"Мониторинг: {'🟢' if monitoring_active else '⚪'}"


def format_search_block(
    *, owner_display: str, car_number: str, monitoring_active: bool, unified_result: UnifiedCheckResult | None,
    gib_not_requested: bool = False, saved_gib: ProviderResultAt | None = None,
    last_known: Mapping[str, ProviderResultAt] | None = None,
) -> str:
    """Один блок Search-результата (одна машина/владелец) — ВСЕГДА
    начинается с "👤 {owner_display}" (см. задачу "add name search to
    trusted bot search" п.7 — единый формат независимо от того, что
    искали) — ПЕРЕИСПОЛЬЗУЕТ format_unified_check_result() as-is для
    GİB/Avrasya/KGM/Итого/"Проверено: ..." (см. задачу п.9: "НЕ
    рассчитывать Turkey total новой формулой внутри Search" —
    total_amount_for()/derive_overall_status() уже посчитаны ТАМ, где
    unified_result сохранялся, здесь — только сборка карточки).

    format_unified_check_result() САМА открывается строкой "🚗 {plate}",
    когда unified_result задан — "🚗 {car_number}" здесь добавляется
    ТОЛЬКО когда unified_result is None (там format_unified_check_result()
    вообще не вызывается — это единственный источник номера машины в
    блоке), иначе получилось бы "🚗 X" два раза подряд. unified_result=None
    — для этой машины/владельца ещё не было ни одной проверки (см.
    TurkeyCheckRunRepository.get_latest_for_owner) — честно показываем
    "Ещё не проверялось", а НЕ 0 ₺/подделанный статус. last_known — см.
    format_unified_check_result (последние известные данные провайдеров,
    которые в показанной проверке не ответили)."""
    lines = [f"👤 {owner_display}"]
    if unified_result is None:
        lines.append(f"🚗 {format_plate_for_telegram(car_number)}")
        lines.append("Ещё не проверялось")
    else:
        lines.append(format_unified_check_full(
            unified_result, gib_not_requested=gib_not_requested, saved_gib=saved_gib, last_known=last_known,
        ))
    lines.append(format_search_monitoring_line(monitoring_active=monitoring_active))
    return "\n".join(lines)


def format_search_results(*, blocks: list[str]) -> str:
    """Каждый block уже самодостаточен (владелец И машина вместе, см.
    format_search_block) — тот же принцип, что и
    reader/public_bot/texts.py::format_search_results (Georgian bot):
    имя может соответствовать НЕСКОЛЬКИМ разным telegram_user_id
    одновременно, единого "внешнего" owner для заголовка может не быть,
    поэтому больше нет отдельной "👤/🚗 {query}" шапки."""
    title = "🔎 Результат поиска" if len(blocks) == 1 else "🔎 Результаты поиска"
    return "\n".join([title, "", "\n\n".join(blocks)])


def format_search_pagination_footer(*, page: int, total_pages: int) -> str:
    return f"Страница {page + 1} из {total_pages}"


# ---- 👤 Привязка клиента к автомобилю менеджера (см. reader/turkey_bot/
# client_links.py) — до подтверждения клиент видит только номер ----

CLIENT_LINK_BUTTON_LABEL = "👤 Привязать клиента"
CLIENT_LINK_PICK_LABEL = "📋 Выбрать из пользователей бота"
CLIENT_LINK_INVITE_LABEL = "🔗 Ссылка-приглашение"
CLIENT_LINK_NEW_INVITE_LABEL = "🔗 Новая ссылка-приглашение"
CLIENT_LINK_CANCEL_INVITE_LABEL = "❌ Отменить приглашение"
CLIENT_LINK_UNLINK_LABEL = "❌ Отвязать клиента"
CLIENT_LINK_UNLINK_YES_LABEL = "Да, отвязать"
CLIENT_LINK_CONFIRM_LABEL = "✅ Подтвердить"
CLIENT_LINK_DECLINE_LABEL = "❌ Отклонить"

CLIENT_LINK_UNLINK_PROMPT_TEMPLATE = (
    "❌ Отвязать клиента от {plate}?\n"
    "Машина исчезнет из его «Мои автомобили», уведомления ему больше не придут. "
    "Мониторинг и история проверок сохраняются."
)
CLIENT_LINK_INVALID_TEXT = "⚠️ Приглашение недействительно или уже использовано."
CLIENT_LINK_EXPIRED_TEXT = "⌛ Срок приглашения истёк. Попросите менеджера прислать новое."
CLIENT_LINK_NOT_FOR_YOU_TEXT = "⚠️ Это приглашение адресовано другому пользователю."
CLIENT_LINK_OWN_CAR_TEXT = "ℹ️ Это ваш собственный автомобиль — привязка не нужна."
CLIENT_LINK_DECLINED_TEXT = "Привязка отклонена. Автомобиль не добавлен."
CLIENT_LINK_PICK_EMPTY_TEXT = "Пользователей бота пока нет. Отправьте клиенту ссылку-приглашение."


def _link_moment(moment: datetime) -> str:
    return moment.astimezone(_DISPLAY_TZ).strftime("%d.%m %H:%M")


def format_link_person(
    *, username: str | None, first_name: str | None, last_name: str | None, telegram_user_id: int | None = None,
) -> str:
    """Клиент для менеджера: "Имя (@username)" / "Имя" / "@username" /
    "пользователь без имени" — имя экранировано, username только настоящий."""
    name = _full_name(first_name, last_name)
    name = escape_telethon_markdown(name) if name else None
    safe_username = safe_telegram_username(username)
    if name and safe_username:
        return f"{name} (@{safe_username})"
    if name:
        return name
    if safe_username:
        return f"@{safe_username}"
    return "пользователь без имени"


def format_link_person_button(
    *, username: str | None, first_name: str | None, last_name: str | None,
) -> str:
    """Подпись кнопки выбора клиента (без markdown — это кнопка)."""
    name = _full_name(first_name, last_name)
    safe_username = safe_telegram_username(username)
    if name and safe_username:
        label = f"{name} (@{safe_username})"
    else:
        label = name or (f"@{safe_username}" if safe_username else "Пользователь без имени")
    return label[:60]


def format_client_link_status_line(
    *, state: str, person: str | None = None, moment: datetime | None = None,
) -> str:
    """state: none | active | pending_user | pending_invite | expired."""
    if state == "active":
        return f"👤 Клиент: {person} · привязан {moment.astimezone(_DISPLAY_TZ).strftime('%d.%m.%Y')}"
    if state == "pending_user":
        return f"⏳ Ждёт подтверждения: {person} · до {_link_moment(moment)}"
    if state == "pending_invite":
        return f"⏳ Ссылка-приглашение действует до {_link_moment(moment)}"
    if state == "expired":
        return f"⌛ Приглашение истекло {_link_moment(moment)}"
    return "👤 Клиент не привязан"


def format_client_link_invite(plate: str, *, url: str, expires_at: datetime) -> str:
    return "\n".join([
        f"🔗 Ссылка-приглашение для {format_plate_for_telegram(plate)}",
        f"Одноразовая, действует до {_link_moment(expires_at)}:",
        "",
        url,
        "",
        "Перешлите её клиенту. До подтверждения он увидит только номер автомобиля.",
    ])


def format_client_link_request_sent(plate: str, *, person: str, expires_at: datetime) -> str:
    return (
        f"📨 Запрос на привязку {format_plate_for_telegram(plate)} отправлен: {person}.\n"
        f"Клиент должен подтвердить его в боте до {_link_moment(expires_at)}."
    )


def format_client_link_request_failed(plate: str, *, person: str) -> str:
    return (
        f"⚠️ Не удалось отправить запрос {person} (возможно, бот заблокирован). "
        f"Отправьте ссылку-приглашение для {format_plate_for_telegram(plate)}."
    )


def format_client_link_request(plate: str) -> str:
    """Что видит клиент ДО подтверждения — только номер."""
    return "\n".join([
        f"🚗 Вам предлагают добавить автомобиль {format_plate_for_telegram(plate)} в «🚗 Мои автомобили».",
        "",
        "После подтверждения вы сможете проверять его и будете получать уведомления "
        "о новых штрафах и задолженностях за проезд.",
    ])


def format_client_link_confirmed(plate: str, *, latest: UnifiedCheckResult | None, monitoring_active: bool) -> str:
    lines = [
        f"✅ Автомобиль {format_plate_for_telegram(plate)} добавлен в «🚗 Мои автомобили».",
        "Уведомления о новых штрафах и задолженностях за проезд будут приходить сюда." if monitoring_active
        else "Уведомления включатся вместе с мониторингом автомобиля.",
        "",
    ]
    if latest is None:
        lines.append("Надёжных результатов проверки ещё нет — нажмите «🔎 Проверить сейчас».")
    else:
        lines += ["Текущее состояние:", "", format_unified_check_result(latest)]
    return "\n".join(lines)


def format_client_link_manager_notice(plate: str, *, person: str, confirmed: bool) -> str:
    if confirmed:
        return f"✅ {person} подтвердил(а) привязку {format_plate_for_telegram(plate)}."
    return f"❌ {person} отклонил(а) привязку {format_plate_for_telegram(plate)}."


def format_client_link_released(plate: str) -> str:
    return (
        f"ℹ️ Автомобиль {format_plate_for_telegram(plate)} больше не привязан к вашему аккаунту — "
        "уведомления по нему через менеджера не приходят."
    )


CLIENT_LINK_CARD_LINE = "🔗 Привязан менеджером"
CLIENT_LINK_CARD_LINE_ANCHOR_OFF = "🔗 Привязан менеджером — мониторинг сейчас выключен у менеджера"
CLIENT_LINK_MENU_HINT = "Ваши автомобили — в «📋 Мои авто» в меню ниже."
CLIENT_LINK_TOGGLE_REFUSED_TEXT = (
    "ℹ️ Эта машина привязана к клиенту — её проверяет мониторинг машины менеджера. "
    "Включайте и выключайте мониторинг на машине менеджера."
)
CLIENT_LINK_IS_OWNER_TEXT = "ℹ️ Этот пользователь — владелец автомобиля, привязка не нужна."
CLIENT_LINK_ALREADY_LINKED_TEXT = "ℹ️ Этот клиент уже привязан к автомобилю."


# ---- 👤 Данные клиента (только для менеджера): имя и Telegram-контакт —
# только для показа, не доступ и не уведомления; привязка к боту — отдельно,
# через «📨 Пригласить клиента» и подтверждение клиента ----

CLIENT_DATA_LABEL = "👤 Данные клиента"
CLIENT_NAME_EDIT_LABEL = "✏️ Изменить имя"
CLIENT_NAME_CLEAR_LABEL = "🗑 Удалить имя"
CLIENT_TELEGRAM_EDIT_LABEL = "🔗 Указать Telegram"
CLIENT_TELEGRAM_CLEAR_LABEL = "🗑 Удалить Telegram"
CLIENT_INVITE_LABEL = "📨 Пригласить клиента"
CLIENT_NAME_SAVED_TEXT = "✅ Имя клиента сохранено."
CLIENT_NAME_CLEARED_TEXT = "🗑 Имя клиента удалено."
CLIENT_NAME_ERROR_TEXTS = {
    "empty": "⚠️ Имя пустое — введите хотя бы одну букву или цифру.",
    "too_long": "⚠️ Имя длиннее 64 символов — сократите его.",
    "bad_chars": (
        "⚠️ В имени можно использовать только буквы, цифры, пробелы и знаки - ' . , ( ) # № / & _ "
        "Попробуйте ещё раз или нажмите «❌ Отмена»."
    ),
}
CLIENT_NAME_LOOKS_LIKE_TELEGRAM_TEXT = (
    "⚠️ Похоже на логин Telegram. Имя и Telegram указываются отдельно: введите здесь имя клиента, "
    "а логин — кнопкой «🔗 Указать Telegram» на экране «👤 Данные клиента». Или нажмите «❌ Отмена»."
)
CLIENT_TELEGRAM_CLEARED_TEXT = "🗑 Telegram клиента удалён."
CLIENT_TELEGRAM_ERROR_TEXTS = {
    "empty": "⚠️ Логин пустой. Введите @username клиента или нажмите «❌ Отмена».",
    "phone": (
        "⚠️ Похоже на номер телефона. Нужен логин Telegram — например, @ivan_petrov. "
        "Попробуйте ещё раз или нажмите «❌ Отмена»."
    ),
    "chat_link": (
        "⚠️ Это ссылка на чат или приглашение, а не логин. Введите логин клиента — например, "
        "@ivan_petrov — или нажмите «❌ Отмена»."
    ),
    # «__» без пары Telethon md оставляет как есть (курсива нет).
    "format": (
        "⚠️ Логин Telegram — 4–32 символа: латинские буквы, цифры и «_», начинается с буквы, "
        "без «__» и без «_» в конце. Например: @ivan_petrov. Попробуйте ещё раз или нажмите «❌ Отмена»."
    ),
}
CLIENT_DATA_INPUT_EXPIRED_TEXT = "⌛ Ввод истёк — откройте «👤 Данные клиента» ещё раз."
# Текст пришёл, когда ввод уже закрыт другой кнопкой или истёк (см.
# ConversationController.handle_text): ни имя, ни логин, ни новая машина.
CLIENT_DATA_INPUT_CLOSED_TEXT = "\n".join([
    "⚠️ Ввод данных клиента закрыт — текст не сохранён и автомобиль не добавлен.",
    "Имя или Telegram: откройте «👤 Данные клиента» и нажмите «✏️ Изменить имя» или «🔗 Указать Telegram».",
    "Добавить автомобиль: «➕ Добавить авто» или отправьте номер ещё раз.",
])
CLIENT_DATA_INPUT_CANCELLED_TEXT = "Ввод отменён."
CLIENT_DATA_NO_LINK_LINE = "🔒 Привязки к боту нет — клиент не видит автомобиль и не получает уведомления."
CLIENT_INVITE_REPLACING_TEXT = "Текущий клиент остаётся привязанным, пока новый не подтвердит привязку."


def format_client_name_prompt(plate: str) -> str:
    return "\n".join([
        f"✏️ Имя клиента — 🚗 {format_plate_for_telegram(plate)}",
        "Введите имя (до 64 символов): буквы любого алфавита, цифры, пробелы и знаки - ' . , ( ) # № / & _",
        "Например: Иван Иванов, Ahmet 007, Клиент 12345.",
        "Логин Telegram указывается отдельно — кнопкой «🔗 Указать Telegram».",
    ])


def format_client_telegram_prompt(plate: str) -> str:
    return "\n".join([
        f"🔗 Telegram клиента — 🚗 {format_plate_for_telegram(plate)}",
        "Введите логин: @username или username (можно ссылку t.me/username).",
        "Это контакт для менеджера: он не даёт клиенту доступа к автомобилю и не включает уведомления — "
        "для этого нажмите «📨 Пригласить клиента».",
    ])


def format_client_telegram_saved(username: str) -> str:
    """username — уже проверенный логин (validation.normalize_client_telegram_username)."""
    return (
        f"✅ Telegram клиента сохранён: @{username}. Это только контакт — доступа к автомобилю и "
        "уведомлений он не даёт. Чтобы клиент получал уведомления, нажмите «📨 Пригласить клиента»."
    )


def format_client_data_screen(
    plate: str, *, display_name: str | None, contact: str | None, link_lines: list[str],
    contact_linked: bool = False,
) -> str:
    """Экран «👤 Данные клиента»: имя и Telegram-контакт, которые ввёл
    менеджер (только показ), и строки привязки к боту (подтверждённая
    привязка, приглашение — см. ConversationController._client_link_screen).
    contact_linked — контакт и есть аккаунт с подтверждённой привязкой (иначе
    «привязка не подтверждена»). Имя экранируется для Telegram markdown;
    контакт — только настоящий логин."""
    name = escape_telethon_markdown(display_name) if display_name else "не указано"
    safe_contact = safe_telegram_username(contact)
    if not safe_contact:
        telegram = "не указан"
    elif contact_linked:
        telegram = f"@{safe_contact} — контакт, совпадает с подтверждённой привязкой"
    else:
        telegram = f"@{safe_contact} — контакт, привязка не подтверждена"
    return "\n".join([
        f"👤 Данные клиента — 🚗 {format_plate_for_telegram(plate)}",
        "",
        f"👤 Имя: {name}",
        f"🔗 Telegram: {telegram}",
        *link_lines,
    ])


def format_client_data_active_link_line(linked_telegram: str) -> str:
    """linked_telegram — готовая строка format_linked_telegram()."""
    return f"✅ Привязка к боту: {linked_telegram}"


def format_client_invite_screen(plate: str, *, contact_line: str | None, replacing: bool) -> str:
    """Экран «📨 Пригласить клиента»: привязка появляется только после
    подтверждения клиентом (запрос в боте или ссылка-приглашение)."""
    lines = [
        f"📨 Пригласить клиента — 🚗 {format_plate_for_telegram(plate)}",
        "Клиент увидит автомобиль и начнёт получать уведомления только после того, как сам подтвердит "
        "привязку в боте.",
    ]
    if contact_line:
        lines.append(contact_line)
    if replacing:
        lines.append(CLIENT_INVITE_REPLACING_TEXT)
    return "\n".join(lines)


def format_client_invite_contact_known(username: str) -> str:
    return f"Можно отправить запрос @{username} — клиент получит сообщение с кнопками ✅ / ❌."


def format_client_invite_contact_unknown(username: str) -> str:
    return f"@{username} ещё не писал этому боту — отправьте ему ссылку-приглашение."


def format_client_invite_contact_pending(username: str, *, expires_at: datetime) -> str:
    """Запрос этому аккаунту уже ждёт подтверждения — второй не отправляется."""
    return f"⏳ Запрос @{username} уже отправлен — ждёт подтверждения до {_link_moment(expires_at)}."


def format_client_invite_request_label(username: str) -> str:
    """Кнопка (без markdown)."""
    return f"📨 Отправить запрос @{username}"


def format_client_card_lines(*, display_name: str | None, telegram: str | None) -> list[str]:
    """Блок клиента в карточке машины у менеджера:
        👤 Клиент: Иван Иванов
        🔗 Telegram: @ivan123   (или «не привязан» без подтверждённой привязки)
    Имя экранируется для Telegram markdown; telegram — уже готовая строка."""
    name = escape_telethon_markdown(display_name) if display_name else "не указан"
    return [f"👤 Клиент: {name}", f"🔗 Telegram: {telegram or 'не привязан'}"]


def format_linked_telegram(
    *, username: str | None, first_name: str | None, last_name: str | None, linked_on: datetime,
) -> str:
    """Подтверждённый Telegram клиента: @username, а без него — имя из Telegram."""
    safe_username = safe_telegram_username(username)
    if safe_username:
        who = f"@{safe_username}"
    else:
        name = _full_name(first_name, last_name)
        who = escape_telethon_markdown(name) if name else "аккаунт без @username"
    return f"{who} · привязан {linked_on.astimezone(_DISPLAY_TZ).strftime('%d.%m.%Y')}"


# ---- 🔗 Привязки без менеджера (только администратор) — владелец машины
# больше не менеджер, управлять привязкой некому ----

ORPHAN_LINKS_LABEL = "🔗 Привязки без менеджера"
ORPHAN_LINKS_EMPTY_TEXT = "✅ Привязок без менеджера нет."
ORPHAN_STALE_TEXT = "⚠️ Экран устарел — откройте «🔗 Привязки без менеджера» заново."
ORPHAN_DISABLE_LABEL = "❌ Отключить"
ORPHAN_TRANSFER_LABEL = "👤 Передать"
ORPHAN_DISABLE_YES_LABEL = "Да, отключить"
ORPHAN_TRANSFER_YES_LABEL = "Да, передать"
ORPHAN_NO_MANAGERS_TEXT = "⚠️ Нет действующих менеджеров, которым можно передать привязку."
ORPHAN_REFUSAL_TEXTS = {
    "gone": "⚠️ Привязка уже закрыта.",
    "not_orphan": "ℹ️ У этой машины снова есть менеджер — привязкой управляет он.",
    "not_manager": "⚠️ Этот пользователь больше не менеджер.",
    "conflict": "⚠️ У этого менеджера к этой машине уже привязан клиент.",
    "own_client": "⚠️ Этот менеджер и есть клиент привязки.",
    "no_car": "⚠️ Машины бывшего менеджера уже нет — передать нечего. Отключите привязку.",
    "same_owner": "ℹ️ Привязка уже у этого менеджера.",
    "linked_car": "⚠️ Машина этого менеджера сама пришла привязкой клиента — передать на неё нельзя.",
    "failed": "⚠️ Передача не выполнена — ничего не изменено. Попробуйте ещё раз.",
    "target_pending": "⚠️ У менеджера по этой машине открыто приглашение — отмените его или выберите другого.",
}

CLIENT_LINK_ANCHOR_LOCKED_TEXT = (
    "ℹ️ Машина привязана к клиенту — выключить мониторинг или удалить её нельзя. Обратитесь к администратору."
)


def format_orphan_block(
    *, plate: str, client: str, former_manager: str, since: datetime, monitoring_active: bool = True,
) -> str:
    return "\n".join([
        f"🚗 {format_plate_for_telegram(plate)}",
        f"👤 Клиент: {client}",
        f"👔 Бывший менеджер: {former_manager}",
        f"📅 Привязана: {since.astimezone(_DISPLAY_TZ).strftime('%d.%m.%Y')}",
        f"📡 Мониторинг: {'🟢 включён' if monitoring_active else '⚪ выключен'}",
    ])


def format_orphan_list(blocks: list[str], *, count: int, page: int, total_pages: int) -> str:
    header = f"🔗 Привязки без менеджера: {count}"
    if total_pages > 1:
        header += f" (стр. {page + 1}/{total_pages})"
    hint = "Владелец машины больше не менеджер. Отключите привязку или передайте её действующему менеджеру."
    return "\n\n".join([header, hint, *blocks])


def format_orphan_disable_prompt(*, plate: str, client: str) -> str:
    return "\n".join([
        f"❌ Отключить привязку {format_plate_for_telegram(plate)}?",
        f"👤 Клиент: {client}",
        "",
        "Клиент перестанет получать уведомления через сервис; если машину добавила привязка, "
        "она уйдёт из его «📋 Мои авто». История проверок сохранится.",
    ])


def format_orphan_transfer_prompt(
    *, plate: str, client: str, manager: str, moved: bool, current_owner: str | None = None,
) -> str:
    """current_owner — владелец машины ещё действующий менеджер (передача из
    поиска по номеру); None — бывший менеджер."""
    whose = f"текущего менеджера {current_owner}" if current_owner else "бывшего менеджера"
    detail = (
        f"Машина {whose} и её мониторинг перейдут этому менеджеру — проверка номера останется одна."
        if moved else
        "У менеджера уже есть эта машина — клиент будет получать уведомления из её проверки."
    )
    return "\n".join([
        f"👤 Передать привязку {format_plate_for_telegram(plate)} менеджеру {manager}?",
        f"👤 Клиент: {client}",
        "",
        detail,
        "Уже отправленное клиенту не повторится.",
    ])


def format_admin_link_owner_notice(plate: str, *, client: str, transferred: bool, moved: bool) -> str:
    """Действующему менеджеру — администратор забрал его привязку."""
    if not transferred:
        return f"ℹ️ Администратор отвязал клиента {client} от {format_plate_for_telegram(plate)}."
    tail = " Машина и её мониторинг переданы вместе с ней." if moved else ""
    return (
        f"ℹ️ Администратор передал привязку клиента {client} к {format_plate_for_telegram(plate)} "
        f"другому менеджеру.{tail}"
    )


def format_orphan_disabled(plate: str) -> str:
    return f"✅ Привязка {format_plate_for_telegram(plate)} отключена."


def format_orphan_transferred(plate: str, *, manager: str, monitoring_active: bool) -> str:
    text = f"✅ Привязка {format_plate_for_telegram(plate)} передана менеджеру {manager}."
    if not monitoring_active:
        text += "\n⚠️ Мониторинг этой машины у менеджера выключен — клиент получит уведомления после включения."
    return text


def format_orphan_transfer_notice(plate: str, *, client: str) -> str:
    return (
        f"👤 Вам передана привязка клиента {client} к {format_plate_for_telegram(plate)}. "
        "Управление — в «📋 Мои авто» → машина → «👤 Данные клиента»."
    )


# ---- 🔎 Найти привязку по номеру (администратор) ----

ADMIN_LINK_SEARCH_LABEL = "🔎 Найти привязку по номеру"
ADMIN_LINK_SEARCH_PROMPT = "🔎 Введите госномер машины — покажу все привязки клиентов к нему."
ADMIN_LINK_UNLINK_LABEL = "❌ Отвязать"


def format_admin_link_search_empty(plate: str) -> str:
    return f"По номеру {format_plate_for_telegram(plate)} привязок клиентов нет."


def format_admin_link_block(
    *, plate: str, status: str, moment: datetime | None, client: str | None, invited: str | None,
    manager: str, manager_active: bool, monitoring_active: bool,
) -> str:
    """Одна привязка номера для администратора: статус, клиент, ответственный
    менеджер и действует ли он, мониторинг его машины."""
    if status == "active":
        status_line = "✅ Привязка активна"
        client_line = f"👤 Клиент: {client} · привязан {moment.astimezone(_DISPLAY_TZ).strftime('%d.%m.%Y')}"
    else:
        expired = status == "expired"
        status_line = f"{'⌛ Приглашение истекло' if expired else '⏳ Ждёт подтверждения до'} {_link_moment(moment)}"
        client_line = f"👤 Приглашён: {invited}" if invited else "👤 Приглашение по ссылке — ещё не открыто"
    return "\n".join([
        f"🚗 {format_plate_for_telegram(plate)} · {status_line}",
        client_line,
        f"👔 Менеджер: {manager} — {'действующий' if manager_active else 'права сняты'}",
        f"📡 Мониторинг: {'🟢 включён' if monitoring_active else '⚪ выключен'}",
    ])


def format_admin_link_search(plate: str, blocks: list[str]) -> str:
    return "\n\n".join([f"🔎 Привязки по номеру {format_plate_for_telegram(plate)}: {len(blocks)}", *blocks])
