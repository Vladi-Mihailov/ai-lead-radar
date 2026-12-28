"""ConversationController Turkey test-clone бота — UNIFIED UX (см. design
report "Перестроить UX Turkey test bot"): USER -> CAR -> UNIFIED CHECK ->
MONITORING. GİB/Avrasya/KGM — ВНУТРЕННИЕ providers (см.
reader/turkey_bot/unified/check_service.py::UnifiedTurkeyCheckService)
— пользователь их никогда не выбирает явно, ни для ручной проверки, ни
для мониторинга.

CAPTCHA — целиком concern UnifiedTurkeyCheckService/CaptchaResolver (см.
reader/turkey_bot/unified/captcha_resolver.py) — этот файл про неё
вообще ничего не знает (ни OCR, ни показа картинки пользователю, см.
design report решение п.7: "captcha_code — входной технический параметр").

НИЧЕГО не знает про Telethon (та же граница, что и
reader/public_bot/conversation.py) — reader/turkey_bot/handlers.py
конвертирует BotReply в реальные Telegram-вызовы.

Разделение (см. design report п.15):
  UI/conversation (этот файл)
        -> UnifiedTurkeyCheckService (ручная проверка)
        -> TurkeyMonitoringService (плановая проверка, отдельный вызывающий
           код — reader/turkey_bot/monitoring/scheduler_job.py, НЕ
           этот файл)
  Оба используют ОДИН UnifiedTurkeyCheckService (см. design report п.12)."""

import logging
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple
from zoneinfo import ZoneInfo

from reader.protocol_support.texts import OPERATOR_LABEL
from reader.telegram_markdown import safe_telegram_username
from reader.turkey_bot import texts
from reader.turkey_bot.client_links import (
    INVITE_PAYLOAD_PREFIX,
    METHOD_INVITE,
    METHOD_PICK,
    METHOD_USERNAME,
    OutgoingMessage,
    TurkeyClientLinkService,
)
from reader.turkey_bot.conversation_state_repository import (
    TurkeyConversationStateRepository,
)
from reader.turkey_bot.debt_report import DebtReport, DebtReportStore, page_char_budget, paginate_debt_blocks
from reader.turkey_bot.debt_refresh_service import (
    TurkeyDebtRefreshService,
    TurkeyRefreshAlreadyInProgressError,
)
from reader.turkey_bot.keyboards import encode_admin_search_results_callback, encode_orphan_callback
from reader.turkey_bot.models import ConversationState, TurkeyUserCar
from reader.turkey_bot.monitoring.scheduler_job import next_monitoring_slot
from reader.turkey_bot.monitoring.subscription_repository import (
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.statistics_service import TurkeyStatisticsService
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService
from reader.turkey_bot.unified.models import (
    ProviderStatus,
    UnifiedCheckResult,
    is_switched_off,
    unchecked_sections,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt, TurkeyCheckRunRepository
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository
from reader.turkey_bot.validation import (
    looks_like_telegram_login,
    normalize_client_name,
    normalize_client_telegram_username,
    normalize_plate,
)

logger = logging.getLogger(__name__)

_DEFAULT_TZ = ZoneInfo("UTC")

# Единственный оставшийся шаг диалога (см. design report — GİB/Avrasya/KGM
# провайдер-специфичные шаги/CAPTCHA-шаг полностью убраны из UI).
_STEP_AWAITING_NEW_CAR_PLATE = "awaiting_new_car_plate"
# Manager/trusted Search (см. задачу "manager/trusted Search") — ввод
# @username/username/номера, см. _handle_search_query_input.
_STEP_AWAITING_SEARCH_QUERY = "awaiting_search_query"
# 👤 Данные клиента — ввод имени клиента (payload: car_id, page).
_STEP_AWAITING_CLIENT_NAME = "awaiting_client_name"
# 👤 Данные клиента — ввод Telegram-контакта клиента (payload: car_id, page).
_STEP_AWAITING_CLIENT_TELEGRAM = "awaiting_client_telegram"
# Старая «✍️ Ввести @username» (шаг мог остаться в БД) — теперь тот же ввод
# Telegram-контакта: сохраняется как контакт, запрос не отправляется.
_STEP_AWAITING_LINK_USERNAME = "awaiting_link_username"
_CLIENT_DATA_STEPS = frozenset({
    _STEP_AWAITING_CLIENT_NAME, _STEP_AWAITING_CLIENT_TELEGRAM, _STEP_AWAITING_LINK_USERNAME,
})
# Ввод «👤 Данных клиента» живёт 15 минут (по updated_at состояния диалога).
_CLIENT_DATA_STEP_TTL = timedelta(minutes=15)
# Метка закрытого ввода «👤 Данных клиента» (другая кнопка или 15 минут; payload
# тот же): следующий текст — набранный в старую подсказку имя или логин — не
# сохраняется и не становится машиной, а получает подсказку (один раз, пока
# метке не больше 15 минут). Не входит в _CLIENT_DATA_STEPS: к машине не
# применяется.
_STEP_CLIENT_DATA_CLOSED = "client_data_closed"
# Кнопки главного меню: любая закрывает незавершённый ввод «👤 Данных клиента».
_MAIN_MENU_LABELS = frozenset({
    texts.ADD_CAR_LABEL, texts.MY_CARS_LABEL, texts.CHECK_NOW_LABEL, texts.STATISTICS_LABEL,
    texts.STOP_MONITORING_LABEL, texts.ORPHAN_LINKS_LABEL, texts.ADMIN_LINK_SEARCH_LABEL, texts.SEARCH_LABEL,
    texts.HELP_LABEL, texts.GEORGIAN_BOT_LINK_LABEL, texts.OSAGO_TR_LABEL, OPERATOR_LABEL,
})
# 🔎 Найти привязку по номеру — администратор вводит госномер.
_STEP_AWAITING_ADMIN_LINK_PLATE = "awaiting_admin_link_plate"

# Выбор клиента из пользователей бота — столько кнопок на странице.
_LINK_PICK_PAGE_SIZE = 8

_INITIATOR_MANUAL = "manual"

_CAR_ACTIONS_REQUIRING_CHECK = {"check"}

# См. задачу "Retry orchestration Unified Turkey checks" п.1 — РУЧНАЯ
# проверка допускает до 35 попыток НА ПРОВАЙДЕРА (получить новую captcha
# через provider.refresh_captcha() + новую попытку резолвера) при
# captcha_unavailable/captcha_rejected, прежде чем зафиксировать ERROR
# (см. reader/turkey_bot/unified/check_service.py::UnifiedTurkeyCheckService.
# check — вся orchestration retry живёт там, здесь только выбор
# max_attempts для режима "manual").
_MANUAL_MAX_ATTEMPTS = 35

# Без GİB: с суточной очередью GİB (см. reader/turkey_bot/gib/daily_queue.py)
# ручная проверка запрашивает только Avrasya и KGM, а GİB показывает по
# последнему сохранённому результату.
_PROVIDERS_WITHOUT_GIB = ("avrasya", "kgm")
# Провайдеры, у которых при ошибке ручной проверки показывается их последний
# успешный результат с датой (см. _last_known_for_failed). Только KGM: тоннель
# — его раздел (reader/turkey_bot/unified/categories.py), прямая проверка
# Avrasya на экране результата не показывается (задача 28.12.2026).
_LAST_KNOWN_PROVIDERS = ("kgm",)

# manager/trusted-operator "🚗 Мои автомобили" (см. задачу "Реализуем
# manager/trusted 'Мои автомобили' для Turkey bot", референс — Georgian
# bot _TRUSTED_TASKS_PAGE_SIZE) — та же величина страницы.
_MANAGER_CARS_PAGE_SIZE = 10

# Manager/trusted Search (см. задачу "manager/trusted Search" п.11) — та
# же величина страницы, что и _MANAGER_CARS_PAGE_SIZE выше.
_SEARCH_PAGE_SIZE = 10

# Ответ handle_debt_report_page, когда отчёта уже нет в памяти (перезапуск
# бота или вытеснен более новыми): handlers отвечает алертом и сообщение не
# меняет.
DEBT_REPORT_EXPIRED = object()


@dataclass(frozen=True)
class _SearchHit:
    """Одна строка результата manager/trusted Search — ОДНА строка
    turkey_bot_user_cars (см. ConversationController._format_search_results_reply)
    — в отличие от Georgian bot, owner_telegram_user_id здесь ВСЕГДА
    задан (turkey_bot_user_cars.telegram_user_id NOT NULL, нет аналога
    "задача без клиента")."""

    car_id: int
    owner_telegram_user_id: int
    car_number: str


class ClientDataScreen(NamedTuple):
    """Экран «👤 Данные клиента» (см. keyboards.client_link_screen_keyboard):
    какие кнопки показать. invite_pending — приглашение ждёт подтверждения
    (не истекло); link_active — есть подтверждённая привязка."""

    car_id: int
    page: int
    has_name: bool
    has_contact: bool
    invite_pending: bool
    link_active: bool


@dataclass(frozen=True)
class ResultScreen:
    """Кнопки под результатом проверки (keyboards.py::result_screen_keyboard):
    run_id — та самая сохранённая проверка, которую видит пользователь
    («📋 Подробнее» и «⬅️ Назад» открывают её же, а не более новую);
    details — показан экран «📋 Подробнее»; has_debt — порядок кнопок."""
    car_id: int
    run_id: int
    has_debt: bool
    details: bool = False


@dataclass(frozen=True)
class BotReply:
    """Что показать пользователю (см. design report п.15 — этот файл
    ничего не знает про Telethon-кнопки, только флаги/данные, из которых
    reader/turkey_bot/handlers.py строит реальную клавиатуру).

    my_cars — список автомобилей для inline-клавиатуры "📋 Мои авто"/
    "🔎 Проверить сейчас" (см. keyboards.py::my_cars_list_keyboard/
    check_now_picker_keyboard) — is_check_picker различает, какую из двух
    клавиатур строить (одинаковый список car'ов, разный callback).
    my_cars_monitoring_active — {car.id: active} ТОЛЬКО для my_cars_list_
    keyboard (см. _monitoring_map — ВСЕГДА читается заново из
    TurkeyMonitoringSubscriptionRepository, никогда не кэшируется как
    отдельный UI-state, см. задачу п.1).

    car_card — ОДИН автомобиль, для карточки (см. keyboards.py::
    car_card_keyboard) — car_card_monitoring_active управляет тем, какая
    из двух кнопок (Включить/Отключить мониторинг) показывается.

    car_delete_confirm_car_id — не None ТОЛЬКО на экране подтверждения
    удаления (см. keyboards.py::car_delete_confirm_keyboard) — вместо
    car_card_keyboard на этом шаге показывается Да/Отмена.

    back_to_car_id — не None, когда после действия (проверка/история)
    нужна кнопка возврата к карточке конкретного автомобиля (см. задачу
    п.4: "После результата пользователь должен иметь возможность
    вернуться к карточке автомобиля").

    check_now_confirmation_car_id — не None ТОЛЬКО сразу после успешного
    добавления нового автомобиля (см. keyboards.py::
    add_car_confirmation_keyboard).

    offer_monitoring_car_id — кнопка «▶️ Включить мониторинг» (действие
    offer_monitor_on, ответ — новым сообщением) под результатом «🔎
    Проверить сейчас» и под «🚗 … добавлен»: только когда нажатие
    действительно включит мониторинг этому пользователю (см.
    ConversationController._gib_state_and_offer/_can_enable_monitoring)."""

    text: str
    show_cancel_button: bool = False
    extra_texts: tuple[str, ...] = ()
    show_main_menu: bool = False
    my_cars: tuple[TurkeyUserCar, ...] | None = None
    my_cars_monitoring_active: dict[int, bool] | None = None
    is_check_picker: bool = False
    car_card: TurkeyUserCar | None = None
    car_card_monitoring_active: bool = False
    car_delete_confirm_car_id: int | None = None
    back_to_car_id: int | None = None
    check_now_confirmation_car_id: int | None = None
    offer_monitoring_car_id: int | None = None
    cta_buttons: tuple[tuple[str, str], ...] | None = None
    # Экран результата проверки (задача 28.12.2026): кнопки «🔄 Проверить
    # повторно», «📋 Подробнее» / «⬅️ Назад» к результату — см.
    # keyboards.py::result_screen_keyboard.
    result_screen: "ResultScreen | None" = None
    help_keyboard: str | None = None
    show_georgian_bot_link: bool = False

    # manager/trusted-operator "🚗 Мои автомобили" (см. задачу "Реализуем
    # manager/trusted 'Мои автомобили' для Turkey bot" + "унифицировать оба
    # интерфейса", референс — Georgian bot trusted_tasks_page_options/
    # _format_trusted_tasks_page_reply) — ОТДЕЛЬНЫЕ поля от my_cars/
    # my_cars_monitoring_active выше (self-service НЕ трогается).
    # manager_cars_page_options — (car_id, car_number, owner_display,
    # monitoring_active) — РОВНО ТРИ кнопки на строку
    # (keyboards.py::manager_cars_page_keyboard): car_number, готовая
    # "@username"/"—" (см. _format_manager_cars_page_reply/
    # texts.format_owner_username_button — НИКОГДА @None/None/пустая
    # кнопка), 🟢/⚪.
    manager_cars_page_options: list[tuple[int, str, str, bool]] | None = None
    manager_cars_page: int | None = None
    manager_cars_total_pages: int | None = None
    # Read-only детали ОДНОЙ строки manager-списка (см.
    # handle_manager_car_open/texts.format_manager_car_detail) —
    # manager_car_detail_page — куда вернёт "⬅️ Назад" (та же страница
    # списка, см. keyboards.py::manager_car_detail_keyboard).
    manager_car_detail_page: int | None = None

    # Manager/trusted Search (см. задачу "manager/trusted Search") — ТОЛЬКО
    # trusted_operator_user_ids, тот же смысл полей, что и у Georgian bot
    # (reader/public_bot/conversation.py::BotReply) — search_prompt/
    # search_result_shown/search_query_type/search_query/search_page/
    # search_total_pages.
    search_prompt: bool = False
    search_result_shown: bool = False
    search_query_type: str | None = None
    search_query: str | None = None
    search_page: int | None = None
    search_total_pages: int | None = None

    # Trusted-manager "🔄 Проверить авто с задолженностью" (см. задачу
    # "manual Turkey debt refresh") — debt_refresh_available прикрепляет
    # inline-кнопку (см. reader/turkey_bot/handlers.py::
    # _first_message_buttons/_send_reply — та же логика "последнему из
    # extra_texts, если они есть, иначе первому сообщению", что и у
    # show_main_menu); debt_refresh_confirm_car_count — не None ТОЛЬКО на
    # экране подтверждения "Будет проверено автомобилей: N" с [✅
    # Проверить N авто][↩️ Отмена] — ПЕРВОЕ нажатие ничего не запускает, ни
    # одного provider request. is_trusted() перепроверяется заново на
    # каждом шаге (см. handle_debt_refresh_pick/confirm/cancel).
    debt_refresh_available: bool = False
    debt_refresh_confirm_car_count: int | None = None
    # Отчёт 📊 Статистика с листанием (см. reader/turkey_bot/debt_report.py):
    # код отчёта и показанная страница — handlers строит под сообщением
    # [◀️ Назад][N / M][Вперёд ▶️] (если страниц больше одной) и кнопку
    # проверки (если debt_refresh_available).
    debt_report_id: str | None = None
    debt_list_page: int | None = None
    debt_list_total_pages: int | None = None

    # 👤 Привязка клиента (см. reader/turkey_bot/client_links.py):
    # offer_client_link — менеджеру под «🚗 … добавлен» ещё «👤 Привязать
    # клиента» (только машина, к которой можно привязать клиента);
    # manager_car_detail_car_id — кнопка «👤 Данные клиента» в деталях
    # строки manager-списка; client_link_screen — экран «👤 Данные клиента»
    # (см. ClientDataScreen); client_invite_screen — (car_id, page, логин
    # для кнопки «📨 Отправить запрос» или None, «Новая ссылка-приглашение»)
    # экран «📨 Пригласить клиента»; client_link_back — (car_id, page):
    # под ссылкой-приглашением и «запрос отправлен» только «⬅️ Назад»;
    # client_link_pick — (car_id, page, [(user_id, подпись)], pick_page,
    # total_pages); client_link_unlink_confirm — (car_id, page);
    # client_link_confirm_id — кнопки ✅/❌ приглашения у клиента;
    # outgoing_messages — сообщения в ДРУГИЕ чаты (клиенту/менеджеру),
    # отправляет handlers.py.
    offer_client_link: bool = False
    manager_car_detail_car_id: int | None = None
    client_link_screen: ClientDataScreen | None = None
    client_invite_screen: tuple[int, int, str | None, bool] | None = None
    client_link_back: tuple[int, int] | None = None
    client_link_pick: tuple[int, int, tuple[tuple[int, str], ...], int, int] | None = None
    client_link_unlink_confirm: tuple[int, int] | None = None
    client_link_confirm_id: int | None = None
    outgoing_messages: tuple[OutgoingMessage, ...] = ()

    # 🔗 Привязки без менеджера (администратор): orphan_list — (page,
    # total_pages, ((link_id, plate), ...)); orphan_confirm — (link_id,
    # action, manager_id, token); orphan_picker — (link_id, ((manager_id,
    # подпись), ...)).
    orphan_list: tuple[int, int, tuple[tuple[int, str], ...]] | None = None
    # orphan_confirm — (link_id, action, manager_id, token, back_callback);
    # orphan_picker — (link_id, ((manager_id, подпись), ...), action, back_callback);
    # admin_link_search — ((link_id, plate), ...) активные привязки под результатами поиска.
    orphan_confirm: tuple[int, str, int | None, str, bytes] | None = None
    orphan_picker: tuple[int, tuple[tuple[int, str], ...], str, bytes] | None = None
    admin_link_search: tuple[tuple[int, str], ...] | None = None

    # False — без предпросмотра ссылок (в подсказке ввода Telegram есть
    # «t.me/username», Telegram показал бы под ней карточку чужого аккаунта).
    link_preview: bool = True


class ConversationController:
    def __init__(
        self,
        conversation_state_repository: TurkeyConversationStateRepository,
        garage_repository: TurkeyUserCarsRepository,
        run_repository: TurkeyCheckRunRepository,
        subscription_repository: TurkeyMonitoringSubscriptionRepository,
        statistics_service: TurkeyStatisticsService,
        check_service: UnifiedTurkeyCheckService,
        *,
        trusted_operator_user_ids: frozenset[int] = frozenset(),
        tz: ZoneInfo = _DEFAULT_TZ,
        payment_help_contact_username: str = "tplgee",
        debt_refresh_service: TurkeyDebtRefreshService | None = None,
        client_link_service: TurkeyClientLinkService | None = None,
        admin_user_ids: frozenset[int] = frozenset(),
        gib_scheduled_only: bool = False,
    ):
        self._states = conversation_state_repository
        self._garage = garage_repository
        self._runs = run_repository
        self._subscriptions = subscription_repository
        self._statistics = statistics_service
        self._check_service = check_service
        self._trusted_operator_user_ids = frozenset(trusted_operator_user_ids)
        self._tz = tz
        self._payment_help_contact_username = payment_help_contact_username
        # None — как и everywhere в проекте (см. Georgian bot
        # SubscriptionService/OwnerUsernameResolverLike) — означает "фичи
        # 🔄 Проверить авто с задолженностью вообще нет в этой сборке"
        # (кнопка не показывается, см. handle_statistics). Существующие
        # вызовы ConversationController(...) без этого параметра (тесты)
        # продолжают работать бит в бит как раньше.
        self._debt_refresh = debt_refresh_service
        # None — привязки клиентов в этой сборке нет (кнопки не показываются).
        self._client_links = client_link_service
        # Администраторы бота (fine_monitor.allowed_user_ids — тот же список,
        # что и fine-admin у грузинского бота): решают судьбу привязок,
        # которыми не может управлять ни один менеджер.
        self._admin_user_ids = frozenset(admin_user_ids)
        # Одноразовые токены подтверждений: (admin, link_id) -> (action, manager_id, token).
        self._orphan_tokens: dict[tuple[int, int], tuple[str, int | None, str]] = {}
        # True (production, см. main.py) — GİB запрашивается только плановой
        # очередью: «🔎 Проверить сейчас» GİB не запрашивает и показывает
        # последний сохранённый результат с датой успешной проверки.
        self._gib_scheduled_only = gib_scheduled_only
        # Отчёты 📊 Статистика для листания (см. reader/turkey_bot/debt_report.py).
        self._debt_reports = DebtReportStore()

    def _debt_cta_buttons(self) -> tuple[tuple[str, str], ...]:
        """Та же destination (payment_help_contact_username), что и
        раньше (см. design report п.14 — конфигурация контакта не
        менялась)."""
        url = f"https://t.me/{self._payment_help_contact_username}"
        return (("💳 Оплатить в рублях", url), ("🚗 ОСАГО Турции", url))

    def _is_trusted(self, telegram_user_id: int) -> bool:
        return telegram_user_id in self._trusted_operator_user_ids

    def reset_conversation(self, chat_id: int) -> None:
        """Вход в диалог с оператором: незавершённый шаг сбрасывается."""
        self._states.clear(chat_id)

    def drop_client_data_step(self, chat_id: int) -> None:
        """Любая другая кнопка (inline или главного меню) закрывает ввод имени/
        Telegram «👤 Данных клиента»: текст, набранный потом, не должен попасть
        к машине, которую менеджер уже покинул, и не должен стать новой машиной
        (шаг заменяется меткой закрытого ввода, см. handle_text). Другие шаги
        не трогаются; ✏️/🔗 открывают ввод заново."""
        state = self._states.get(chat_id)
        if state is not None and state.step in _CLIENT_DATA_STEPS:
            self._close_client_data_input(chat_id, state)

    def _close_client_data_input(self, chat_id: int, state: ConversationState) -> None:
        self._states.set(
            chat_id, telegram_user_id=state.telegram_user_id, step=_STEP_CLIENT_DATA_CLOSED, payload=state.payload,
        )

    def is_admin(self, telegram_user_id: int) -> bool:
        """Администратор бота — «🔗 Привязки без менеджера» (только если
        привязки клиентов есть в этой сборке)."""
        return self._client_links is not None and telegram_user_id in self._admin_user_ids

    def is_trusted(self, telegram_user_id: int) -> bool:
        """Публичная обёртка — нужна reader/turkey_bot/handlers.py,
        чтобы решить, показывать ли STATISTICS_LABEL/STOP_MONITORING_LABEL
        в главном меню (см. reader/turkey_bot/keyboards.py::
        main_menu_keyboard)."""
        return self._is_trusted(telegram_user_id)

    # ---- Верхнеуровневый роутинг ----

    async def handle_text(self, text: str, *, chat_id: int, telegram_user_id: int) -> BotReply:
        stripped = text.strip()
        lowered = stripped.lower()

        if lowered.startswith("/start ") and len(stripped.split()) == 2:
            # Deep link t.me/<bot>?start=<payload> — приглашение клиента;
            # любой другой payload — обычный /start.
            self._states.clear(chat_id)
            payload = stripped.split()[1]
            if self._client_links is not None and payload.startswith(INVITE_PAYLOAD_PREFIX):
                return self._handle_invite_start(payload[len(INVITE_PAYLOAD_PREFIX):], telegram_user_id=telegram_user_id)
            return BotReply(text=texts.WELCOME_TEXT, show_main_menu=True)

        if lowered == "/start":
            self._states.clear(chat_id)
            return BotReply(text=texts.WELCOME_TEXT, show_main_menu=True)

        if lowered == "/cancel":
            return await self.handle_cancel(chat_id=chat_id, telegram_user_id=telegram_user_id)

        if stripped in _MAIN_MENU_LABELS:
            self.drop_client_data_step(chat_id)

        if stripped == texts.ADD_CAR_LABEL:
            return self.handle_add_car_start(chat_id=chat_id, telegram_user_id=telegram_user_id)

        if stripped == texts.MY_CARS_LABEL:
            # Manager/trusted-operator видит ВСЕ автомобили ВСЕХ
            # пользователей (см. задачу "Реализуем manager/trusted 'Мои
            # автомобили' для Turkey bot", референс — Georgian bot
            # _handle_menu_label) — обычный пользователь получает
            # handle_my_cars() БЕЗ ИЗМЕНЕНИЙ, как и раньше.
            if self._is_trusted(telegram_user_id):
                return self._format_manager_cars_page_reply(0)
            return self.handle_my_cars(chat_id=chat_id, telegram_user_id=telegram_user_id)

        if stripped == texts.CHECK_NOW_LABEL:
            return self.handle_check_now_start(chat_id=chat_id, telegram_user_id=telegram_user_id)

        if stripped == texts.STATISTICS_LABEL and self._is_trusted(telegram_user_id):
            return self.handle_statistics(chat_id=chat_id)

        if stripped == texts.STOP_MONITORING_LABEL and self._is_trusted(telegram_user_id):
            return self.handle_stop_monitoring(chat_id=chat_id)

        if stripped == texts.ORPHAN_LINKS_LABEL and self.is_admin(telegram_user_id):
            self._states.clear(chat_id)
            return self._orphan_list_reply(0)

        if stripped == texts.ADMIN_LINK_SEARCH_LABEL and self.is_admin(telegram_user_id):
            self._states.set(chat_id, telegram_user_id=telegram_user_id, step=_STEP_AWAITING_ADMIN_LINK_PLATE)
            return BotReply(text=texts.ADMIN_LINK_SEARCH_PROMPT, show_cancel_button=True)

        if stripped == texts.SEARCH_LABEL and self._is_trusted(telegram_user_id):
            return self.handle_search_start(chat_id=chat_id, telegram_user_id=telegram_user_id)

        if stripped == texts.HELP_LABEL:
            return self.handle_help(chat_id=chat_id)

        if stripped == texts.GEORGIAN_BOT_LINK_LABEL:
            return self.handle_georgian_bot_link(chat_id=chat_id)

        if stripped == texts.OSAGO_TR_LABEL:
            return self.handle_osago_tr_link(chat_id=chat_id)

        state = self._states.get(chat_id)
        if state is not None and state.step == _STEP_AWAITING_NEW_CAR_PLATE:
            return await self._handle_new_car_plate(
                stripped, chat_id=chat_id, telegram_user_id=telegram_user_id,
            )

        if state is not None and state.step == _STEP_AWAITING_SEARCH_QUERY:
            return self._handle_search_query_input(
                stripped, chat_id=chat_id, telegram_user_id=telegram_user_id,
            )

        if state is not None and state.step == _STEP_AWAITING_ADMIN_LINK_PLATE:
            if not self.is_admin(telegram_user_id):
                self._states.clear(chat_id)
                return BotReply(text=texts.UNKNOWN_BUTTON_TEXT, show_main_menu=True)
            plate = normalize_plate(stripped)
            if plate is None:
                return BotReply(text=texts.INVALID_PLATE_TEXT, show_cancel_button=True)
            self._states.clear(chat_id)
            return self._link_search_reply(plate)

        if state is not None and state.step in _CLIENT_DATA_STEPS:
            return self._handle_client_data_input(
                stripped, state, chat_id=chat_id, telegram_user_id=telegram_user_id,
            )

        if state is not None and state.step == _STEP_CLIENT_DATA_CLOSED:
            # Ввод «👤 Данных клиента» закрыт другой кнопкой или истёк, а текст
            # набран в его старую подсказку: имя «Ahmet 007» или логин
            # «Client007» не сохраняются и не становятся машиной. Подсказка —
            # один раз; метка старше 15 минут ничего не перехватывает.
            self._states.clear(chat_id)
            if not self._client_data_step_expired(state):
                return BotReply(text=texts.CLIENT_DATA_INPUT_CLOSED_TEXT, show_main_menu=True)

        # Голый ввод номера БЕЗ предварительного нажатия "➕ Добавить авто"
        # (см. design report: тот же принцип "bare plate still works",
        # что и в старом UX) — трактуется как то же "добавить автомобиль".
        return await self._handle_new_car_plate(
            stripped, chat_id=chat_id, telegram_user_id=telegram_user_id,
        )

    async def handle_cancel(self, *, chat_id: int, telegram_user_id: int | None = None) -> BotReply:
        state = self._states.get(chat_id)
        self._states.clear(chat_id)
        if state is None:
            return BotReply(text=texts.NOTHING_TO_CANCEL_TEXT, show_main_menu=True)
        if state.step in _CLIENT_DATA_STEPS or state.step == _STEP_CLIENT_DATA_CLOSED:
            # «❌ Отмена» под подсказкой ввода — и после того, как другая
            # кнопка этот ввод уже закрыла.
            return self._client_data_cancelled(
                state, telegram_user_id=telegram_user_id if telegram_user_id is not None else state.telegram_user_id,
            )
        return BotReply(text=texts.CANCEL_CONFIRM_TEXT, show_main_menu=True)

    def _client_data_cancelled(self, state: ConversationState, *, telegram_user_id: int) -> BotReply:
        """«❌ Отмена» под вводом имени/Telegram: шаг уже закрыт — назад к
        «👤 Данные клиента» этой машины; главное меню — вторым сообщением
        (одно сообщение не несёт inline-кнопки экрана и меню сразу)."""
        car_id, page = self._client_data_payload(state)
        car = self._link_anchor(car_id) if self._is_trusted(telegram_user_id) and car_id is not None else None
        if car is None:
            return BotReply(text=texts.CLIENT_DATA_INPUT_CANCELLED_TEXT, show_main_menu=True)
        screen = self._client_link_screen(car, page, notice=texts.CLIENT_DATA_INPUT_CANCELLED_TEXT)
        return replace(screen, extra_texts=(texts.MAIN_MENU_TEXT,), show_main_menu=True)

    # ---- ➕ Добавить авто (см. design report п.2) ----

    def handle_add_car_start(self, *, chat_id: int, telegram_user_id: int) -> BotReply:
        self._states.set(
            chat_id, telegram_user_id=telegram_user_id, step=_STEP_AWAITING_NEW_CAR_PLATE,
        )
        return BotReply(text=texts.ASK_PLATE_FOR_NEW_CAR_TEXT, show_cancel_button=True)

    async def _handle_new_car_plate(
        self, raw_plate: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        plate = normalize_plate(raw_plate)
        if plate is None:
            self._states.set(
                chat_id, telegram_user_id=telegram_user_id, step=_STEP_AWAITING_NEW_CAR_PLATE,
            )
            return BotReply(text=texts.INVALID_PLATE_TEXT, show_cancel_button=True)

        self._states.clear(chat_id)
        already_existed = self._garage.get_owned_car_by_number(telegram_user_id, plate) is not None
        car = self._garage.add_car(telegram_user_id=telegram_user_id, car_number=plate)

        template = texts.CAR_ALREADY_EXISTS_TEMPLATE if already_existed else texts.CAR_ADDED_TEMPLATE
        # WELCOME_TEXT обещает: бот предложит проверить автомобиль и включить
        # мониторинг — «▶️», пока мониторинг этого пользователя выключен.
        offer_monitoring = self._can_enable_monitoring(car, telegram_user_id=telegram_user_id)
        return BotReply(
            text=template.format(plate=plate),
            check_now_confirmation_car_id=car.id,
            offer_monitoring_car_id=car.id if offer_monitoring else None,
            # Только машина, к которой можно привязать клиента (своя строка
            # менеджера, не пришедшая привязкой, см. _link_anchor).
            offer_client_link=self._link_anchor(car.id) is not None,
        )

    # ---- 🚗 Мои автомобили / 🔎 Проверить сейчас (адаптация car-centric
    # UX Georgian bot, см. задачу "Адаптация car-centric UX Georgian bot"
    # п.1-п.9) ----

    def _monitoring_map(self, cars: tuple[TurkeyUserCar, ...], *, telegram_user_id: int) -> dict[int, bool]:
        """ВСЕГДА читает РЕАЛЬНОЕ состояние turkey_monitoring_subscriptions
        (см. задачу п.1: "Не хранить ON/OFF отдельно как UI-state") — ни
        ConversationController, ни BotReply не кэшируют это между
        вызовами."""
        return {car.id: self._car_monitoring_state(car, telegram_user_id=telegram_user_id)[0] for car in cars}

    def _car_monitoring_state(self, car: TurkeyUserCar, *, telegram_user_id: int) -> tuple[bool, bool]:
        """(мониторинг для пользователя включён, машина привязана к нему
        менеджером). Привязанному клиенту уведомления идут из проверки
        машины менеджера (см. client_links.py) — для него это тоже «ON»."""
        subscription = self._subscriptions.get(telegram_user_id=telegram_user_id, plate=car.car_number)
        own_active = subscription is not None and subscription.active
        if self._client_links is None:
            return own_active, False
        link, linked_on = self._client_links.client_view(telegram_user_id=telegram_user_id, plate=car.car_number)
        return own_active or linked_on, link is not None

    def _can_enable_monitoring(self, car: TurkeyUserCar, *, telegram_user_id: int) -> bool:
        """«▶️ Включить мониторинг» действительно включит мониторинг этому
        пользователю: сейчас он выключен, а привязанному клиенту кнопка
        только снимает заглушку привязки — это включает уведомления, лишь
        когда мониторинг менеджера включён (см. _enable_monitoring)."""
        monitoring_active, linked = self._car_monitoring_state(car, telegram_user_id=telegram_user_id)
        if monitoring_active:
            return False
        return not linked or self._client_links.any_anchor_monitoring_active(
            telegram_user_id=telegram_user_id, plate=car.car_number,
        )

    def handle_my_cars(self, *, chat_id: int, telegram_user_id: int) -> BotReply:
        self._states.clear(chat_id)
        cars = tuple(self._garage.list_cars(telegram_user_id))
        if not cars:
            return BotReply(text=texts.EMPTY_MY_CARS_TEXT, show_main_menu=True)

        return BotReply(
            text=texts.MY_CARS_HEADER, my_cars=cars, is_check_picker=False,
            my_cars_monitoring_active=self._monitoring_map(cars, telegram_user_id=telegram_user_id),
        )

    def handle_check_now_start(self, *, chat_id: int, telegram_user_id: int) -> BotReply:
        self._states.clear(chat_id)
        cars = tuple(self._garage.list_cars(telegram_user_id))
        if not cars:
            return BotReply(text=texts.EMPTY_MY_CARS_TEXT, show_main_menu=True)
        return BotReply(text=texts.MY_CARS_LABEL, my_cars=cars, is_check_picker=True)

    # ---- manager/trusted-operator "🚗 Мои автомобили" (см. задачу
    # "Реализуем manager/trusted 'Мои автомобили' для Turkey bot",
    # референс — Georgian bot _format_trusted_tasks_page_reply/
    # handle_trusted_tasks_page/handle_trusted_task_open/
    # handle_trusted_task_toggle) — is_trusted() перепроверяется ЗАНОВО на
    # КАЖДОМ из трёх методов ниже (вход через меню клампит это один раз,
    # но pagination/open/toggle callback'и приходят НАПРЯМУЮ из Telegram —
    # см. задачу п.8.H: "проверка trusted должна быть не только при входе
    # через меню, но и на manager pagination/action callbacks", тот же
    # authorization-инвариант, что и везде в проекте: callback_data
    # публичен и НЕ является доказательством авторизации сам по себе). ----

    def _owner_username_display(self, telegram_user_id: int) -> str | None:
        """Auto-captured username владельца ОДНОЙ строки manager-списка —
        см. задачу п.4/п.5: "Username получать из turkey_bot_known_users
        по telegram_user_id ВЛАДЕЛЬЦА машины" (car.telegram_user_id, а НЕ
        telegram_user_id менеджера, см. _format_manager_cars_page_reply
        ниже, где именно car.telegram_user_id сюда передаётся) — ТА ЖЕ
        актуальная запись, что обновляется на каждое сообщение владельца
        боту (см. reader/turkey_bot/handlers.py::_record_known_user), а не
        историческое значение откуда-либо ещё."""
        return self._statistics.get_known_username(telegram_user_id)

    def _format_manager_cars_page_reply(self, page: int) -> BotReply:
        """Manager-facing "🚗 Мои автомобили" — ОДНА страница ВСЕХ строк
        turkey_bot_user_cars, ЛЮБОГО владельца, БЕЗ dedup по car_number
        (см. задачу п.2: "если один и тот же автомобиль добавлен разными
        пользователями, manager должен видеть отдельные строки"). page —
        ЛЮБОЕ int (форматированный/устаревший callback — см. задачу
        п.8.G) — клампится здесь же, тот же приём, что и у Georgian bot
        _format_trusted_tasks_page_reply."""
        total = self._garage.count_all()
        if total == 0:
            return BotReply(text=texts.MANAGER_CARS_EMPTY_TEXT)

        total_pages = -(-total // _MANAGER_CARS_PAGE_SIZE)  # ceil division
        page = max(0, min(page, total_pages - 1))
        cars = self._garage.list_all_page(
            offset=page * _MANAGER_CARS_PAGE_SIZE, limit=_MANAGER_CARS_PAGE_SIZE,
        )

        options = []
        for car in cars:
            username = self._owner_username_display(car.telegram_user_id)
            owner_display = texts.format_owner_username_button(username)
            subscription = self._subscriptions.get(
                telegram_user_id=car.telegram_user_id, plate=car.car_number,
            )
            monitoring_active = subscription is not None and subscription.active
            options.append((car.id, car.car_number, owner_display, monitoring_active))

        return BotReply(
            text=texts.format_manager_cars_page(page=page, total_pages=total_pages),
            manager_cars_page_options=options,
            manager_cars_page=page,
            manager_cars_total_pages=total_pages,
        )

    def handle_manager_cars_page(self, page: int, *, telegram_user_id: int) -> BotReply | None:
        """Навигация ◀️/индикатор/▶️ — None, только если telegram_user_id
        НЕ trusted (см. задачу п.8.H) — сам page не может быть
        "невалидным", клампится в _format_manager_cars_page_reply."""
        if not self._is_trusted(telegram_user_id):
            return None
        return self._format_manager_cars_page_reply(page)

    def handle_manager_car_open(self, car_id: int, page: int, *, telegram_user_id: int) -> BotReply | None:
        """Левая кнопка строки — read-only детали (см.
        texts.format_manager_car_detail) — None, если НЕ trusted ИЛИ
        car_id не существует (тот же принцип, что и handle_car_open, но
        БЕЗ ownership-фильтра — get_any_car(), см. задачу: менеджер должен
        видеть чужие машины)."""
        if not self._is_trusted(telegram_user_id):
            return None
        car = self._garage.get_any_car(car_id)
        if car is None:
            return None

        username = self._owner_username_display(car.telegram_user_id)
        subscription = self._subscriptions.get(
            telegram_user_id=car.telegram_user_id, plate=car.car_number,
        )
        monitoring_active = subscription is not None and subscription.active
        text = texts.format_manager_car_detail(
            car, owner_username=username, monitoring_active=monitoring_active,
        )
        anchor = self._link_anchor(car.id)
        if anchor is not None:
            text = "\n".join([text, *self._client_link_status_lines(anchor)])
        return BotReply(
            text=text,
            manager_car_detail_page=page,
            manager_car_detail_car_id=anchor.id if anchor is not None else None,
        )

    def handle_manager_car_toggle(self, car_id: int, page: int, *, telegram_user_id: int) -> BotReply | None:
        """Правая кнопка строки — переключает мониторинг НАПРЯМУЮ (см.
        задачу п.6: "сохрани существующую Turkey семантику monitoring/
        status" — тот же прямой toggle без промежуточного экрана, что и
        self-service _enable_monitoring/_disable_monitoring, никакого
        нового "выбора периода" — Turkey monitoring бессрочен). Действует
        от имени ВЛАДЕЛЬЦА (car.telegram_user_id/car.telegram_user_id как
        chat_id — приватный чат с ботом, chat_id == user_id, тот же
        инвариант, что и во всей остальной Turkey-схеме), НЕ от имени
        менеджера — см. задачу п.5: "не подменять owner вызывающим manager
        user_id". Возвращает ТУ ЖЕ страницу списка с уже обновлённым
        статусом. None — НЕ trusted ИЛИ car_id не существует."""
        if not self._is_trusted(telegram_user_id):
            return None
        car = self._garage.get_any_car(car_id)
        if car is None:
            return None

        if self._client_links is not None and self._client_links.links.active_links_for_client(
            car.telegram_user_id, car.car_number,
        ):
            # Машина клиента пришла привязкой: её проверяет мониторинг машины
            # менеджера. Своя подписка клиенту дала бы вторую проверку номера.
            reply = self._format_manager_cars_page_reply(page)
            return replace(reply, text=f"{texts.CLIENT_LINK_TOGGLE_REFUSED_TEXT}\n\n{reply.text}")
        subscription = self._subscriptions.get(
            telegram_user_id=car.telegram_user_id, plate=car.car_number,
        )
        if subscription is not None and subscription.active:
            self._subscriptions.disable(telegram_user_id=car.telegram_user_id, plate=car.car_number)
        else:
            next_check_at = next_monitoring_slot(datetime.now(timezone.utc))
            self._subscriptions.enable(
                telegram_user_id=car.telegram_user_id, telegram_chat_id=car.telegram_user_id,
                plate=car.car_number, next_check_at=next_check_at,
            )
        return self._format_manager_cars_page_reply(page)

    def handle_car_open(self, car_id: int, *, telegram_user_id: int) -> BotReply | None:
        """None — car_id не существует ИЛИ принадлежит другому
        пользователю (см. TurkeyUserCarsRepository.get_owned_car) —
        reader/turkey_bot/handlers.py должен показать общий
        "неизвестная кнопка" alert."""
        car = self._garage.get_owned_car(car_id, telegram_user_id=telegram_user_id)
        if car is None:
            return None
        return self._render_car_card(car, telegram_user_id=telegram_user_id)

    def handle_car_open_by_plate(self, plate: str, *, telegram_user_id: int) -> BotReply | None:
        """Используется кнопкой "🔎 Подробнее" в уведомлениях мониторинга
        (см. reader/turkey_bot/keyboards.py::
        decode_car_open_by_plate_callback) — та же ownership-проверка, что
        и handle_car_open, просто по (telegram_user_id, plate) вместо
        car_id."""
        car = self._garage.get_owned_car_by_number(telegram_user_id, plate)
        if car is None:
            return None
        return self._render_car_card(car, telegram_user_id=telegram_user_id)

    def _render_car_card(self, car: TurkeyUserCar, *, telegram_user_id: int) -> BotReply:
        monitoring_active, linked = self._car_monitoring_state(car, telegram_user_id=telegram_user_id)
        text = texts.format_car_card_text(car, monitoring_active=monitoring_active)
        if linked:
            anchor_on = self._client_links.any_anchor_monitoring_active(
                telegram_user_id=telegram_user_id, plate=car.car_number,
            )
            text = f"{text}\n{texts.CLIENT_LINK_CARD_LINE if anchor_on else texts.CLIENT_LINK_CARD_LINE_ANCHOR_OFF}"
        return BotReply(text=text, car_card=car, car_card_monitoring_active=monitoring_active)

    async def handle_car_action(
        self, action: str, car_id: int, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply | None:
        """None — car_id не существует/чужой (тот же принцип, что и
        handle_car_open) — reader/turkey_bot/handlers.py показывает
        общий "неизвестная кнопка" alert. Ownership перепроверяется здесь
        ЗАНОВО на каждый вызов (см. задачу п.9) — в том числе для
        delete_confirm/delete_cancel, даже если пользователь уже прошёл
        экран подтверждения: car_id из callback_data сам по себе ничего не
        доказывает."""
        car = self._garage.get_owned_car(car_id, telegram_user_id=telegram_user_id)
        if car is None:
            return None

        if action in ("monitor_off", "delete_prompt", "delete_confirm") and self._anchor_locked(
            car, telegram_user_id=telegram_user_id,
        ):
            card = self._render_car_card(car, telegram_user_id=telegram_user_id)
            return replace(card, text=f"{texts.CLIENT_LINK_ANCHOR_LOCKED_TEXT}\n\n{card.text}")

        if action == "check":
            return await self._run_manual_check(car, chat_id=chat_id, telegram_user_id=telegram_user_id)
        if action == "monitor_on":
            return self._enable_monitoring(car, chat_id=chat_id, telegram_user_id=telegram_user_id)
        if action == "offer_monitor_on":
            return self._enable_monitoring_from_offer(car, chat_id=chat_id, telegram_user_id=telegram_user_id)
        if action == "monitor_off":
            return self._disable_monitoring(car, telegram_user_id=telegram_user_id)
        if action == "history":
            return self._show_history(car, telegram_user_id=telegram_user_id)
        if action == "delete_prompt":
            return self._prompt_delete_car(car)
        if action == "delete_confirm":
            return self._delete_car(car, chat_id=chat_id, telegram_user_id=telegram_user_id)
        if action == "delete_cancel":
            return self._render_car_card(car, telegram_user_id=telegram_user_id)

        # Не должно достигаться — decode_car_action_callback уже
        # ограничивает action допустимым набором (см. keyboards.py).
        logger.warning("Turkey unified UX: неизвестное car action %r (car_id=%s)", action, car_id)
        return None

    async def _run_manual_check(
        self, car: TurkeyUserCar, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        """🔎 Проверить сейчас — ОДИН и тот же UnifiedTurkeyCheckService,
        что и плановый мониторинг (см. design report п.12), но БЕЗ
        change-detection/уведомлений (ручная проверка всегда просто
        показывает live-результат целиком, см.
        reader/turkey_bot/monitoring/monitoring_service.py про то,
        где именно живёт change-detection — не здесь). До 35 попыток на
        провайдера при captcha_unavailable/captcha_rejected (см.
        _MANUAL_MAX_ATTEMPTS) — вся retry-логика в check_service, здесь
        только выбор режима/лимита."""
        if self._gib_scheduled_only:
            result = await self._check_service.check(
                car.car_number, max_attempts=_MANUAL_MAX_ATTEMPTS, mode="manual",
                providers=_PROVIDERS_WITHOUT_GIB,
            )
        else:
            result = await self._check_service.check(
                car.car_number, max_attempts=_MANUAL_MAX_ATTEMPTS, mode="manual",
            )

        run_id = self._runs.save(
            result, telegram_user_id=telegram_user_id, telegram_chat_id=chat_id,
            initiator=_INITIATOR_MANUAL,
        )
        self._garage.update_last_result(
            telegram_user_id=telegram_user_id, car_number=car.car_number,
            overall_status=result.overall_status.value, total_amount=result.total_amount,
        )
        return self._result_reply(car, result, run_id, telegram_user_id=telegram_user_id, mark_shown=True)

    async def handle_result_action(
        self, action: str, car_id: int, run_id: int, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply | None:
        """«📋 Подробнее» (action "details") и «⬅️ Назад» с подробностей
        (action "result") — та же сохранённая проверка run_id, без нового
        запроса к сайтам. Владение автомобилем и право видеть проверку
        перепроверяются на каждый вызов: car_id и run_id из callback_data
        сами по себе ничего не доказывают (чужая или удалённая — None)."""
        car = self._garage.get_owned_car(car_id, telegram_user_id=telegram_user_id)
        if car is None:
            return None
        owners = self._visible_owner_ids(car.car_number, telegram_user_id=telegram_user_id)
        result = self._runs.get_run_for_users(run_id, plate=car.car_number, telegram_user_ids=owners)
        if result is None:
            return None
        return self._result_reply(
            car, result, run_id, telegram_user_id=telegram_user_id, details=action == "details", mark_shown=False,
        )

    def _result_reply(
        self, car: TurkeyUserCar, result: UnifiedCheckResult, run_id: int, *, telegram_user_id: int,
        details: bool = False, mark_shown: bool,
    ) -> BotReply:
        """Экран результата или «📋 Подробнее» одной проверки. Сохранённые
        штрафы (GİB только плановой очередью) и прошлый результат не
        ответившего KGM — те же выборки, что и раньше; mark_shown — отметить
        их показанными (только первый показ, сразу после проверки). Всё —
        не позже этой проверки: повторный показ её экрана не подставляет
        более новые данные."""
        saved_gib = None
        if self._gib_scheduled_only:
            saved = self._saved_provider_result(
                car.car_number, "gib", telegram_user_id=telegram_user_id, before=result.finished_at,
            )
            if saved is not None:
                result_id, saved_gib = saved
                if mark_shown:
                    self._mark_shown(car.car_number, "gib", result_id, telegram_user_id=telegram_user_id)
        last_known = self._last_known_for_failed(car, result, telegram_user_id=telegram_user_id, mark_shown=mark_shown)
        gib_state, offer_monitoring = self._gib_state_and_offer(car, telegram_user_id=telegram_user_id)
        has_debt = texts.unified_result_has_debt(
            result, gib_not_requested=self._gib_scheduled_only, saved_gib=saved_gib, last_known=last_known,
        )
        render = texts.format_unified_check_details if details else texts.format_unified_check_result
        return BotReply(
            text=render(
                result, gib_not_requested=self._gib_scheduled_only, saved_gib=saved_gib,
                gib_state=gib_state, next_pass=next_monitoring_slot(datetime.now(timezone.utc)),
                last_known=last_known,
            ),
            cta_buttons=self._debt_cta_buttons() if has_debt else None, show_main_menu=True, back_to_car_id=car.id,
            offer_monitoring_car_id=car.id if offer_monitoring and not details else None,
            result_screen=ResultScreen(car_id=car.id, run_id=run_id, has_debt=has_debt, details=details),
        )

    def _mark_shown(self, plate: str, provider: str, result_id: int, *, telegram_user_id: int) -> None:
        """Пользователь видит сохранённый результат провайдера (GİB или
        последний успешный Avrasya/KGM) — он входит в базу сравнения его
        мониторинга (как прежде результат его ручной проверки): первая
        плановая проверка не пришлёт виденный долг как новый. Сбой записи
        отметки не должен оставить его без ответа."""
        try:
            self._runs.mark_seen(
                telegram_user_id=telegram_user_id, plate=plate, provider=provider, provider_result_id=result_id,
            )
        except Exception:
            logger.exception("Turkey manual check: не удалось отметить показанный результат %s", provider)

    def _last_known_for_failed(
        self, car: TurkeyUserCar, result: UnifiedCheckResult, *, telegram_user_id: int, mark_shown: bool = True,
    ) -> dict[str, ProviderResultAt]:
        """Avrasya/KGM, которые в ЭТОЙ проверке не ответили (ERROR; частичный
        ответ KGM не в счёт — он показывает свои проверенные секции): их
        последний успешный результат среди проверок, которые пользователь
        вправе видеть (см. _visible_owner_ids), — с датой, как сохранённый
        GİB. Текущая проверка уже сохранена, но её ERROR сюда не попадает
        (только status != 'error'). Показанный результат — виденный."""
        last_known: dict[str, ProviderResultAt] = {}
        for provider in _LAST_KNOWN_PROVIDERS:
            current = result.provider_result(provider)
            if (
                current is None or current.status != ProviderStatus.ERROR or unchecked_sections(current)
                or is_switched_off(current)
            ):
                continue
            saved = self._saved_provider_result(
                car.car_number, provider, telegram_user_id=telegram_user_id, before=result.finished_at,
            )
            if saved is None:
                continue
            result_id, last_known[provider] = saved
            if mark_shown:
                self._mark_shown(car.car_number, provider, result_id, telegram_user_id=telegram_user_id)
        return last_known

    def _gib_state_and_offer(self, car: TurkeyUserCar, *, telegram_user_id: int) -> tuple[str, bool]:
        """(состояние GİB для того, кто смотрит, — "on" | "off" | "anchor_off",
        см. texts.format_unified_check_result; показать ли «▶️ Включить
        мониторинг» под результатом). Только чтение подписок и привязок:
        очередь GİB (turkey_gib_queue) не читается и не планируется — её
        строки не означают, что номер под мониторингом.
          - manager/trusted видит GİB номера целиком: "on" — включена своя
            подписка или любая подписка номера;
          - привязанный клиент: "on" — включён мониторинг менеджера (или своя
            подписка), иначе "anchor_off" (в том числе trusted-клиент: его
            ▶️ только снимает заглушку привязки, см. _enable_monitoring);
          - остальные: "on" — своя подписка включена, иначе "off".
        Кнопка — только если нажатие действительно включит мониторинг: своя
        машина с "off" или клиент, чья привязка заглушена при включённом
        мониторинге менеджера ("anchor_off" может включить только менеджер)."""
        plate = car.car_number
        subscription = self._subscriptions.get(telegram_user_id=telegram_user_id, plate=plate)
        own_active = subscription is not None and subscription.active
        link, receiving, anchor_on = None, False, False
        if self._client_links is not None:
            link, receiving = self._client_links.client_view(telegram_user_id=telegram_user_id, plate=plate)
            if link is not None:
                anchor_on = self._client_links.any_anchor_monitoring_active(
                    telegram_user_id=telegram_user_id, plate=plate,
                )
        plate_wide_on = self._is_trusted(telegram_user_id) and self._subscriptions.has_active_for_plate(plate)
        if own_active or anchor_on or plate_wide_on:
            state = "on"
        else:
            state = "anchor_off" if link is not None else "off"
        if link is None:
            return state, state == "off"
        return state, anchor_on and not own_active and not receiving

    def _visible_owner_ids(self, plate: str, *, telegram_user_id: int) -> tuple[int, ...] | None:
        """Чьи сохранённые проверки номера видит пользователь: свои и якорей
        его подтверждённых привязок (менеджер привязал его к этой машине).
        None — все проверки номера (manager/trusted, как в 📊 Статистике).
        Посторонний, просто добавивший номер, чужих проверок не видит."""
        if self._is_trusted(telegram_user_id):
            return None
        owners = [telegram_user_id]
        if self._client_links is not None:
            owners.extend(
                link.owner_telegram_user_id
                for link in self._client_links.links.active_links_for_client(telegram_user_id, plate)
            )
        return tuple(owners)

    def _saved_provider_result(
        self, plate: str, provider: str, *, telegram_user_id: int, before: datetime | None = None,
    ) -> tuple[int, ProviderResultAt] | None:
        """(id, результат) последнего сохранённого УСПЕШНОГО ответа провайдера
        по номеру среди проверок, которые пользователь вправе видеть (см.
        _visible_owner_ids) — только чтение, без запроса к провайдеру;
        before — не позже этого момента."""
        return self._runs.latest_successful_provider_result(
            plate, provider, telegram_user_ids=self._visible_owner_ids(plate, telegram_user_id=telegram_user_id),
            before=before,
        )

    def _enable_monitoring(
        self, car: TurkeyUserCar, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        """▶️ Включить мониторинг (см. задачу п.5) — active=True,
        next_check_at по строгому расписанию 21:00 Europe/Istanbul (см.
        next_monitoring_slot — раньше было ДВА слота, см. задачу "Change
        ONLY the scheduled Turkey fines monitoring frequency"). Карточка
        перерисовывается
        сразу с обновлённым состоянием (см. _render_car_card) — ОДНО
        сообщение, без отдельного текста-квитанции (см. задачу: "Не
        создавать новое Telegram-сообщение без необходимости... повторить
        pattern [Georgian bot edit-in-place]")."""
        link = self._client_link_of(car, telegram_user_id=telegram_user_id)
        if link is not None:
            # Привязанному клиенту — только его копия уведомлений из проверки
            # машины менеджера. Своя подписка (вторая проверка того же номера)
            # не создаётся, даже если мониторинг менеджера сейчас выключен.
            self._client_links.set_client_muted(telegram_user_id=telegram_user_id, plate=car.car_number, muted=False)
            return self._render_car_card(car, telegram_user_id=telegram_user_id)
        next_check_at = next_monitoring_slot(datetime.now(timezone.utc))
        self._subscriptions.enable(
            telegram_user_id=telegram_user_id, telegram_chat_id=chat_id,
            plate=car.car_number, next_check_at=next_check_at,
        )
        return self._render_car_card(car, telegram_user_id=telegram_user_id)

    def _enable_monitoring_from_offer(
        self, car: TurkeyUserCar, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        """«▶️ Включить мониторинг» под результатом «🔎 Проверить сейчас» или
        под «🚗 … добавлен»: тот же _enable_monitoring (одна подписка на
        пользователя и номер — UNIQUE(user, plate); привязанному клиенту —
        только снятие заглушки; повторное нажатие ничего не дублирует), но
        ответ — НОВЫМ сообщением (см. handlers.py), чтобы результат проверки
        остался на экране: квитанция + карточка автомобиля. Квитанция — только
        если мониторинг теперь действительно включён (устаревшая кнопка у
        клиента, чей менеджер тем временем выключил мониторинг, — просто
        карточка, без ложного «✅»)."""
        card = self._enable_monitoring(car, chat_id=chat_id, telegram_user_id=telegram_user_id)
        if not card.car_card_monitoring_active:
            return card
        return replace(card, text=f"{texts.MONITORING_OFFER_ENABLED_TEXT}\n\n{card.text}")

    def _disable_monitoring(self, car: TurkeyUserCar, *, telegram_user_id: int) -> BotReply:
        """⏹ Отключить мониторинг (см. задачу п.6) — только подписка
        ИМЕННО этого автомобиля (см. TurkeyMonitoringSubscriptionRepository.
        disable — UNIQUE(telegram_user_id, plate), не может затронуть чужие
        подписки)."""
        self._subscriptions.disable(telegram_user_id=telegram_user_id, plate=car.car_number)
        link = self._client_link_of(car, telegram_user_id=telegram_user_id)
        if link is not None:
            # Только уведомления ЭТОМУ клиенту — мониторинг менеджера не трогаем.
            self._client_links.set_client_muted(telegram_user_id=telegram_user_id, plate=car.car_number, muted=True)
        return self._render_car_card(car, telegram_user_id=telegram_user_id)

    def _show_history(self, car: TurkeyUserCar, *, telegram_user_id: int) -> BotReply:
        """Только проверки, которые пользователь вправе видеть (см.
        _visible_owner_ids): посторонний, добавивший тот же номер, не видит
        чужих проверок, их дат и сумм."""
        owners = self._visible_owner_ids(car.car_number, telegram_user_id=telegram_user_id)
        if owners is None:
            runs = self._runs.list_by_plate(car.car_number, limit=10)
        else:
            runs = self._runs.list_by_plate_for_users(car.car_number, owners, limit=10)
        messages = texts.format_history_messages(car.car_number, runs)
        return BotReply(
            text=messages[0], extra_texts=tuple(messages[1:]),
            show_main_menu=True, back_to_car_id=car.id,
        )

    def _prompt_delete_car(self, car: TurkeyUserCar) -> BotReply:
        """Первый шаг удаления — только показывает подтверждение, ЕЩЁ
        НИЧЕГО не удаляет (см. задачу п.7, тот же Georgian pattern —
        reader/public_bot/conversation.py::handle_my_car_delete_prompt)."""
        return BotReply(
            text=texts.format_delete_confirm_prompt(car.car_number),
            car_delete_confirm_car_id=car.id,
        )

    def _delete_car(self, car: TurkeyUserCar, *, chat_id: int, telegram_user_id: int) -> BotReply:
        """Финальный шаг — удаляет ИМЕННО этот автомобиль и его monitoring
        subscription (см. задачу п.7 — не затрагивает других
        пользователей: оба repository-метода фильтруют по
        telegram_user_id), возвращает обновлённый список "🚗 Мои
        автомобили" (тот же Georgian pattern, см.
        reader/public_bot/conversation.py::handle_my_car_delete_confirm —
        "не отдельное сообщение-квитанция, а сразу актуальный список")."""
        self._subscriptions.disable(telegram_user_id=telegram_user_id, plate=car.car_number)
        outgoing: tuple[OutgoingMessage, ...] = ()
        if self._client_links is not None:
            self._client_links.client_removed_car(telegram_user_id=telegram_user_id, plate=car.car_number)
            # Удалили машину-якорь — привязка закрывается как при отвязке.
            released = self._client_links.anchor_removed(car, closed_by=telegram_user_id)
            if released is not None:
                outgoing = (OutgoingMessage(
                    chat_id=released.client_telegram_user_id, text=texts.format_client_link_released(car.car_number),
                ),)
        self._garage.delete_car(car.id, telegram_user_id=telegram_user_id)
        reply = self.handle_my_cars(chat_id=chat_id, telegram_user_id=telegram_user_id)
        return replace(reply, outgoing_messages=outgoing) if outgoing else reply

    # ---- 👤 Привязка клиента к автомобилю (см. reader/turkey_bot/
    # client_links.py). Менеджерские действия — только trusted, car_id из
    # callback_data перепроверяется (get_any_car); ответ клиента — только
    # тот, кому адресовано приглашение. ----

    def _anchor_locked(self, car: TurkeyUserCar, *, telegram_user_id: int) -> bool:
        """Владелец машины-якоря больше не менеджер (обычный пользователь), а к
        машине привязан клиент или ждёт приглашение: ⏹ и удаление оставили бы
        клиента без уведомлений — решает администратор."""
        if self._client_links is None or self._is_trusted(telegram_user_id):
            return False
        links = self._client_links.links
        pending = links.pending_for_anchor(telegram_user_id, car.car_number)
        return links.active_for_anchor(telegram_user_id, car.car_number) is not None or (
            pending is not None and not pending.is_expired(self._client_links.now())
        )

    def _link_anchor(self, car_id: int) -> TurkeyUserCar | None:
        """Машина, к которой можно привязать клиента: своя строка менеджера
        (владелец — trusted), но не машина, которая сама пришла привязкой.
        Чужой мониторинг привязка не трогает, второй задачи не создаёт."""
        if self._client_links is None:
            return None
        car = self._garage.get_any_car(car_id)
        if car is None or not self._is_trusted(car.telegram_user_id):
            return None
        if self._client_links.links.active_for_client(car.telegram_user_id, car.car_number) is not None:
            return None
        return car

    def _client_link_of(self, car: TurkeyUserCar, *, telegram_user_id: int):
        if self._client_links is None:
            return None
        link, _ = self._client_links.client_view(telegram_user_id=telegram_user_id, plate=car.car_number)
        return link

    def _person(self, telegram_user_id: int | None) -> str:
        profile = self._client_links.profile(telegram_user_id) if telegram_user_id is not None else None
        username, first_name, last_name = profile if profile is not None else (None, None, None)
        return texts.format_link_person(username=username, first_name=first_name, last_name=last_name)

    def _client_link_state(self, car: TurkeyUserCar):
        """(активная привязка, состояние приглашения: none/pending_user/
        pending_invite/expired, приглашение)."""
        links = self._client_links.links
        active = links.active_for_anchor(car.telegram_user_id, car.car_number)
        pending = links.pending_for_anchor(car.telegram_user_id, car.car_number)
        if pending is None:
            return active, "none", None
        if pending.is_expired(self._client_links.now()):
            return active, "expired", pending
        return active, ("pending_user" if pending.invited_user_id is not None else "pending_invite"), pending

    def _client_link_status_lines(self, car: TurkeyUserCar) -> list[str]:
        """«👤 Клиент: имя» (имя вводит менеджер, может не быть) и
        «🔗 Telegram: …» (только подтверждённая привязка), плюс строка
        приглашения, если оно ждёт или истекло."""
        active, pending_state, pending = self._client_link_state(car)
        telegram = None
        if active is not None:
            profile = self._client_links.profile(active.client_telegram_user_id)
            username, first_name, last_name = profile if profile is not None else (None, None, None)
            telegram = texts.format_linked_telegram(
                username=username, first_name=first_name, last_name=last_name, linked_on=active.confirmed_at,
            )
        lines = texts.format_client_card_lines(
            display_name=self._garage.get_client_display_name(car.id), telegram=telegram,
        )
        if pending is not None:
            lines.append(texts.format_client_link_status_line(
                state=pending_state, person=self._person(pending.invited_user_id), moment=pending.expires_at,
            ))
        return lines

    def _client_link_screen(
        self, car: TurkeyUserCar, page: int, *,
        notice: str | None = None, outgoing: tuple[OutgoingMessage, ...] = (),
    ) -> BotReply:
        """«👤 Данные клиента»: имя и Telegram-контакт от менеджера (только
        показ) и привязка к боту — подтверждённая клиентом и/или приглашение."""
        active, pending_state, pending = self._client_link_state(car)
        link_lines = []
        if active is not None:
            profile = self._client_links.profile(active.client_telegram_user_id)
            username, first_name, last_name = profile if profile is not None else (None, None, None)
            link_lines.append(texts.format_client_data_active_link_line(texts.format_linked_telegram(
                username=username, first_name=first_name, last_name=last_name, linked_on=active.confirmed_at,
            )))
        if pending is not None:
            link_lines.append(texts.format_client_link_status_line(
                state=pending_state, person=self._person(pending.invited_user_id), moment=pending.expires_at,
            ))
        if not link_lines:
            link_lines.append(texts.CLIENT_DATA_NO_LINK_LINE)
        display_name = self._garage.get_client_display_name(car.id)
        contact = self._garage.get_client_telegram_username(car.id)
        # Контакт — тот самый аккаунт, что подтвердил привязку (поиск среди
        # пользователей бота — тот же, без учёта регистра, что и у «📨 Отправить
        # запрос»): строка контакта не называет привязку неподтверждённой.
        # Ожидающий запрос, истёкшее приглашение, чужой или неизвестный боту
        # логин — по-прежнему «привязка не подтверждена».
        saved_contact = self._saved_contact(car)
        contact_linked = (
            active is not None and saved_contact is not None
            and self._client_links.find_user_id_by_username(saved_contact) == active.client_telegram_user_id
        )
        text = texts.format_client_data_screen(
            car.car_number, display_name=display_name, contact=contact, link_lines=link_lines,
            contact_linked=contact_linked,
        )
        if notice:
            text = f"{notice}\n\n{text}"
        return BotReply(
            text=text,
            client_link_screen=ClientDataScreen(
                car_id=car.id, page=page, has_name=display_name is not None, has_contact=contact is not None,
                invite_pending=pending_state in ("pending_user", "pending_invite"), link_active=active is not None,
            ),
            outgoing_messages=outgoing,
        )

    def _saved_contact(self, car: TurkeyUserCar) -> str | None:
        """Сохранённый Telegram-контакт машины (только настоящий логин)."""
        return safe_telegram_username(self._garage.get_client_telegram_username(car.id))

    def _client_invite_screen(self, car: TurkeyUserCar, page: int) -> BotReply:
        """«📨 Пригласить клиента». Сохранённый контакт ищется среди
        пользователей бота в момент показа: запрос можно отправить только тому,
        кто уже писал боту (не владельцу машины и не уже привязанному клиенту).
        Этому же аккаунту запрос уже отправлен и ждёт подтверждения — кнопки
        нет (второй запрос отменил бы первый и пришёл бы клиенту ещё раз);
        истёк — кнопка снова есть. Есть подтверждённая привязка — режим замены."""
        active, pending_state, pending = self._client_link_state(car)
        contact = self._saved_contact(car)
        contact_line = None
        request_username = None
        if contact is not None:
            client_id = self._client_links.find_user_id_by_username(contact)
            if client_id is None:
                contact_line = texts.format_client_invite_contact_unknown(contact)
            elif client_id != car.telegram_user_id and (
                active is None or active.client_telegram_user_id != client_id
            ):
                if self._request_pending_for(pending_state, pending, client_id):
                    contact_line = texts.format_client_invite_contact_pending(contact, expires_at=pending.expires_at)
                else:
                    contact_line = texts.format_client_invite_contact_known(contact)
                    request_username = contact
        return BotReply(
            text=texts.format_client_invite_screen(
                car.car_number, contact_line=contact_line, replacing=active is not None,
            ),
            client_invite_screen=(car.id, page, request_username, pending_state != "none"),
        )

    @staticmethod
    def _request_pending_for(pending_state: str, pending, client_id: int) -> bool:
        """Этому аккаунту уже отправлен запрос (или он открыл ссылку-
        приглашение), и подтверждение ещё не истекло."""
        return pending_state == "pending_user" and pending.invited_user_id == client_id

    def _request_saved_contact(self, car: TurkeyUserCar, page: int, *, telegram_user_id: int) -> BotReply:
        """«📨 Отправить запрос @…»: контакт заново читается из БД и заново
        ищется среди пользователей бота (кнопка могла устареть); не нашёлся —
        снова экран приглашения со строкой «ещё не писал этому боту». Запрос
        этому же аккаунту уже ждёт подтверждения (старая кнопка, повторное
        нажатие) — ничего не отправляется: экран приглашения с этой строкой."""
        contact = self._saved_contact(car)
        client_id = self._client_links.find_user_id_by_username(contact) if contact is not None else None
        if client_id is None:
            return self._client_invite_screen(car, page)
        _active, pending_state, pending = self._client_link_state(car)
        if self._request_pending_for(pending_state, pending, client_id):
            return self._client_invite_screen(car, page)
        return self._request_client(car, page, client_id, method=METHOD_USERNAME, telegram_user_id=telegram_user_id)

    def _start_client_data_input(
        self, car: TurkeyUserCar, page: int, step: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        self._states.set(
            chat_id, telegram_user_id=telegram_user_id, step=step, payload={"car_id": car.id, "page": page},
        )
        if step == _STEP_AWAITING_CLIENT_NAME:
            return BotReply(text=texts.format_client_name_prompt(car.car_number), show_cancel_button=True)
        return BotReply(
            text=texts.format_client_telegram_prompt(car.car_number), show_cancel_button=True, link_preview=False,
        )

    def handle_client_link_action(
        self, action: str, car_id: int, page: int, extra: int | None, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply | None:
        """None — фичи нет, НЕ trusted или car_id не существует."""
        if self._client_links is None or not self._is_trusted(telegram_user_id):
            return None
        car = self._link_anchor(car_id)
        if car is None:
            return None

        if action == "screen":
            # Прочие шаги экран сбрасывает, как и раньше, а ввод «👤 Данных
            # клиента» закрывает меткой и её не стирает: текст, набранный в
            # старую подсказку после «⬅️ Назад», не станет машиной.
            self.drop_client_data_step(chat_id)
            state = self._states.get(chat_id)
            if state is not None and state.step != _STEP_CLIENT_DATA_CLOSED:
                self._states.clear(chat_id)
            return self._client_link_screen(car, page)
        if action in ("invite_screen", "replace"):
            # replace — старая «🔄 Заменить привязку»: тот же экран приглашения.
            return self._client_invite_screen(car, page)
        if action == "name":
            return self._start_client_data_input(
                car, page, _STEP_AWAITING_CLIENT_NAME, chat_id=chat_id, telegram_user_id=telegram_user_id,
            )
        if action == "name_clear":
            self._garage.set_client_display_name(car.id, None)
            return self._client_link_screen(car, page, notice=texts.CLIENT_NAME_CLEARED_TEXT)
        if action in ("telegram", "username"):
            # username — старая «✍️ Ввести @username»: теперь тот же ввод
            # Telegram-контакта, запрос клиенту не отправляется.
            return self._start_client_data_input(
                car, page, _STEP_AWAITING_CLIENT_TELEGRAM, chat_id=chat_id, telegram_user_id=telegram_user_id,
            )
        if action == "telegram_clear":
            self._garage.set_client_telegram_username(car.id, None)
            return self._client_link_screen(car, page, notice=texts.CLIENT_TELEGRAM_CLEARED_TEXT)
        if action == "request":
            return self._request_saved_contact(car, page, telegram_user_id=telegram_user_id)
        if action == "pick":
            return self._client_link_pick(car, page, extra or 0)
        if action == "pick_user":
            if extra is None or self._client_links.profile(extra) is None:
                return None
            return self._request_client(car, page, extra, method=METHOD_PICK, telegram_user_id=telegram_user_id)
        if action == "invite":
            link, url = self._client_links.create_invite(car, created_by=telegram_user_id)
            return BotReply(
                text=texts.format_client_link_invite(car.car_number, url=url, expires_at=link.expires_at),
                client_link_back=(car.id, page),
            )
        if action == "cancel":
            self._client_links.cancel_pending(car, closed_by=telegram_user_id)
            return self._client_link_screen(car, page)
        if action == "unlink":
            if self._client_links.links.active_for_anchor(car.telegram_user_id, car.car_number) is None:
                return self._client_link_screen(car, page)
            return BotReply(
                text=texts.CLIENT_LINK_UNLINK_PROMPT_TEMPLATE.format(plate=texts.format_plate_for_telegram(car.car_number)),
                client_link_unlink_confirm=(car.id, page),
            )
        if action == "unlink_yes":
            released = self._client_links.unlink(car, closed_by=telegram_user_id)
            outgoing = ()
            if released is not None:
                outgoing = (OutgoingMessage(
                    chat_id=released.client_telegram_user_id, text=texts.format_client_link_released(car.car_number),
                ),)
            return self._client_link_screen(car, page, outgoing=outgoing)
        return None

    def _client_link_pick(self, car: TurkeyUserCar, page: int, pick_page: int) -> BotReply:
        rows, pick_page, total_pages = self._client_links.pickable_users(
            pick_page, page_size=_LINK_PICK_PAGE_SIZE, exclude_ids=frozenset({car.telegram_user_id}),
        )
        if not rows:
            return self._client_link_screen(car, page, notice=texts.CLIENT_LINK_PICK_EMPTY_TEXT)
        options = tuple(
            (user_id, texts.format_link_person_button(username=username, first_name=first, last_name=last))
            for user_id, username, first, last in rows
        )
        return BotReply(
            text=f"{texts.CLIENT_LINK_PICK_LABEL} — {texts.format_plate_for_telegram(car.car_number)}",
            client_link_pick=(car.id, page, options, pick_page, total_pages),
        )

    def _request_client(
        self, car: TurkeyUserCar, page: int, client_id: int, *, method: str, telegram_user_id: int,
    ) -> BotReply:
        if client_id == car.telegram_user_id:
            return self._client_link_screen(car, page, notice=texts.CLIENT_LINK_IS_OWNER_TEXT)
        active = self._client_links.links.active_for_anchor(car.telegram_user_id, car.car_number)
        if active is not None and active.client_telegram_user_id == client_id:
            return self._client_link_screen(car, page, notice=texts.CLIENT_LINK_ALREADY_LINKED_TEXT)
        link = self._client_links.request_user(
            car, created_by=telegram_user_id, client_telegram_user_id=client_id, method=method,
        )
        person = self._person(client_id)
        return BotReply(
            text=texts.format_client_link_request_sent(car.car_number, person=person, expires_at=link.expires_at),
            client_link_back=(car.id, page),
            outgoing_messages=(OutgoingMessage(
                chat_id=client_id, text=texts.format_client_link_request(car.car_number), confirm_link_id=link.id,
                on_failure_text=texts.format_client_link_request_failed(car.car_number, person=person),
            ),),
        )

    @staticmethod
    def _client_data_payload(state: ConversationState) -> tuple[int | None, int]:
        """(car_id, page) шага ввода «👤 Данных клиента»; car_id None — payload испорчен."""
        payload = state.payload or {}
        try:
            return int(payload["car_id"]), int(payload.get("page", 0))
        except (KeyError, TypeError, ValueError):
            return None, 0

    @staticmethod
    def _client_data_step_expired(state: ConversationState) -> bool:
        updated_at = state.updated_at
        if updated_at.tzinfo is None:  # CURRENT_TIMESTAMP SQLite — UTC без пояса
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - updated_at > _CLIENT_DATA_STEP_TTL

    def _handle_client_data_input(
        self, raw_text: str, state: ConversationState, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        """Текст на шаге ввода имени/Telegram «👤 Данных клиента». Шаг старше
        15 минут закрывается без применения текста (и без добавления машины);
        вместо него — метка закрытого ввода, так что и повторённый текст не
        станет машиной. Права и машина перепроверяются на каждом вводе."""
        if self._client_data_step_expired(state):
            self._close_client_data_input(chat_id, state)
            return BotReply(text=texts.CLIENT_DATA_INPUT_EXPIRED_TEXT, show_main_menu=True)
        car_id, page = self._client_data_payload(state)
        car = self._link_anchor(car_id) if car_id is not None else None
        if (
            self._client_links is None or not self._is_trusted(telegram_user_id)
            or state.telegram_user_id != telegram_user_id or car is None
        ):
            self._states.clear(chat_id)
            return BotReply(text=texts.UNKNOWN_BUTTON_TEXT, show_main_menu=True)
        if state.step == _STEP_AWAITING_CLIENT_NAME:
            return self._handle_client_name_input(raw_text, car, page, chat_id=chat_id)
        return self._handle_client_telegram_input(raw_text, car, page, chat_id=chat_id)

    def _handle_client_name_input(self, raw_text: str, car: TurkeyUserCar, page: int, *, chat_id: int) -> BotReply:
        """Имя клиента от менеджера — только показ: не user_id, не доступ,
        уведомлений не создаёт. Ошибка — подсказка и снова ввод (шаг остаётся).
        Telegram-контакт не меняется."""
        if looks_like_telegram_login(raw_text):
            return BotReply(text=texts.CLIENT_NAME_LOOKS_LIKE_TELEGRAM_TEXT, show_cancel_button=True)
        name, error = normalize_client_name(raw_text)
        if error is not None:
            return BotReply(text=texts.CLIENT_NAME_ERROR_TEXTS[error], show_cancel_button=True)
        self._states.clear(chat_id)
        self._garage.set_client_display_name(car.id, name)
        return self._client_link_screen(car, page, notice=texts.CLIENT_NAME_SAVED_TEXT)

    def _handle_client_telegram_input(
        self, raw_text: str, car: TurkeyUserCar, page: int, *, chat_id: int,
    ) -> BotReply:
        """Telegram-контакт клиента — только сохраняется для менеджера: ни
        привязки, ни запроса, ни сообщений кому-либо, ни доступа; аккаунт может
        ни разу не писать боту. Ошибка — подсказка и снова ввод (шаг остаётся).
        Имя клиента не меняется."""
        username, error = normalize_client_telegram_username(raw_text)
        if error is not None:
            return BotReply(text=texts.CLIENT_TELEGRAM_ERROR_TEXTS[error], show_cancel_button=True)
        self._states.clear(chat_id)
        self._garage.set_client_telegram_username(car.id, username)
        return self._client_link_screen(car, page, notice=texts.format_client_telegram_saved(username))

    # ---- 🔗 Привязки без менеджера (администратор) ----

    _ORPHAN_PAGE_SIZE = 5

    def _orphan_list_reply(
        self, page: int, *, notice: str | None = None, outgoing: tuple[OutgoingMessage, ...] = (),
    ) -> BotReply:
        links = self._client_links.orphan_links()
        if not links:
            text = texts.ORPHAN_LINKS_EMPTY_TEXT
            return BotReply(text=f"{notice}\n\n{text}" if notice else text, outgoing_messages=outgoing)
        total_pages = -(-len(links) // self._ORPHAN_PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        shown = links[page * self._ORPHAN_PAGE_SIZE:(page + 1) * self._ORPHAN_PAGE_SIZE]
        blocks = [
            texts.format_orphan_block(
                plate=link.plate, client=self._person(link.client_telegram_user_id),
                former_manager=self._person(link.owner_telegram_user_id), since=link.confirmed_at,
                monitoring_active=self._client_links.anchor_monitoring_active(link),
            )
            for link in shown
        ]
        text = texts.format_orphan_list(blocks, count=len(links), page=page, total_pages=total_pages)
        return BotReply(
            text=f"{notice}\n\n{text}" if notice else text, outgoing_messages=outgoing,
            orphan_list=(page, total_pages, tuple((link.id, link.plate) for link in shown)),
        )

    def _issue_orphan_token(self, admin: int, link_id: int, action: str, manager_id: int | None) -> str:
        token = secrets.token_hex(4)
        self._orphan_tokens[(admin, link_id)] = (action, manager_id, token)
        return token

    def _take_orphan_token(self, admin: int, link_id: int, action: str, manager_id: int | None, token: str) -> bool:
        """Одноразово: токен снимается при любой попытке; верен только для
        того же администратора, привязки, действия и менеджера."""
        stored = self._orphan_tokens.pop((admin, link_id), None)
        return stored is not None and secrets.compare_digest(stored[2], token or "") and stored[:2] == (action, manager_id)

    def _link_search_reply(
        self, plate: str, *, notice: str | None = None, outgoing: tuple[OutgoingMessage, ...] = (),
    ) -> BotReply:
        """Все привязки номера (активные и ждущие подтверждения, у любых
        владельцев): клиент, ответственный менеджер и действует ли он,
        мониторинг его машины. Действия — только для активных привязок."""
        links = self._client_links.links.links_for_plate(plate)
        if not links:
            text = texts.format_admin_link_search_empty(plate)
            return BotReply(text=f"{notice}\n\n{text}" if notice else text, outgoing_messages=outgoing)
        now = self._client_links.now()
        blocks = []
        for link in links:
            subscription = self._subscriptions.get(telegram_user_id=link.owner_telegram_user_id, plate=link.plate)
            status = "active" if link.status == "active" else ("expired" if link.is_expired(now) else "pending")
            blocks.append(texts.format_admin_link_block(
                plate=link.plate, status=status,
                moment=link.confirmed_at if status == "active" else link.expires_at,
                client=self._person(link.client_telegram_user_id) if status == "active" else None,
                invited=self._person(link.invited_user_id) if link.invited_user_id is not None else None,
                manager=self._person(link.owner_telegram_user_id),
                manager_active=self._client_links.is_manager(link.owner_telegram_user_id),
                monitoring_active=subscription is not None and subscription.active,
            ))
        text = texts.format_admin_link_search(plate, blocks)
        return BotReply(
            text=f"{notice}\n\n{text}" if notice else text, outgoing_messages=outgoing,
            admin_link_search=tuple((link.id, link.plate) for link in links if link.status == "active"),
        )

    def handle_admin_link_search_results(self, plate: str, *, telegram_user_id: int) -> BotReply | None:
        if not self.is_admin(telegram_user_id):
            return None
        return self._link_search_reply(plate)

    def handle_orphan_action(
        self, action: str, first: int, extra: int | None, token: str | None, *, telegram_user_id: int,
    ) -> BotReply | None:
        """None — не администратор (права перепроверяются на каждом нажатии).
        Действия с префиксом s_ — из «🔎 Найти привязку по номеру»: любая
        активная привязка (в т.ч. действующего менеджера), после действия —
        снова результаты поиска; без префикса — только привязки без менеджера."""
        if not self.is_admin(telegram_user_id):
            return None
        admin = telegram_user_id
        if action == "list":
            return self._orphan_list_reply(first)
        search = action.startswith("s_")
        base = action[2:] if search else action
        prefix = "s_" if search else ""
        link_id = first
        link = self._client_links.links.get(link_id)
        if link is None:
            return self._orphan_list_reply(0, notice=texts.ORPHAN_REFUSAL_TEXTS["gone"])
        client = self._person(link.client_telegram_user_id)
        require_orphan = not search

        def back(notice: str | None = None, outgoing: tuple[OutgoingMessage, ...] = ()) -> BotReply:
            if search:
                return self._link_search_reply(link.plate, notice=notice, outgoing=outgoing)
            return self._orphan_list_reply(0, notice=notice, outgoing=outgoing)

        back_data = encode_admin_search_results_callback(link.plate) if search else encode_orphan_callback("list", 0)

        if base == "disable":
            refusal = self._client_links.transfer_plan(link_id, new_owner=admin, require_orphan=require_orphan).status
            if refusal in ("gone", "not_orphan"):
                return back(texts.ORPHAN_REFUSAL_TEXTS[refusal])
            action_yes = f"{prefix}disable_yes"
            return BotReply(
                text=texts.format_orphan_disable_prompt(plate=link.plate, client=client),
                orphan_confirm=(link_id, action_yes, None,
                                self._issue_orphan_token(admin, link_id, action_yes, None), back_data),
            )
        if base == "disable_yes":
            if not self._take_orphan_token(admin, link_id, action, None, token):
                return back(texts.ORPHAN_STALE_TEXT)
            owner_was_manager = self._client_links.is_manager(link.owner_telegram_user_id)
            outcome = self._client_links.disable_orphan(link_id, closed_by=admin, require_orphan=require_orphan)
            if outcome.status != "disabled":
                return back(texts.ORPHAN_REFUSAL_TEXTS[outcome.status])
            outgoing = [OutgoingMessage(chat_id=link.client_telegram_user_id,
                                        text=texts.format_client_link_released(link.plate))]
            if owner_was_manager and link.owner_telegram_user_id != admin:
                outgoing.append(OutgoingMessage(chat_id=link.owner_telegram_user_id, text=texts.format_admin_link_owner_notice(
                    link.plate, client=client, transferred=False, moved=False,
                )))
            return back(texts.format_orphan_disabled(link.plate), tuple(outgoing))
        if base == "transfer":
            managers = sorted(
                self._trusted_operator_user_ids - {link.client_telegram_user_id, link.owner_telegram_user_id}
            )
            if not managers:
                return back(texts.ORPHAN_NO_MANAGERS_TEXT)
            options = []
            for manager_id in managers:
                profile = self._client_links.profile(manager_id)
                username, first_name, last_name = profile if profile is not None else (None, None, None)
                label = texts.format_link_person_button(username=username, first_name=first_name, last_name=last_name)
                options.append((manager_id, label if profile is not None else f"Менеджер {manager_id}"))
            return BotReply(
                text=f"👤 Кому передать привязку {texts.format_plate_for_telegram(link.plate)}?",
                orphan_picker=(link_id, tuple(options), f"{prefix}transfer_to", back_data),
            )
        if base == "transfer_to":
            plan = self._client_links.transfer_plan(link_id, new_owner=extra, require_orphan=require_orphan)
            if plan.status not in ("reanchored", "moved"):
                return back(texts.ORPHAN_REFUSAL_TEXTS[plan.status])
            action_yes = f"{prefix}transfer_yes"
            current_owner = (
                self._person(link.owner_telegram_user_id)
                if self._client_links.is_manager(link.owner_telegram_user_id) else None
            )
            return BotReply(
                text=texts.format_orphan_transfer_prompt(
                    plate=link.plate, client=client, manager=self._person(extra), moved=plan.status == "moved",
                    current_owner=current_owner,
                ),
                orphan_confirm=(link_id, action_yes, extra,
                                self._issue_orphan_token(admin, link_id, action_yes, extra), back_data),
            )
        if base == "transfer_yes":
            if not self._take_orphan_token(admin, link_id, action, extra, token):
                return back(texts.ORPHAN_STALE_TEXT)
            owner_was_manager = self._client_links.is_manager(link.owner_telegram_user_id)
            outcome = self._client_links.transfer_orphan(link_id, new_owner=extra, require_orphan=require_orphan)
            if outcome.status not in ("reanchored", "moved"):
                return back(texts.ORPHAN_REFUSAL_TEXTS[outcome.status])
            outgoing = [OutgoingMessage(chat_id=extra, text=texts.format_orphan_transfer_notice(link.plate, client=client))]
            if owner_was_manager and link.owner_telegram_user_id != admin:
                outgoing.append(OutgoingMessage(chat_id=link.owner_telegram_user_id, text=texts.format_admin_link_owner_notice(
                    link.plate, client=client, transferred=True, moved=outcome.status == "moved",
                )))
            return back(
                texts.format_orphan_transferred(
                    link.plate, manager=self._person(extra), monitoring_active=outcome.monitoring_active,
                ),
                tuple(outgoing),
            )
        return None

    _LINK_ERROR_TEXTS = {
        "invalid": texts.CLIENT_LINK_INVALID_TEXT,
        "expired": texts.CLIENT_LINK_EXPIRED_TEXT,
        "not_for_you": texts.CLIENT_LINK_NOT_FOR_YOU_TEXT,
        "own_car": texts.CLIENT_LINK_OWN_CAR_TEXT,
    }

    def _handle_invite_start(self, token: str, *, telegram_user_id: int) -> BotReply:
        outcome = self._client_links.open_invite(token, telegram_user_id=telegram_user_id)
        if outcome.status != "ok":
            return BotReply(text=self._LINK_ERROR_TEXTS[outcome.status], show_main_menu=True)
        return BotReply(
            text=texts.format_client_link_request(outcome.link.plate), client_link_confirm_id=outcome.link.id,
        )

    def handle_client_link_answer(self, link_id: int, confirm: bool, *, telegram_user_id: int) -> BotReply | None:
        """✅/❌ клиента под приглашением. None — фичи нет."""
        if self._client_links is None:
            return None
        if not confirm:
            outcome = self._client_links.decline(link_id, telegram_user_id=telegram_user_id)
            if outcome.status != "ok":
                return BotReply(text=self._LINK_ERROR_TEXTS.get(outcome.status, texts.CLIENT_LINK_INVALID_TEXT),
                                show_main_menu=True)
            link = outcome.link
            return BotReply(
                text=texts.CLIENT_LINK_DECLINED_TEXT, show_main_menu=True,
                outgoing_messages=(OutgoingMessage(
                    chat_id=link.created_by, text=texts.format_client_link_manager_notice(
                        link.plate, person=self._person(telegram_user_id), confirmed=False,
                    ),
                ),),
            )

        outcome = self._client_links.confirm(link_id, telegram_user_id=telegram_user_id)
        if outcome.status not in ("ok", "already"):
            return BotReply(text=self._LINK_ERROR_TEXTS.get(outcome.status, texts.CLIENT_LINK_INVALID_TEXT),
                            show_main_menu=True)
        link, car = outcome.link, outcome.client_car
        if car is None:
            return BotReply(text=texts.CLIENT_LINK_INVALID_TEXT, show_main_menu=True)
        monitoring_active, _ = self._car_monitoring_state(car, telegram_user_id=telegram_user_id)
        latest = self._runs.get_latest_reliable_run_for_plate(link.plate)
        outgoing: list[OutgoingMessage] = []
        if outcome.status == "ok":
            outgoing.append(OutgoingMessage(
                chat_id=link.created_by, text=texts.format_client_link_manager_notice(
                    link.plate, person=self._person(telegram_user_id), confirmed=True,
                ),
            ))
            replaced = outcome.replaced
            if replaced is not None and replaced.client_telegram_user_id not in (None, telegram_user_id):
                outgoing.append(OutgoingMessage(
                    chat_id=replaced.client_telegram_user_id, text=texts.format_client_link_released(link.plate),
                ))
        # Клиент мог прийти по ссылке и ещё не видеть меню — второе сообщение
        # с главным меню («📋 Мои авто»).
        return BotReply(
            text=texts.format_client_link_confirmed(
                link.plate, latest=latest, monitoring_active=monitoring_active,
            ),
            car_card=car, car_card_monitoring_active=monitoring_active, outgoing_messages=tuple(outgoing),
            extra_texts=(texts.CLIENT_LINK_MENU_HINT,), show_main_menu=True,
        )

    # ---- 📊 Статистика / ⛔ Остановить мониторинг (manager, см. design
    # report п.13) ----

    def handle_statistics(self, *, chat_id: int) -> BotReply:
        """См. задачу "доработать 📊 Статистика Turkey bot" — ТОЛЬКО SQL
        reads поверх уже сохранённых repositories (get_debt_rows/
        get_known_profiles), НИКАКИХ provider/network requests, НИКАКОГО
        unified check (см. задачу "КРИТИЧЕСКИ ВАЖНО: НИКАКИХ LIVE CHECK").

        Одно сообщение с листанием (см. reader/turkey_bot/debt_report.py):
        👥 Пользователи, 🔎 Проверки, сводка задолженности и страница списка
        машин — сводка стоит прямо над списком, к которому относится."""
        self._states.clear(chat_id)
        now = datetime.now(timezone.utc)
        stats = self._statistics.get_statistics(now=now, tz=self._tz)
        debt_block, debt_rows = self._build_debt_section()
        head = "\n\n".join([
            texts.format_statistics_header(stats, generated_at=now, tz=self._tz),
            texts.format_statistics_footer(stats),
            debt_block,
        ])
        return self._new_debt_report_reply(head, debt_rows)

    def _new_debt_report_reply(self, head: str, debt_rows: list[str]) -> BotReply:
        """Новый отчёт статистики (📊 Статистика или итог проверки): страницы
        режутся сразу и запоминаются (см. DebtReportStore) — листание этого
        сообщения потом показывает их же, даже если после него прошла
        проверка и данные изменились."""
        blocks_by_page = paginate_debt_blocks(debt_rows, char_budget=page_char_budget(head))
        pages = tuple(
            texts.format_debt_list_page(blocks, page=index, total_pages=len(blocks_by_page))
            for index, blocks in enumerate(blocks_by_page)
        )
        report = DebtReport(head=head, pages=pages)
        return self._debt_report_reply(self._debt_reports.add(report), report, 0, show_main_menu=True)

    def _debt_report_reply(self, report_id: str, report: DebtReport, page: int, *, show_main_menu: bool) -> BotReply:
        text, shown_page, total_pages = report.render(page)
        return BotReply(
            text=text, show_main_menu=show_main_menu, debt_refresh_available=self._debt_refresh is not None,
            debt_report_id=report_id, debt_list_page=shown_page, debt_list_total_pages=total_pages,
        )

    def handle_debt_report_page(self, report_id: str, page: int, *, telegram_user_id: int) -> BotReply | object | None:
        """Листание отчёта статистики его же страницами (см. DebtReportStore)
        — ни запроса к БД, ни к провайдерам. None — не trusted;
        DEBT_REPORT_EXPIRED — отчёта уже нет в памяти: сообщение не меняется,
        его данные остаются такими, какими были при формировании."""
        if not self._is_trusted(telegram_user_id):
            return None
        report = self._debt_reports.get(report_id)
        if report is None:
            return DEBT_REPORT_EXPIRED
        return self._debt_report_reply(report_id, report, page, show_main_menu=False)

    def _build_debt_section(self) -> tuple[str, list[str]]:
        """(сводка задолженности, блоки машин по порядку) — ВСЕГДА заново
        перечитывает persisted state из БД (см. задачу
        "manager Statistics / refresh для обоих ботов" п.8: "Statistics
        после refresh: заново query из DB, НЕ показывать старый cached
        UI") — переиспользуется И обычным открытием 📊 Статистика
        (handle_statistics), И результатом "🔄 Проверить авто с
        задолженностью" (handle_debt_refresh_confirm), поэтому обе точки
        ВСЕГДА показывают один и тот же, только что построенный список."""
        total_cars = self._garage.count_all()
        cars = self._garage.list_all_page(offset=0, limit=total_cars) if total_cars else []
        debt_groups = self._statistics.get_debt_car_groups(cars)

        # См. задачу "Turkey debt list: последний успешный результат
        # отдельно по каждому провайдеру и госномеру" — подтверждённая
        # последними проверками часть суммы и последняя известная (провайдер
        # не ответил) показываются раздельно, плюс машины без достоверных
        # данных (см. texts.format_debt_summary_block).
        debt_total_amount = sum((group.total_amount for group in debt_groups), Decimal(0))
        debt_block = texts.format_debt_summary_block(
            debt_car_count=len(debt_groups), debt_total_amount=debt_total_amount,
            confirmed_amount=sum((group.confirmed_amount for group in debt_groups), Decimal(0)),
            last_known_amount=sum((group.last_known_amount for group in debt_groups), Decimal(0)),
            no_data_car_count=self._statistics.count_plates_without_reliable_data(cars),
        )

        # См. задачу "дополнить статистику штрафов информацией о
        # пользователях" — владелец машины = turkey_bot_user_cars.
        # telegram_user_id. Менеджер добавляет машину только в СВОЙ гараж
        # (клиентской привязки, как у Georgia delegated, здесь нет), поэтому
        # trusted-операторы владельцами НЕ показываются ("не подставлять имя
        # менеджера вместо имени клиента"): машина только в гараже
        # менеджера -> "Пользователь не привязан". Профили ВСЕХ владельцев
        # списка — одним запросом, без N+1.
        owner_ids_by_plate = {
            group.car_number: [
                owner_telegram_user_id for owner_telegram_user_id in dict.fromkeys(group.owner_telegram_user_ids)
                if not self._is_trusted(owner_telegram_user_id)
            ]
            for group in debt_groups
        }
        profiles = self._statistics.get_known_profiles(list(dict.fromkeys(
            owner_telegram_user_id for owner_ids in owner_ids_by_plate.values() for owner_telegram_user_id in owner_ids
        )))
        debt_lines = []
        for group in debt_groups:
            owners = []
            for owner_telegram_user_id in owner_ids_by_plate[group.car_number]:
                username, first_name, last_name = profiles.get(owner_telegram_user_id, (None, None, None))
                owners.append(texts.DebtOwner(name=texts.debt_owner_name(first_name, last_name), username=username))
            debt_lines.append(
                texts.format_debt_row(
                    car_number=group.car_number, owners=owners, total_amount=group.total_amount,
                    provider_states=group.provider_states,
                )
            )
        return debt_block, debt_lines

    # ---- "🔄 Проверить авто с задолженностью" (см. задачу "manual Turkey
    # debt refresh") — trusted-manager-only, is_trusted() перепроверяется
    # ЗАНОВО на каждом шаге (см. остальные trusted-* методы этого класса) —
    # доступность самой кнопки (debt_refresh_available) НЕ является
    # доказательством авторизации сама по себе. ----

    def handle_debt_refresh_pick(self, *, telegram_user_id: int) -> BotReply:
        """Первый шаг — ТОЛЬКО чтение (list_candidates(), см.
        TurkeyDebtRefreshService), ни одного provider-запроса (см. задачу
        "FLOW": "до нажатия подтверждения НИКАКИХ provider requests").
        Пустой список — сразу финальный ответ, минуя экран подтверждения
        вовсе (см. задачу TESTS п.16).

        car_count — см. задачу "Turkey manager debt statistics
        aggregation" п.7: количество УНИКАЛЬНЫХ физических car_number, а
        не "сырых" owner-строк (list_candidates() возвращает per-owner
        TurkeyDebtRow, refresh() сам по себе уже дедуплицирует по plate,
        см. TurkeyDebtRefreshService.refresh() — этот счётчик просто
        приводит превью/кнопку к той же семантике, ничего в самом
        refresh() не меняя)."""
        if not self._is_trusted(telegram_user_id) or self._debt_refresh is None:
            return BotReply(text=texts.SEARCH_NOT_AUTHORIZED_TEXT, show_main_menu=True)

        candidates = self._debt_refresh.list_candidates()
        car_count = len({row.car_number for row in candidates})
        if car_count == 0:
            return BotReply(text=texts.DEBT_REFRESH_NONE_TEXT, show_main_menu=True)

        return BotReply(text=texts.format_debt_refresh_prompt(car_count), debt_refresh_confirm_car_count=car_count)

    def handle_debt_refresh_cancel(self, *, telegram_user_id: int) -> BotReply:
        if not self._is_trusted(telegram_user_id):
            return BotReply(text=texts.SEARCH_NOT_AUTHORIZED_TEXT, show_main_menu=True)
        return BotReply(text=texts.DEBT_REFRESH_CANCELLED_TEXT, show_main_menu=True)

    async def handle_debt_refresh_confirm(self, *, telegram_user_id: int) -> BotReply:
        """Финальный шаг — is_trusted() и наличие TurkeyDebtRefreshService
        перепроверяются ЗАНОВО (см. handle_debt_refresh_pick). Защита от
        повторного/параллельного нажатия (см. задачу "CONCURRENCY") —
        TurkeyDebtRefreshService.refresh() сам бросает
        TurkeyRefreshAlreadyInProgressError, если предыдущий прогон ещё не
        завершился — единственный источник истины про "идёт ли уже
        refresh", а не отдельная проверка здесь."""
        if not self._is_trusted(telegram_user_id) or self._debt_refresh is None:
            return BotReply(text=texts.SEARCH_NOT_AUTHORIZED_TEXT, show_main_menu=True)

        try:
            outcome = await self._debt_refresh.refresh()
        except TurkeyRefreshAlreadyInProgressError:
            return BotReply(text=texts.DEBT_REFRESH_IN_PROGRESS_TEXT, show_main_menu=True)

        # См. задачу п.8: "Statistics после refresh: заново query из DB,
        # НЕ показывать старый cached UI" — _build_debt_section() читает
        # persisted state ЗАНОВО (provider checks уже завершились и
        # персистентны к этому моменту, см. TurkeyDebtRefreshService.
        # refresh()), поэтому здесь виден РОВНО тот же список, что покажет
        # следующее открытие 📊 Статистика. Это новый отчёт отдельным
        # сообщением (см. handlers.py) — отчёт до проверки остаётся в чате
        # со своими данными и листается независимо.
        debt_block, debt_rows = self._build_debt_section()
        summary = texts.format_debt_refresh_summary(outcome, generated_at=datetime.now(timezone.utc), tz=self._tz)
        return self._new_debt_report_reply(f"{summary}\n\n{debt_block}", debt_rows)

    def handle_stop_monitoring(self, *, chat_id: int) -> BotReply:
        """⛔ Остановить мониторинг — ТОЛЬКО Turkey test monitoring (своя
        таблица/БД, см. TurkeyMonitoringSubscriptionRepository.
        deactivate_all — физически не может задеть Georgian/production)."""
        self._states.clear(chat_id)
        count = self._subscriptions.deactivate_all()
        return BotReply(text=texts.MONITORING_STOPPED_ALL_TEMPLATE.format(count=count), show_main_menu=True)

    # ---- ℹ️ Справка / 🇬🇪 Штрафы Грузии (не изменились по сути) ----

    def handle_help(self, *, chat_id: int) -> BotReply:
        self._states.clear(chat_id)
        return BotReply(text=texts.HELP_MENU_TEXT, help_keyboard="menu")

    def handle_georgian_bot_link(self, *, chat_id: int) -> BotReply:
        self._states.clear(chat_id)
        return BotReply(text=texts.GEORGIAN_BOT_LINK_TEXT, show_georgian_bot_link=True)

    def handle_osago_tr_link(self, *, chat_id: int) -> BotReply:
        """"🛡 ОСАГО Турция" -> @OSAGOTRbot (см. задачу "add Turkey OSAGO
        handoff to ProtocolTRbot", reader/public_bot/conversation.py's own
        OSAGO handler for the same pattern on the Georgia side). Reuses the
        EXISTING generic cta_buttons mechanism (see _debt_cta_buttons above
        and handlers.py's rendering of it) instead of a dedicated
        show_*_link boolean + its own keyboard function -- one inline URL
        button is all this needs. Only переход, никакой логики оформления
        страховки здесь нет; НЕ путать с _debt_cta_buttons()'s "🚗 ОСАГО
        Турции" (human operator CTA under a debt-check result) -- отдельная,
        не затронутая этой задачей фича."""
        self._states.clear(chat_id)
        return BotReply(
            text=texts.OSAGO_TR_LINK_TEXT,
            cta_buttons=((texts.OSAGO_TR_LINK_BUTTON_LABEL, texts.OSAGO_TR_BOT_URL),),
        )

    def handle_help_callback(self, section: str) -> BotReply:
        if section == "terms":
            return BotReply(text=texts.HELP_TERMS_TEXT, help_keyboard="section")
        if section == "gib":
            return BotReply(text=texts.HELP_GIB_TEXT, help_keyboard="section")
        if section == "avrasya":
            return BotReply(text=texts.HELP_AVRASYA_TEXT, help_keyboard="section")
        if section == "payment":
            return BotReply(text=texts.HELP_PAYMENT_TEXT, help_keyboard="section")
        return BotReply(text=texts.HELP_MENU_TEXT, help_keyboard="menu")

    def handle_help_back_to_main(self) -> BotReply:
        return BotReply(text=texts.WELCOME_TEXT, show_main_menu=True)

    # ---- manager/trusted Search (см. задачу "manager/trusted Search") —
    # ТОЛЬКО trusted_operator_user_ids: is_trusted() перепроверяется
    # ЗАНОВО в КАЖДОМ из методов ниже (вход через SEARCH_LABEL клампит это
    # один раз в handle_text, но query-ввод/pagination/New Search/Back
    # callback'и приходят НАПРЯМУЮ из Telegram, см. задачу п.14).
    #
    # В отличие от Georgian bot — БЕЗ live-проверки: Turkey уже хранит
    # ПОЛНЫЙ unified-результат (см. TurkeyCheckRunRepository/
    # turkey_check_runs) на каждую ручную/плановую проверку, включая уже
    # посчитанный authoritative total_amount (см. total_amount_for()) —
    # Search читает ПОСЛЕДНИЙ сохранённый результат конкретного владельца
    # (get_latest_for_owner), никакой новой проверки не запускает и
    # ничего не пересчитывает (см. задачу п.9: "переиспользовать
    # существующую production unified-total business logic"). ----

    def _parse_search_query(self, raw_text: str) -> tuple[str, str] | None:
        """None — пустой запрос (см. задачу "add name search to trusted
        bot search" п.3/п.5). Ведущий "@" — ВСЕГДА username, однозначно.
        БЕЗ "@" — сначала пробуем normalize_plate (см. задачу:
        "переиспользовать СУЩЕСТВУЮЩУЮ normalization каждой страны, не
        создавать вторую реализацию") — похоже на валидный номер —
        car-search; иначе — "person": НЕ различаем здесь username-без-@ и
        имя (см. задачу п.5: "если надёжно автоматически отличить
        невозможно — искать одновременно по username/name и объединять
        результаты с dedup") — _format_search_results_reply сам пробует
        ОБА lookup'а и объединяет по telegram_user_id."""
        stripped = raw_text.strip()
        if not stripped:
            return None

        if stripped.startswith("@"):
            username = stripped[1:].strip()
            return ("username", username) if username else None

        plate = normalize_plate(stripped)
        if plate is not None:
            return "car", plate

        return ("person", stripped) if stripped else None

    def _format_search_block(self, hit: _SearchHit) -> str:
        """Блок ВСЕГДА показывает и владельца (имя+username, см. задачу
        "add name search to trusted bot search" п.7), и машину — единый
        формат независимо от того, что искали (см. texts.format_search_results
        докстрок: имя может соответствовать НЕСКОЛЬКИМ разным
        telegram_user_id, единого "внешнего" owner для заголовка нет)."""
        profile = self._statistics.get_known_profile(hit.owner_telegram_user_id)
        username, first_name, last_name = profile if profile is not None else (None, None, None)
        owner_display = texts.format_search_owner_display(
            first_name=first_name, last_name=last_name, username=username,
        )
        subscription = self._subscriptions.get(
            telegram_user_id=hit.owner_telegram_user_id, plate=hit.car_number,
        )
        monitoring_active = subscription is not None and subscription.active
        unified_result = self._runs.get_latest_for_owner(
            plate=hit.car_number, telegram_user_id=hit.owner_telegram_user_id,
        )
        gib_not_requested = (
            self._gib_scheduled_only and unified_result is not None and unified_result.provider_result("gib") is None
        )
        saved = (
            self._runs.latest_successful_provider_result(hit.car_number, "gib", telegram_user_ids=None)
            if gib_not_requested else None
        )
        # Провайдеры, не ответившие в показанной проверке (ERROR, не частичный
        # ответ): последние известные данные по всему номеру — Поиск только
        # у manager/trusted, как сохранённый GİB выше. Отметок «виденный» Поиск
        # не ставит: это не уведомления владельца.
        last_known = {}
        for provider_result in unified_result.providers if unified_result is not None else ():
            if (
                provider_result.status != ProviderStatus.ERROR or unchecked_sections(provider_result)
                or is_switched_off(provider_result)
            ):
                continue
            known = self._runs.latest_successful_provider_result(
                hit.car_number, provider_result.provider, telegram_user_ids=None,
            )
            if known is not None:
                last_known[provider_result.provider] = known[1]
        return texts.format_search_block(
            owner_display=owner_display, car_number=hit.car_number,
            monitoring_active=monitoring_active, unified_result=unified_result,
            gib_not_requested=gib_not_requested, saved_gib=saved[1] if saved is not None else None,
            last_known=last_known,
        )

    def _format_search_results_reply(self, query_type: str, query: str, page: int) -> BotReply:
        """page — ЛЮБОЕ int (forged/устаревший callback, см. задачу п.14) —
        клампится здесь же. Результаты НЕ кэшируются между вызовами —
        DB-запрос выполняется заново на КАЖДЫЙ page (дёшево — Turkey
        Search читает уже сохранённые unified-результаты, а не запускает
        новую проверку, см. класс docstring)."""
        if query_type == "username":
            found = self._statistics.find_username(query)
            if found is None:
                return BotReply(
                    text=texts.format_search_not_found(f"@{query}"),
                    search_result_shown=True, search_query_type=query_type, search_query=query,
                    search_page=0, search_total_pages=1,
                )
            owner_id, _display_username = found
            all_hits = [
                _SearchHit(car_id=car.id, owner_telegram_user_id=owner_id, car_number=car.car_number)
                for car in self._garage.list_cars(owner_id)
            ]
        elif query_type == "person":
            # Bare текст — одновременно username-без-@ И имя (см. задачу
            # п.5) — объединяем по telegram_user_id (см. задачу п.6:
            # "имена не уникальны, показать ВСЕХ найденных пользователей";
            # тот же union покрывает "один и тот же человек найден и по
            # username, и по имени" — не задваивает его машины).
            user_ids: set[int] = set()
            found_by_username = self._statistics.find_username(query)
            if found_by_username is not None:
                user_ids.add(found_by_username[0])
            for user_id, _username, _first_name, _last_name in self._statistics.find_name(query):
                user_ids.add(user_id)

            all_hits = []
            for user_id in sorted(user_ids):
                all_hits.extend(
                    _SearchHit(car_id=car.id, owner_telegram_user_id=user_id, car_number=car.car_number)
                    for car in self._garage.list_cars(user_id)
                )
        else:
            all_hits = [
                _SearchHit(car_id=car.id, owner_telegram_user_id=car.telegram_user_id, car_number=car.car_number)
                for car in self._garage.list_by_car_number(query)
            ]

        if not all_hits:
            query_display = f"@{query}" if query_type == "username" else query
            return BotReply(
                text=texts.format_search_not_found(query_display),
                search_result_shown=True, search_query_type=query_type, search_query=query,
                search_page=0, search_total_pages=1,
            )

        total_pages = -(-len(all_hits) // _SEARCH_PAGE_SIZE)  # ceil division
        page = max(0, min(page, total_pages - 1))
        page_hits = all_hits[page * _SEARCH_PAGE_SIZE:page * _SEARCH_PAGE_SIZE + _SEARCH_PAGE_SIZE]

        blocks = [self._format_search_block(hit) for hit in page_hits]
        text = texts.format_search_results(blocks=blocks)
        if total_pages > 1:
            text += "\n\n" + texts.format_search_pagination_footer(page=page, total_pages=total_pages)

        return BotReply(
            text=text, search_result_shown=True, search_query_type=query_type, search_query=query,
            search_page=page, search_total_pages=total_pages,
        )

    def handle_search_start(self, *, chat_id: int, telegram_user_id: int) -> BotReply:
        self._states.set(chat_id, telegram_user_id=telegram_user_id, step=_STEP_AWAITING_SEARCH_QUERY)
        return BotReply(text=texts.SEARCH_ENTRY_TEXT, search_prompt=True)

    def _handle_search_query_input(
        self, raw_text: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        if not self._is_trusted(telegram_user_id):
            self._states.clear(chat_id)
            return BotReply(text=texts.SEARCH_NOT_AUTHORIZED_TEXT, show_main_menu=True)

        parsed = self._parse_search_query(raw_text)
        if parsed is None:
            # Остаёмся на том же шаге — тот же UX, что и у
            # _handle_new_car_plate: можно ввести запрос заново без
            # повторного нажатия "🔎 Поиск".
            return BotReply(
                text=f"❌ Не удалось распознать запрос.\n\n{texts.SEARCH_ENTRY_TEXT}", search_prompt=True,
            )

        query_type, query = parsed
        self._states.clear(chat_id)
        return self._format_search_results_reply(query_type, query, 0)

    def handle_search_page(
        self, query_type: str, query: str, page: int, *, telegram_user_id: int,
    ) -> BotReply | None:
        """None — telegram_user_id НЕ trusted (см. задачу п.14) —
        query_type/query из callback_data публичны и НЕ являются
        доказательством авторизации сами по себе."""
        if not self._is_trusted(telegram_user_id):
            return None
        return self._format_search_results_reply(query_type, query, page)

    def handle_search_new(self, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        """"🔎 Новый поиск" с экрана результата — возвращает на экран ввода
        запроса (см. handle_search_start)."""
        if not self._is_trusted(telegram_user_id):
            return None
        self._states.set(chat_id, telegram_user_id=telegram_user_id, step=_STEP_AWAITING_SEARCH_QUERY)
        return BotReply(text=texts.SEARCH_ENTRY_TEXT, search_prompt=True)

    def handle_search_back(self, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        """"↩️ Назад"/"↩️ В меню" — возвращает в главное меню, очищая
        любое незавершённое состояние Search."""
        if not self._is_trusted(telegram_user_id):
            return None
        self._states.clear(chat_id)
        return BotReply(text=texts.WELCOME_TEXT, show_main_menu=True)
