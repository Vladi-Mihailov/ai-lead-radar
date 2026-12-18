"""SubscriptionService — application/service layer между Add Car conversation
(reader/public_bot/conversation.py) и уже существующим Fine Monitor.

Ничего не дублирует из reader/fines/*: task_repository и check_service —
ТЕ ЖЕ САМЫЕ объекты, что использует и операторский FineJob/FineCommand (см.
reader/public_bot/main.py — сборка). Никакой отдельной реализации
provider/check-логики здесь нет.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

from reader.fines.check_service import FineCheckService
from reader.fines.models import (
    UNLIMITED_END_DATE,
    FineMonitoringTask,
    NewFineEvent,
    OneOffCheckResult,
    is_unlimited_end_date,
)
from reader.fines.plate_bootstrap_repository import GeorgiaPlateBootstrapRepository
from reader.fines.task_repository import FineMonitoringTaskRepository
from reader.public_bot.car_owner_sync import sync_user_and_car
from reader.public_bot.models import FineMonitoringSubscription
from reader.public_bot.owner_resolution import (
    OwnerUsernameResolverLike,
    resolve_owner_username,
)
from reader.public_bot.subscription_repository import (
    DuplicateActiveSubscriptionError,
    DuplicatePendingClaimError,
    FineSubscriptionRepository,
    default_claim_token_expiry,
    generate_claim_token,
)
from reader.users.models import TelegramUserInfo
from reader.users.repository import UserRepository

logger = logging.getLogger(__name__)

_SOURCE = "geshtrafbot"


class ExternalSubscribers(Protocol):
    """Подписки клиентов этого же бота в другом мессенджере (MAX, см.
    reader/max_bot/georgia/hooks.py) на ТЕ ЖЕ задачи мониторинга: ⛔/▶️
    менеджера и счётчик подписчиков в подтверждении ⛔ учитывают и их.
    Сбой внешней части не мешает Telegram (см. вызовы ниже)."""

    def count_active_for_task(self, task_id: int) -> int: ...

    def stop_for_task_by_manager(self, task_id: int, *, stopped_by: int | None) -> int: ...

    def restore_after_manager_resume(self, task_id: int, *, now: datetime) -> int: ...


@dataclass(frozen=True)
class AddCarOutcome:
    """Результат self-service Add Car flow (см. SubscriptionService.add_car) —
    ok=False только когда сама проверка штрафов завершилась ошибкой (тот же
    смысл, что и у reader/commands/fine.py::_ImmediateCheckOutcome), не
    когда штрафов просто не нашлось (тогда ok=True, new_fines_count=0)."""

    task: FineMonitoringTask
    subscription: FineMonitoringSubscription
    check_ok: bool
    new_fines_count: int
    # См. CheckNowOutcome.provider_unavailable/задачу "back off when
    # police.ge is unavailable" — та же семантика, для текста Add Car
    # (см. texts.format_add_car_summary). Default False сохраняет
    # поведение существующих вызовов AddCarOutcome(...) без правки.
    provider_unavailable: bool = False
    # True — у ЭТОГО telegram_user_id до текущего вызова add_car() не было
    # НИ ОДНОЙ fine_monitoring_subscriptions строки, любого статуса (см.
    # задачу "NEW USER EMERGENCY WORKFLOW": "когда этот пользователь
    # впервые добавит автомобиль — отправить manager'у короткое
    # дополнение"). Вычисляется ДО создания новой подписки (см. add_car) —
    # существующий пользователь, добавляющий ВТОРОЙ автомобиль, получает
    # False (см. задачу п.10: "do NOT misclassify as new user"). Default
    # False сохраняет поведение существующих вызовов AddCarOutcome(...)
    # без правки.
    is_first_car_for_user: bool = False


@dataclass(frozen=True)
class DelegatedAddCarOutcome:
    """Результат trusted-operator delegated Add Car flow. pending_claim=True
    означает, что owner_username не удалось надёжно резолвить — subscription
    в статусе 'pending_claim' (telegram_user_id/telegram_chat_id ещё NULL),
    claim_link — deep-link, который trusted-оператор должен переслать
    реальному владельцу (None, если pending_claim=False — резолв удался,
    ссылка не нужна)."""

    task: FineMonitoringTask
    subscription: FineMonitoringSubscription
    pending_claim: bool
    check_ok: bool
    new_fines_count: int
    claim_link: str | None


class ClientLinkRefusedError(Exception):
    """Поздняя привязка Telegram клиента невозможна (см. link_client_to_task):
    reason — "task_not_active" (мониторинг машины выключен) или
    "already_has_car" (у этого пользователя уже есть эта машина)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ClientLinkOutcome:
    """Привязка Telegram клиента к задаче (см. SubscriptionService.
    link_client_to_task и add_delegated_car): подписка либо pending_claim с
    одноразовой ссылкой, которую клиент подтверждает сам."""

    subscription: FineMonitoringSubscription
    pending_claim: bool
    claim_link: str | None


@dataclass(frozen=True)
class ClaimOutcome:
    subscription: FineMonitoringSubscription


@dataclass(frozen=True)
class CheckNowOutcome:
    """Результат 🔎 Проверить сейчас — ТОТ ЖЕ FineCheckService/дедуп, что и
    у фонового мониторинга (см. SubscriptionService.check_now); никакой
    отдельной системы штрафов здесь нет.

    fines — ВСЕ штрафы, которые police.ge вернул на этой проверке (см.
    CheckResult.current_fines), а не только новые: явное нажатие "🔎
    Проверить сейчас" — read/display запрос о ТЕКУЩЕМ состоянии машины, а
    не о delta с прошлой проверки (см. задачу про UX manual check).
    Показ существующих fines здесь НЕ создаёт повторного уведомления
    оператору/trusted — check_task() решает, что уведомлять, ИСКЛЮЧИТЕЛЬНО
    через notification_sent_at/new_fines, чего этот метод не трогает.

    is_owner — True, если telegram_user_id, вызвавший check_now(), это
    реальный владелец подписки (subscription.telegram_user_id), а не
    trusted-оператор, управляющий чужой delegated-подпиской
    (created_by_telegram_user_id) — коммерческие CTA-кнопки показываются
    ТОЛЬКО владельцу (см. design report: "CTA — только owner"),
    вызывающий код (ConversationController) решает по этому полю, строить
    ли их. Для task-level check_now_task()/check_now_task_by_car_number()
    (см. ниже) — ВСЕГДА False: это исключительно trusted-operator admin
    путь, владелец через него никогда не действует."""

    car_number: str
    check_ok: bool
    fines: list[NewFineEvent]
    is_owner: bool
    # True ТОЛЬКО когда check_ok=False потому, что police.ge circuit
    # breaker открыт (см. CheckResult.provider_unavailable, задача "back
    # off when police.ge is unavailable") — позволяет texts.
    # format_check_now_result() показать отдельное, понятное сообщение
    # вместо общего "попробуйте позже". Default False сохраняет поведение
    # существующих вызовов CheckNowOutcome(...) без правки.
    provider_unavailable: bool = False
    # Подписка, из которой вызвана проверка (кнопка «🔄 Уточнить сумму»);
    # None — task-level проверки менеджера.
    subscription_id: int | None = None


@dataclass(frozen=True)
class TrustedResumeOutcome:
    """▶️ менеджера (см. SubscriptionService.resume_task_with_client_subscriptions):
    задача и клиентские подписки, которые вернулись вместе с ней."""

    task: FineMonitoringTask
    restored_subscriptions: list[FineMonitoringSubscription]
    # Сколько подписок другого мессенджера (MAX) вернулось вместе с задачей;
    # 0 — нет внешних подписок или MAX не подключён.
    restored_external_count: int = 0


@dataclass(frozen=True)
class AddCarWithoutClientOutcome:
    """Результат trusted-operator Add Car БЕЗ клиента ("Отмена" на "👤
    Добавить Telegram клиента?", см. design report: "без фиктивного
    owner/subscription"). Никакой fine_monitoring_subscriptions строки НЕ
    создаётся — операторская видимость/действия идут через task-level
    admin API (см. list_all_active_tasks/check_now_task/
    stop_task_for_trusted_admin ниже), а уведомление о найденных штрафах —
    ИСКЛЮЧИТЕЛЬНО через уже существующий operator notification mechanism
    (FineNotificationCoordinator, который не зависит от subscriptions
    вовсе и срабатывает для ЛЮБОЙ задачи независимо от scope)."""

    task: FineMonitoringTask
    check_ok: bool
    new_fines_count: int


# "Fix the Georgia public bot Check Now flow" — sentinel returned by
# check_now()/check_now_task_for_search() when a check for the SAME
# underlying FineMonitoringTask is already running (see SubscriptionService.
# _check_in_progress below). A module-level `object()` rather than, say, a
# string — distinct from any real CheckNowOutcome AND from None (which
# already means "not found/not authorized", a different, pre-existing
# condition that must keep producing CALLBACK_NOT_AUTHORIZED_TEXT) — `is`
# comparison at every call site, never confusable with real data.
CHECK_ALREADY_IN_PROGRESS = object()

_CLAIM_TOKEN_TTL = timedelta(days=7)
# Сколько Telegram «🔎» ждёт окончания проверки той же задачи, начатой
# другим мессенджером (MAX), прежде чем ответить «уже выполняется».
_EXTERNAL_CHECK_WAIT_SECONDS = 60.0

# Подписки, которые пользователь может вручную проверить через
# "🔎 Проверить сейчас" (см. задачу "fix: allow manual checks for stopped
# Georgia cars" — root cause: 'stopped' раньше исключался наравне с
# archived/expired). 'stopped' (OFF) НАМЕРЕННО включён: OFF означает
# только "автоматический мониторинг выключен", а НЕ "нельзя проверить
# вручную" — это касается ЛЮБОГО источника 'stopped' (self-service ON/OFF
# через turn_off_car, ИЛИ trusted force-stop через
# stop_task_for_trusted_admin/stop_all_for_task — оба пишут ровно тот же
# status, различить их по данным невозможно, и по этой же философии оба
# должны оставлять ручную проверку доступной, см. design decision в
# рамках этой задачи). Исключён только 'archived'.
#
# ПЕРЕИМЕНОВАНО из _ACTIONABLE_STATUSES (см. задачу: "не расширяй общий
# _ACTIONABLE_STATUSES, потому что он используется другими flow") — при
# проверке оказалось, что list_actionable_subscriptions() ниже был
# ЕДИНСТВЕННЫМ потребителем этой константы во всём проекте (см. отчёт),
# поэтому переименование на месте не оставляет orphaned-константу и не
# требует поддерживать две одинаковые.
#
# 'expired' добавлен с переходом на бессрочный мониторинг (см. задачу
# "убрать выбор срока мониторинга"): подписка, чей срок истёк до этого
# перехода, для пользователя теперь просто выключенный автомобиль (см.
# texts.car_monitoring_state) — ручная проверка доступна ей так же, как
# 'stopped'.
_CHECK_NOW_STATUSES = ("active", "pending_claim", "stopped", "expired")


async def extend_client_bot_task_if_still_needed(
    task: FineMonitoringTask,
    today: date,
    *,
    task_repository: FineMonitoringTaskRepository,
    subscription_repository: FineSubscriptionRepository,
) -> FineMonitoringTask:
    """pre_complete_hook для client_bot-scope FineJob (см.
    reader/jobs/fine_job.py, design report Stage 4, раздел "Task
    lifecycle") — вызывается ТОЛЬКО когда FineJob уже решил, что
    today > task.end_date, ПЕРЕД тем как пометить задачу completed.

    Пересчитывает максимальный end_date среди ещё действующих (active ИЛИ
    pending_claim) подписок этой машины — если он всё ещё >= today,
    продлевает задачу (extend_period_if_shorter — никогда не сокращает)
    вместо завершения; иначе возвращает задачу без изменений, и FineJob
    завершает её как обычно ("если больше нет действующих client
    subscriptions и task не operator scope — его можно завершить").

    Каждый существующий путь создания/claim/продления подписки уже вызывает
    extend_period_if_shorter() сам по себе (см. _create_or_extend_task/
    add_delegated_car) — этот хук существует как defense-in-depth
    подстраховка, а не как единственный механизм продления."""
    if task.monitoring_scope != "client_bot":
        # Операторские задачи эту логику не используют вовсе (см. design
        # report: "operator task semantics не менять") — wiring
        # (reader/main.py) подключает этот хук только к client_bot-scope
        # FineJob-инстансу, но проверка здесь — на случай ошибки wiring.
        return task

    needed_until = subscription_repository.max_relevant_end_date_for_car(task.car_number, today=today)
    if needed_until is None or needed_until <= task.end_date:
        return task

    return task_repository.extend_period_if_shorter(task.id, needed_until)


class SubscriptionService:
    def __init__(
        self,
        task_repository: FineMonitoringTaskRepository,
        subscription_repository: FineSubscriptionRepository,
        user_repository: UserRepository,
        check_service: FineCheckService,
        *,
        owner_resolver_client: OwnerUsernameResolverLike | None = None,
        # Bot identity switch (см. audit report) — реальное production-
        # значение всегда передаётся явно вызывающим кодом
        # (reader/public_bot/main.py::_BOT_USERNAME); этот default — только
        # fallback для кода, который создаёт SubscriptionService без явного
        # bot_username (тесты и т.п.) — держим его синхронным с
        # _BOT_USERNAME, чтобы не оставлять устаревшую identity ни в одном
        # hardcode.
        bot_username: str = "ProtocolGEbot",
        # None — как и everywhere в проекте (см. задачу "Georgia fines
        # incremental public-feed monitoring") — означает "public-feed
        # архитектура в этой сборке ещё не включена": add_car() просто не
        # трогает bootstrap state вовсе, существующие вызовы
        # SubscriptionService(...) без этого параметра (тесты и т.п.)
        # продолжают работать бит в бит как раньше.
        plate_bootstrap_repository: GeorgiaPlateBootstrapRepository | None = None,
        # ▶️ менеджера восстанавливает отключённые его ⛔ клиентские подписки
        # (см. resume_task_with_client_subscriptions), но только вместе с
        # явным исключением уже известных штрафов номера из их рассылки —
        # это делает переданная функция (reader/public_bot/delivery_service.py::
        # exclude_known_fines_for_subscription). None — подписки не
        # восстанавливаются вовсе (прежнее поведение): без исключения
        # восстановленный клиент получил бы старые штрафы как новые.
        restored_history_excluder: Callable[[FineMonitoringSubscription], int] | None = None,
        late_link_history_excluder: Callable[[FineMonitoringSubscription], int] | None = None,
        # Подписки MAX на те же задачи (см. ExternalSubscribers). None —
        # только Telegram (прежнее поведение бит в бит).
        external_subscribers: ExternalSubscribers | None = None,
    ):
        self._restored_history_excluder = restored_history_excluder
        self._external_subscribers = external_subscribers
        # Поздняя привязка клиента к уже добавленной машине (см.
        # link_client_to_task): уже известные штрафы исключаются из рассылки
        # новой привязке — и клиенту, и менеджеру, — новыми они не считаются.
        self._late_link_history_excluder = late_link_history_excluder
        self._task_repository = task_repository
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._check_service = check_service
        # None — как и everywhere в проекте (см. FineCommand.telegram_client) —
        # означает "живой резолв через Telegram не выполняется", резолв
        # тогда работает только по локальной БД (см. owner_resolution.py).
        self._owner_resolver_client = owner_resolver_client
        self._bot_username = bot_username
        self._plate_bootstrap_repository = plate_bootstrap_repository
        # "Fix the Georgia public bot Check Now flow" — repeated-click guard
        # for check_now()/check_now_task_for_search() below, keyed by the
        # resolved FineMonitoringTask.id (NOT subscription_id — handle_
        # trusted_check_now_once in conversation.py uses a raw task_id
        # while the self-service/my-car paths resolve a subscription_id to
        # a task internally; a set keyed inconsistently across those two
        # id-spaces would produce wrong collisions/non-collisions). Plain
        # in-memory set, no asyncio.Lock — a single process, no `await`
        # between the membership check and the add in check_now()/
        # check_now_task_for_search() below, so it's already atomic under
        # asyncio's cooperative scheduling.
        self._check_in_progress: set[int] = set()
        # Проверки задач, начатые другим мессенджером (MAX) через
        # try_begin_task_check: task_id -> событие их окончания. Telegram
        # «🔎» по такой задаче не пропадает, а ждёт окончания и проверяет сам
        # (см. _enter_task_check). Без MAX словарь всегда пуст.
        self._external_checks: dict[int, asyncio.Event] = {}
        # Задачи, по которым Telegram уже ждёт окончания проверки MAX: второе
        # нажатие Telegram — «уже выполняется», как и раньше; MAX пропускает
        # ждущий Telegram вперёд.
        self._telegram_waiting: set[int] = set()
        # Когда начата текущая проверка задачи под guard'ом и сколько таких
        # проверок уже закончилось — по этому MAX узнаёт, что задачу
        # проверили, пока он ждал (task_check_state). Только учёт в памяти:
        # на Telegram-проверки не влияет.
        self._task_check_started_at: dict[int, datetime] = {}
        self._finished_task_checks: dict[int, int] = {}
        # Разовая проверка менеджера без сохранения (см. check_plate_once) —
        # ОТДЕЛЬНЫЙ guard: у такой проверки нет task.id, поэтому ключи —
        # номер и менеджер, а _check_in_progress выше не трогается.
        self._one_off_plates_in_progress: set[str] = set()
        self._one_off_users_in_progress: set[int] = set()

    # ---- общий guard проверки задачи для других мессенджеров (MAX) ----

    def try_begin_task_check(self, task_id: int) -> bool:
        """Тот же guard _check_in_progress, что у «🔎 Проверить сейчас»
        Telegram: False — эта задача уже проверяется прямо сейчас или её
        ждёт Telegram «🔎» (он идёт первым). True — guard захвачен,
        вызывающий код обязан вызвать end_task_check()."""
        if task_id in self._check_in_progress or task_id in self._telegram_waiting:
            return False
        self._take_task_check(task_id)
        self._external_checks[task_id] = asyncio.Event()
        return True

    def end_task_check(self, task_id: int) -> None:
        self._release_task_check(task_id)

    def task_check_state(self, task_id: int) -> tuple[int, datetime | None]:
        """(сколько проверок задачи под guard'ом — Telegram «🔎» и MAX — уже
        закончилось; когда началась идущая сейчас, None — guard свободен)."""
        return self._finished_task_checks.get(task_id, 0), self._task_check_started_at.get(task_id)

    def _take_task_check(self, task_id: int) -> None:
        self._check_in_progress.add(task_id)
        self._task_check_started_at[task_id] = datetime.now(timezone.utc)

    def _release_task_check(self, task_id: int) -> None:
        self._check_in_progress.discard(task_id)
        self._task_check_started_at.pop(task_id, None)
        self._finished_task_checks[task_id] = self._finished_task_checks.get(task_id, 0) + 1
        event = self._external_checks.pop(task_id, None)
        if event is not None:
            event.set()

    async def _enter_task_check(self, task_id: int) -> bool:
        """Захват guard'а проверки задачи для Telegram. Задача свободна —
        захват сразу, без единого await (как раньше). Её проверяет Telegram —
        False («уже выполняется», как раньше). Её проверяет MAX — Telegram
        ждёт окончания этой проверки (не дольше _EXTERNAL_CHECK_WAIT_SECONDS)
        и проверяет сам, последовательно; одно такое ожидание на задачу."""
        if task_id not in self._check_in_progress:
            self._take_task_check(task_id)
            return True
        if task_id not in self._external_checks or task_id in self._telegram_waiting:
            return False
        self._telegram_waiting.add(task_id)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _EXTERNAL_CHECK_WAIT_SECONDS
            while task_id in self._check_in_progress:
                event = self._external_checks.get(task_id)
                remaining = deadline - loop.time()
                if event is None or remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(event.wait(), remaining)
                except asyncio.TimeoutError:
                    return False
            self._take_task_check(task_id)
            return True
        finally:
            self._telegram_waiting.discard(task_id)

    # ---- self-service (обычный пользователь) ----

    async def add_car(
        self,
        *,
        telegram_user_id: int,
        telegram_chat_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
        car_number: str,
        today: date,
    ) -> AddCarOutcome:
        # Мониторинг бессрочный (см. reader/fines/models.py::
        # UNLIMITED_END_DATE) — срок больше не выбирается.
        start_date = today
        end_date = UNLIMITED_END_DATE

        # "NEW USER EMERGENCY WORKFLOW" (см. задачу) — ДО создания новой
        # подписки: ЛЮБАЯ строка этого пользователя, любого статуса (та же
        # семантика, что и у list_by_user() для "Мои авто") означает "уже
        # не первый автомобиль" (см. AddCarOutcome.is_first_car_for_user
        # докстрок — существующий пользователь, добавляющий второй
        # автомобиль, не должен ложно всплыть как "новый").
        is_first_car_for_user = not self._subscription_repository.list_by_user(telegram_user_id)

        # Bootstrap state (см. задачу "Georgia fines incremental
        # public-feed monitoring") — ПЕРЕД созданием задачи/подписки:
        # идемпотентно гарантирует 'pending'-строку для car_number, если
        # её ещё нет вовсе (см. ensure_pending() докстрок — НИКОГДА не
        # трогает уже существующую 'completed' строку, вторая подписка на
        # уже bootstrapped машину не считается "новой"). None —
        # public-feed архитектура не включена в этой сборке, ничего не
        # делает.
        if self._plate_bootstrap_repository is not None:
            self._plate_bootstrap_repository.ensure_pending(car_number)

        task = self._create_or_extend_task(
            car_number=car_number,
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            start_date=start_date,
            end_date=end_date,
        )

        subscription = self._create_or_update_subscription(
            task_id=task.id,
            car_number=car_number,
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            username=username,
            start_date=start_date,
            end_date=end_date,
        )

        # Тот же UserRepository, что использует и остальной Reader (см.
        # reader/public_bot/main.py) — operator-facing "Telegram: @username"
        # (fine list/fine check/уведомления) начинает показывать клиента
        # без единой правки в reader/commands/fine.py.
        sync_user_and_car(
            self._user_repository,
            telegram_user_id=telegram_user_id,
            username=username,
            first_name=first_name,
            last_name=last_name,
            car_number=car_number,
        )

        # Тот же FineCheckService, что и у FineJob/FineCommand — никакой
        # отдельной реализации проверки. Дедуп (detected_fines) отрабатывает
        # ровно так же, как и для операторского мониторинга. Доставка
        # найденного штрафа ОПЕРАТОРУ (flush_pending()) здесь намеренно НЕ
        # вызывается — новый штраф уйдёт оператору на ближайшем плановом
        # запуске FineJob/ArchiveFineJob, дедуп при этом не страдает: сам
        # факт обнаружения уже сохранён в detected_fines.
        #
        # check_task_or_read_cached (не check_task()) — см. задачу "back
        # off when police.ge is unavailable" + "CHANGE PREVIOUS
        # REQUIREMENT": circuit breaker открыт -> подписка/задача всё
        # равно создаются (выше), но первичная проверка читает последнее
        # достоверное состояние из нашей БД вместо disclaimer'а (для
        # только что созданной задачи это почти всегда пустой список —
        # "штрафов не найдено" без предупреждения, компенсация —
        # is_first_car_for_user выше уведомляет менеджера проверить
        # вручную).
        check_result = await self._check_service.check_task_or_read_cached(task)

        # Bootstrap завершён ТОЛЬКО на генуинно живом успешном результате
        # (см. CheckResult.from_cache докстрок) — emergency-mode чтение из
        # нашей БД (from_cache=True) НЕ считается full-history lookup'ом,
        # см. задачу: "Do NOT falsely mark completed... Once connectivity
        # returns, perform the ONE pending bootstrap check."
        if (
            self._plate_bootstrap_repository is not None
            and check_result.status == "ok"
            and not check_result.from_cache
        ):
            self._plate_bootstrap_repository.mark_completed(
                car_number, completed_at=datetime.now(timezone.utc),
            )

        return AddCarOutcome(
            task=task,
            subscription=subscription,
            check_ok=check_result.shows_as_ok,
            new_fines_count=len(check_result.new_fines) if check_result.shows_as_ok else 0,
            provider_unavailable=check_result.provider_unavailable,
            is_first_car_for_user=is_first_car_for_user,
        )

    # ---- trusted-operator delegated flow ----

    async def add_delegated_car(
        self,
        *,
        created_by_telegram_user_id: int,
        created_by_telegram_chat_id: int,
        owner_username: str,
        car_number: str,
        today: date,
    ) -> DelegatedAddCarOutcome:
        """Trusted-оператор ставит автомобиль на мониторинг ДЛЯ ДРУГОГО
        человека (см. design report). Резолв владельца — ПЕРЕД созданием
        задачи/подписки (тот же порядок, что и в reader/commands/fine.py::
        _handle_add — резолв @username происходит до task_repository.
        create(), чтобы техническая ошибка резолва не оставляла частично
        созданное состояние); OwnerResolutionError пробрасывается
        вызывающему коду как есть — ничего не создаётся."""
        start_date = today
        end_date = UNLIMITED_END_DATE

        resolved = await resolve_owner_username(
            owner_username,
            user_repository=self._user_repository,
            telegram_client=self._owner_resolver_client,
        )

        # Задача мониторинга создаётся/продлевается ВСЕГДА, независимо от
        # того, удалось ли резолвить владельца — мониторинг не должен
        # ждать owner claim (см. design report: "monitoring task
        # запускается сразу, claim владельца не блокирует мониторинг").
        # created_by_user_id/telegram_chat_id задачи — trusted-оператор
        # (это ТОЛЬКО информационное поле, см. reader/fines/task_repository.py —
        # ownership клиента полностью определяется fine_monitoring_subscriptions,
        # см. design report: "Не использовать fine_monitoring_tasks.
        # created_by_user_id для client ownership").
        task = self._create_or_extend_task(
            car_number=car_number,
            telegram_user_id=created_by_telegram_user_id,
            telegram_chat_id=created_by_telegram_chat_id,
            start_date=start_date,
            end_date=end_date,
        )

        link = self._attach_client(
            task, resolved=resolved, owner_username=owner_username,
            created_by_telegram_user_id=created_by_telegram_user_id,
            created_by_telegram_chat_id=created_by_telegram_chat_id,
            start_date=start_date, end_date=end_date,
        )

        check_result = await self._check_service.check_task(task)

        return DelegatedAddCarOutcome(
            task=task,
            subscription=link.subscription,
            pending_claim=link.pending_claim,
            check_ok=check_result.shows_as_ok,
            new_fines_count=len(check_result.new_fines) if check_result.shows_as_ok else 0,
            claim_link=link.claim_link,
        )

    async def link_client_to_task(
        self,
        task_id: int,
        *,
        created_by_telegram_user_id: int,
        created_by_telegram_chat_id: int,
        owner_username: str,
        today: date,
    ) -> ClientLinkOutcome | None:
        """«🔗 Telegram клиента» на карточке уже добавленной машины: тот же
        механизм, что и у add_delegated_car (резолв @username → подписка,
        иначе pending_claim с одноразовой ссылкой, клиент подтверждает сам),
        но на СУЩЕСТВУЮЩУЮ задачу — без второй задачи мониторинга и без
        внеочередной проверки police.ge. None — задачи нет.
        OwnerResolutionError пробрасывается как у add_delegated_car.

        ClientLinkRefusedError: мониторинг машины выключен (подписка на
        выключенную задачу показала бы клиенту машину включённой без
        проверок) или у этого пользователя уже есть эта машина (вторая строка
        отменила бы его собственное «выключено» и задвоила «Мои авто»).

        Уже известные штрафы номера сразу исключаются из рассылки этой
        привязке (late_link_history_excluder) — ни клиент, ни менеджер не
        получают их как новые; текущее состояние клиент видит в «🔎»."""
        task = self._task_repository.get(task_id)
        if task is None:
            return None
        if task.status != "active":
            raise ClientLinkRefusedError("task_not_active")
        resolved = await resolve_owner_username(
            owner_username,
            user_repository=self._user_repository,
            telegram_client=self._owner_resolver_client,
        )
        if resolved is not None and any(
            subscription.telegram_user_id == resolved.telegram_user_id and subscription.status != "archived"
            for subscription in self._subscription_repository.list_by_car_number(task.car_number)
        ):
            raise ClientLinkRefusedError("already_has_car")
        # Между созданием подписки и исключением известных штрафов нет await:
        # поллер доставки в этом же event loop не увидит её раньше исключения.
        link = self._attach_client(
            task, resolved=resolved, owner_username=owner_username,
            created_by_telegram_user_id=created_by_telegram_user_id,
            created_by_telegram_chat_id=created_by_telegram_chat_id,
            start_date=today, end_date=UNLIMITED_END_DATE,
        )
        if self._late_link_history_excluder is not None:
            self._late_link_history_excluder(link.subscription)
        return link

    def subscriptions_for_task(self, task_id: int) -> list[FineMonitoringSubscription]:
        """Все подписки этой задачи (любого статуса и владельца) — для
        карточки машины менеджера. Только чтение."""
        task = self._task_repository.get(task_id)
        if task is None:
            return []
        return [
            subscription
            for subscription in self._subscription_repository.list_by_car_number(task.car_number)
            if subscription.monitoring_task_id == task_id
        ]

    def manager_client_links(self, task_id: int) -> list[FineMonitoringSubscription]:
        """Привязки клиентов, которые сделал менеджер (created_by_telegram_
        user_id задан): действующие, выключенные и ещё не подтверждённые
        приглашения этой задачи. Подписки, которые клиент оформил сам, сюда
        не входят — менеджер их не отвязывает."""
        return [
            subscription
            for subscription in self.subscriptions_for_task(task_id)
            if subscription.created_by_telegram_user_id is not None
            and subscription.status in ("active", "stopped", "expired", "pending_claim")
        ]

    def unlink_manager_client_links(self, task_id: int, *, only_ids: set[int] | None = None) -> int:
        """«❌ Отвязать Telegram»: архивирует привязки из manager_client_links
        (клиент больше не видит машину и не получает уведомлений, ссылка-
        приглашение гаснет). only_ids — только те, что менеджер видел на
        экране подтверждения (привязка, сделанная после него, не трогается).
        История штрафов и доставок, сама задача мониторинга и подписки,
        оформленные клиентами самостоятельно, не меняются. Возвращает число
        отвязанных."""
        return sum(
            1 for subscription in self.manager_client_links(task_id)
            if (only_ids is None or subscription.id in only_ids)
            and self._subscription_repository.archive(subscription.id)
        )

    def _attach_client(
        self,
        task: FineMonitoringTask,
        *,
        resolved,
        owner_username: str,
        created_by_telegram_user_id: int,
        created_by_telegram_chat_id: int,
        start_date: date,
        end_date: date,
    ) -> ClientLinkOutcome:
        car_number = task.car_number
        if resolved is not None:
            subscription = self._create_or_update_subscription(
                task_id=task.id,
                car_number=car_number,
                telegram_user_id=resolved.telegram_user_id,
                # Приватный чат бота с пользователем в Telegram — это
                # ВСЕГДА его собственный numeric id, независимо от того,
                # начинал ли он уже диалог с ботом (см. owner_resolution.py
                # про разницу между "резолвнуть id" и "смочь доставить").
                telegram_chat_id=resolved.telegram_user_id,
                username=resolved.username or owner_username,
                start_date=start_date,
                end_date=end_date,
                owner_username_hint=owner_username,
                created_by_telegram_user_id=created_by_telegram_user_id,
                created_by_telegram_chat_id=created_by_telegram_chat_id,
            )
            sync_user_and_car(
                self._user_repository,
                telegram_user_id=resolved.telegram_user_id,
                username=resolved.username or owner_username,
                first_name=resolved.first_name,
                last_name=resolved.last_name,
                car_number=car_number,
            )
            return ClientLinkOutcome(subscription=subscription, pending_claim=False, claim_link=None)

        subscription = self._create_or_refresh_pending_claim(
            task_id=task.id,
            car_number=car_number,
            owner_username_hint=owner_username,
            created_by_telegram_user_id=created_by_telegram_user_id,
            created_by_telegram_chat_id=created_by_telegram_chat_id,
            start_date=start_date,
            end_date=end_date,
        )
        return ClientLinkOutcome(
            subscription=subscription, pending_claim=True,
            claim_link=self._build_claim_link(subscription.claim_token),
        )

    async def add_delegated_car_without_client(
        self,
        *,
        created_by_telegram_user_id: int,
        created_by_telegram_chat_id: int,
        car_number: str,
        today: date,
    ) -> AddCarWithoutClientOutcome:
        """Trusted-оператор ставит машину на мониторинг БЕЗ указания
        клиента (см. design: "👤 Добавить Telegram клиента?" → "Отмена" —
        username клиента НЕ обязателен для постановки на мониторинг). НЕ
        создаёт НИКАКОЙ fine_monitoring_subscriptions строки — "без
        фиктивного owner/subscription" (см. design report про пересмотр
        архитектуры: fine_monitoring_tasks = source of truth, subscriptions
        = ТОЛЬКО access/delivery для реальных клиентов). Уведомление о
        найденных штрафах идёт ИСКЛЮЧИТЕЛЬНО через уже существующий
        operator notification mechanism (FineNotificationCoordinator,
        который срабатывает для ЛЮБОЙ задачи независимо от scope/
        subscriptions) — та же видимость, что и у обычной операторской
        машины, поставленной через "fine add". Видимость/действия самого
        trusted-оператора над этой задачей — через task-level admin API
        (list_all_active_tasks/check_now_task/stop_task_for_trusted_admin
        ниже), не через "Мои авто" по подписке.

        Если позже потребуется привязать реального клиента — это ОТДЕЛЬНАЯ
        независимая подписка на ТУ ЖЕ задачу мониторинга через обычный
        add_delegated_car() (архитектура уже поддерживает несколько
        подписок на одну машину) — никакой связи/миграции не требуется."""
        start_date = today
        end_date = UNLIMITED_END_DATE

        task = self._create_or_extend_task(
            car_number=car_number,
            telegram_user_id=created_by_telegram_user_id,
            telegram_chat_id=created_by_telegram_chat_id,
            start_date=start_date,
            end_date=end_date,
        )

        check_result = await self._check_service.check_task(task)

        return AddCarWithoutClientOutcome(
            task=task,
            check_ok=check_result.shows_as_ok,
            new_fines_count=len(check_result.new_fines) if check_result.shows_as_ok else 0,
        )

    def claim(
        self,
        claim_token: str,
        *,
        telegram_user_id: int,
        telegram_chat_id: int,
        telegram_username: str | None,
        first_name: str | None,
        last_name: str | None,
    ) -> ClaimOutcome | None:
        """Обрабатывает "/start claim_<token>" — связывает pending_claim с
        РЕАЛЬНЫМ отправителем этого /start (event.sender_id и данные
        события, никогда не что-то из самого токена, см.
        FineSubscriptionRepository.claim). None — токен не найден, уже
        использован или истёк; вызывающий код (conversation.py) должен
        показать понятную ошибку. Не запускает повторную immediate-
        проверку штрафов — мониторинг уже идёт с момента delegated add_car,
        claim влияет только на то, кому теперь можно доставить уведомление."""
        subscription = self._subscription_repository.claim(
            claim_token,
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            telegram_username=telegram_username,
            now=datetime.now(timezone.utc),
        )
        if subscription is None:
            return None

        sync_user_and_car(
            self._user_repository,
            telegram_user_id=telegram_user_id,
            username=telegram_username,
            first_name=first_name,
            last_name=last_name,
            car_number=subscription.car_number,
        )

        return ClaimOutcome(subscription=subscription)

    def _build_claim_link(self, claim_token: str | None) -> str:
        return f"https://t.me/{self._bot_username}?start=claim_{claim_token}"

    def _create_or_refresh_pending_claim(
        self,
        *,
        task_id: int,
        car_number: str,
        owner_username_hint: str,
        created_by_telegram_user_id: int,
        created_by_telegram_chat_id: int,
        start_date: date,
        end_date: date,
    ) -> FineMonitoringSubscription:
        existing = self._subscription_repository.get_pending_claim_for_task_and_hint(
            task_id, owner_username_hint,
        )
        claim_token = generate_claim_token()
        claim_token_expires_at = datetime.now(timezone.utc) + _CLAIM_TOKEN_TTL

        if existing is not None:
            # Повторное "Добавить авто" тем же (или другим) trusted-
            # оператором на уже приглашённого, но ещё не claimed владельца —
            # продлеваем период и выпускаем свежий токен (старая ссылка
            # погашается автоматически: claim_token в БД перезаписывается,
            # прежнее значение больше нигде не совпадёт).
            return self._subscription_repository.refresh_pending_claim(
                existing.id, start_date=start_date, end_date=end_date,
                claim_token=claim_token, claim_token_expires_at=claim_token_expires_at,
            )

        try:
            return self._subscription_repository.create_pending_claim(
                monitoring_task_id=task_id, car_number=car_number,
                owner_username_hint=owner_username_hint,
                created_by_telegram_user_id=created_by_telegram_user_id,
                created_by_telegram_chat_id=created_by_telegram_chat_id,
                start_date=start_date, end_date=end_date,
                claim_token=claim_token, claim_token_expires_at=claim_token_expires_at,
            )
        except DuplicatePendingClaimError:
            # Гонка между get_pending_claim_for_task_and_hint() и create_
            # pending_claim() — тот же приём, что и в
            # _create_or_update_subscription/FineCheckService.
            refreshed = self._subscription_repository.get_pending_claim_for_task_and_hint(
                task_id, owner_username_hint,
            )
            if refreshed is None:
                raise
            return self._subscription_repository.refresh_pending_claim(
                refreshed.id, start_date=start_date, end_date=end_date,
                claim_token=claim_token, claim_token_expires_at=claim_token_expires_at,
            )

    # ---- общее ----

    def _create_or_extend_task(
        self,
        *,
        car_number: str,
        telegram_user_id: int,
        telegram_chat_id: int,
        start_date: date,
        end_date: date,
    ) -> FineMonitoringTask:
        existing = self._task_repository.get_active_by_car_number(car_number)
        if not existing:
            return self._task_repository.create(
                car_number=car_number,
                label=None,
                start_date=start_date,
                end_date=end_date,
                telegram_chat_id=telegram_chat_id,
                created_by_user_id=telegram_user_id,
                monitoring_scope="client_bot",
            )

        # Задача уже существует (операторская ИЛИ заведённая ранее другим
        # или этим же клиентом/trusted-оператором) — см. design про
        # "минимальную и чистую scheduling-модель": НЕ reset_period() (не
        # сбрасываем чужой период), НЕ трогаем monitoring_scope (операторская
        # остаётся операторской, клиентская — клиентской), только
        # продлеваем период, если новый end_date позже уже сохранённого —
        # никогда не сокращаем. Обычно у номера ровно одна активная
        # задача (то же допущение, что и в reader/commands/fine.py) —
        # берём первую. Один и тот же путь для self-service и delegated —
        # task creation/extension не зависит от того, кто в итоге окажется
        # владельцем-подписчиком.
        task = existing[0]
        if (
            task.created_by_user_id == 0 and task.telegram_chat_id == 0
            and telegram_user_id and telegram_chat_id
        ):
            # Задачу создал MAX (владелец и чат 0, см. reader/max_bot/georgia):
            # первый Telegram-пользователь становится её владельцем — как если
            # бы задачу создал он (без MAX так и было бы).
            self._task_repository.adopt_max_created_task(
                task.id, telegram_chat_id=telegram_chat_id, created_by_user_id=telegram_user_id,
            )
        return self._task_repository.extend_period_if_shorter(task.id, end_date)

    def _create_or_update_subscription(
        self,
        *,
        task_id: int,
        car_number: str,
        telegram_user_id: int,
        telegram_chat_id: int,
        username: str | None,
        start_date: date,
        end_date: date,
        owner_username_hint: str | None = None,
        created_by_telegram_user_id: int | None = None,
        created_by_telegram_chat_id: int | None = None,
    ) -> FineMonitoringSubscription:
        existing = self._subscription_repository.get_active_for_user_and_car(
            telegram_user_id, car_number, today=start_date,
        )
        if existing is None:
            # ИСТЁК (см. задачу "align Georgia user check-now flow",
            # production-пример O127PX62) — get_active_for_user_and_car()
            # выше НЕ находит её (фильтрует по end_date), но в БД это
            # ВСЁ ЕЩЁ 'active'-строка под тем же partial unique index
            # (monitoring_task_id, telegram_user_id) — просто продлеваем
            # её же (update_period), а не создаём вторую (create() упал бы
            # DuplicateActiveSubscriptionError, см.
            # get_active_subscription_for_user_and_task докстрок).
            existing = self._subscription_repository.get_active_subscription_for_user_and_task(
                telegram_user_id, task_id,
            )
        if existing is not None:
            # Повторное "Добавить авто" на ту же машину для того же
            # владельца — обновляем период существующей подписки, дубль не
            # создаём. created_by_*/owner_username_hint НЕ переписываются
            # повторным продлением (см. update_period) — атрибуция
            # "кто и для кого" фиксируется один раз, при первом создании.
            return self._subscription_repository.update_period(
                existing.id, start_date=start_date, end_date=end_date,
            )

        try:
            return self._subscription_repository.create(
                monitoring_task_id=task_id,
                car_number=car_number,
                telegram_user_id=telegram_user_id,
                telegram_chat_id=telegram_chat_id,
                telegram_username=username,
                start_date=start_date,
                end_date=end_date,
                source=_SOURCE,
                owner_username_hint=owner_username_hint,
                created_by_telegram_user_id=created_by_telegram_user_id,
                created_by_telegram_chat_id=created_by_telegram_chat_id,
            )
        except DuplicateActiveSubscriptionError:
            # Гонка между get_active_for_user_and_car() и create() (тот же
            # приём, что и FineCheckService/IntegrityError на detected_fines,
            # см. reader/fines/check_service.py) — кто-то другой (повторное
            # нажатие/два параллельных апдейта) уже создал активную подписку
            # для этой же пары — обновляем её, а не падаем. Тот же
            # date-unaware lookup, что и выше (ИСТЁК-строка тоже должна
            # находиться здесь, не только "по-настоящему" активная).
            refreshed = self._subscription_repository.get_active_for_user_and_car(
                telegram_user_id, car_number, today=start_date,
            ) or self._subscription_repository.get_active_subscription_for_user_and_task(
                telegram_user_id, task_id,
            )
            if refreshed is None:
                raise
            return self._subscription_repository.update_period(
                refreshed.id, start_date=start_date, end_date=end_date,
            )

    def list_my_cars(self, telegram_user_id: int) -> list[FineMonitoringSubscription]:
        """Подписки этого telegram_user_id для car-centric "📋 Мои авто"
        (см. design report про ON/OFF UX) — ЛЮБОЙ статус, КРОМЕ 'archived'
        (см. SubscriptionStatus.archived — "🗑 Удалить автомобиль" должен
        убрать его из этого списка, но не из БД). pending_claim сюда
        никогда не попадает: telegram_user_id для такой строки всегда
        NULL (см. FineSubscriptionRepository.list_by_user), поэтому он не
        может совпасть ни с одним конкретным вызовом этого метода. Никогда
        не возвращает чужие подписки: фильтр по telegram_user_id — на
        уровне SQL (list_by_user), не постфильтром в Python."""
        return [
            subscription for subscription in self._subscription_repository.list_by_user(telegram_user_id)
            if subscription.status != "archived"
        ]

    def list_managed_cars(self, created_by_telegram_user_id: int) -> list[FineMonitoringSubscription]:
        """Delegated-подписки, заведённые ЭТИМ trusted-оператором для
        других людей — отдельно от list_my_cars (см. design report: trusted-
        режим не даёт доступа ко ВСЕМ подпискам системы, только к тем, что
        оператор создал сам)."""
        return self._subscription_repository.list_managed_by_creator(created_by_telegram_user_id)

    def stop_subscription(self, subscription_id: int, *, telegram_user_id: int) -> bool:
        """Останавливает подписку, если telegram_user_id — её владелец
        ИЛИ trusted-оператор, создавший её как delegated (см.
        FineSubscriptionRepository.stop_by_owner_or_creator)."""
        return self._subscription_repository.stop_by_owner_or_creator(
            subscription_id, telegram_user_id=telegram_user_id,
        )

    # ---- car-centric "📋 Мои авто" ON/OFF/Delete (см. design report про
    # переработку UX) — та же ownership-проверка (get_actionable_
    # subscription: владелец ИЛИ trusted-создатель), что и у 🔎/⛔ выше, НЕ
    # расширенная и НЕ суженная специально для этих трёх действий (см.
    # задачу: "не расширять Delete permissions автоматически только потому
    # что actor trusted"). ----

    def turn_off_car(
        self, subscription_id: int, *, telegram_user_id: int,
    ) -> FineMonitoringSubscription | None:
        """ON -> OFF (status='stopped', см. SubscriptionStatus). None —
        подписка не найдена/не принадлежит telegram_user_id (ownership,
        см. get_actionable_subscription), ИЛИ она не 'active' прямо
        сейчас (уже stopped/expired/pending_claim/archived — этот вызов
        предназначен ИСКЛЮЧИТЕЛЬНО для явного ON -> OFF, не для чего-либо
        ещё). Автомобиль остаётся в БД и в "Мои авто" (см. list_my_cars) —
        просто перестаёт быть actionable для фонового мониторинга (см.
        FineMonitoringSubscription.is_effectively_active)."""
        subscription = self.get_actionable_subscription(subscription_id, telegram_user_id=telegram_user_id)
        if subscription is None or subscription.status != "active":
            return None

        stopped = self._subscription_repository.stop_by_owner_or_creator(
            subscription_id, telegram_user_id=telegram_user_id,
        )
        if not stopped:
            return None
        return self._subscription_repository.get(subscription_id)

    def turn_on_car(
        self, subscription_id: int, *, telegram_user_id: int, today: date,
    ) -> FineMonitoringSubscription | None:
        """OFF -> ON — реактивирует СУЩЕСТВУЮЩУЮ подписку (см.
        FineSubscriptionRepository.reactivate), никогда не создаёт вторую.
        None — подписка не найдена/не принадлежит telegram_user_id, она не
        'stopped'/'expired' прямо сейчас, либо реактивация не удалась (см.
        reactivate() — например, гоночный конфликт с уже активной другой
        строкой того же (task, user)).

        Мониторинг бессрочный (см. задачу "убрать выбор срока
        мониторинга") — после включения подписка не истекает
        (UNLIMITED_END_DATE). Подписка, чей срок истёк до перехода на
        бессрочный мониторинг ('expired', или ещё 'active' с прошедшим
        end_date — до ближайшего expire_elapsed()), включается так же, как
        'stopped': для пользователя это просто выключенный автомобиль (см.
        texts.car_monitoring_state) — но ТОЛЬКО его явным нажатием, массово
        такие подписки не включаются. start_date сохраняется, если старый
        срок ещё не прошёл, иначе — today.

        Также приводит саму FineMonitoringTask в активное состояние, если
        она успела стать completed/archived, пока ВСЕ её подписчики были
        stopped/expired (см. _ensure_task_active_for_period) — иначе
        status='active' у подписки ничего бы не значил: фоновый FineJob
        всё равно не проверял бы неактивную задачу. Но если номер уже
        проверяется ДРУГОЙ активной задачей (старая задача завершена, номер
        позже добавили заново), подписка переезжает на неё, а старая задача
        не поднимается: две активные задачи на один номер — каждый штраф
        сохранялся бы и доставлялся дважды.

        Если у владельца на этой машине уже есть другая активная строка
        (так оставлял прежний сценарий продления через "➕ Добавить авто"),
        включается она, а устаревший дубль уходит в архив — возвращается
        та, активная подписка."""
        subscription = self.get_actionable_subscription(subscription_id, telegram_user_id=telegram_user_id)
        if subscription is None or subscription.is_effectively_active(today=today):
            return None
        if subscription.status not in ("stopped", "expired", "active"):
            return None

        start_date = subscription.start_date if subscription.end_date >= today else today
        end_date = UNLIMITED_END_DATE
        task_id = self._task_id_to_monitor(subscription)

        sibling = self._subscription_repository.get_active_subscription_for_user_and_task(
            subscription.telegram_user_id, task_id,
        ) if subscription.telegram_user_id is not None else None
        if sibling is not None and sibling.id != subscription.id:
            if not is_unlimited_end_date(sibling.end_date):
                self._subscription_repository.update_period(
                    sibling.id,
                    start_date=sibling.start_date if sibling.end_date >= today else today,
                    end_date=end_date,
                )
            self._subscription_repository.archive(subscription.id)
            self._ensure_task_active_for_period(task_id, start_date=today, end_date=end_date)
            return self._subscription_repository.get(sibling.id)

        if task_id != subscription.monitoring_task_id and not self._subscription_repository.move_to_task(
            subscription.id, task_id,
        ):
            return None

        if subscription.status == "active":
            # Срок уже прошёл, но expire_elapsed() ещё не перевёл строку в
            # 'expired' — статус и так 'active', меняется только срок.
            self._subscription_repository.update_period(
                subscription_id, start_date=start_date, end_date=end_date,
            )
        elif not self._subscription_repository.reactivate(
            subscription_id, start_date=start_date, end_date=end_date,
        ):
            return None

        self._ensure_task_active_for_period(task_id, start_date=start_date, end_date=end_date)

        return self._subscription_repository.get(subscription_id)

    def _task_id_to_monitor(self, subscription: FineMonitoringSubscription) -> int:
        """Задача, на которой подписка должна оказаться после включения (см.
        turn_on_car): своя, если она активна; иначе уже активная задача
        того же номера (то же допущение "одна активная задача на номер",
        что и у _create_or_extend_task); иначе своя — её поднимет
        _ensure_task_active_for_period."""
        task = self._task_repository.get(subscription.monitoring_task_id)
        if task is not None and task.status == "active":
            return task.id
        active = self._task_repository.get_active_by_car_number(subscription.car_number)
        return active[0].id if active else subscription.monitoring_task_id

    def _ensure_task_active_for_period(
        self, task_id: int, *, start_date: date, end_date: date,
    ) -> None:
        """См. turn_on_car — та же пара операций, что и у _create_or_
        extend_task() при обычном "➕ Добавить авто", но по УЖЕ известному
        task_id (подписка всегда указывает на конкретную существующую
        задачу), а не по car_number: если задача сейчас не 'active'
        (completed/архивная), возвращаем её в активный режим с новым
        периодом; если уже 'active' — только продлеваем end_date, если
        новый период длиннее (никогда не сокращаем чужой/более длинный
        период — см. extend_period_if_shorter)."""
        task = self._task_repository.get(task_id)
        if task is None:
            return
        if task.status != "active":
            self._task_repository.return_to_active_monitoring(
                task_id, start_date=start_date, end_date=end_date,
            )
        else:
            self._task_repository.extend_period_if_shorter(task_id, end_date)

    def delete_car(self, subscription_id: int, *, telegram_user_id: int) -> bool:
        """🗑 Удалить автомобиль — soft delete (status='archived', см.
        FineSubscriptionRepository.archive), ОТДЕЛЬНОЕ действие от OFF:
        разрешено из любого текущего статуса (ON, OFF, истёкшего), не
        только 'active'/'stopped'. historical detected_fines/client_fine_
        deliveries не затрагиваются вовсе — soft delete трогает только эту
        строку. Повторное "➕ Добавить авто" на тот же номер после этого
        создаёт НОВУЮ подписку (archived не считается "уже есть активная",
        см. _create_or_update_subscription)."""
        subscription = self.get_actionable_subscription(subscription_id, telegram_user_id=telegram_user_id)
        if subscription is None:
            return False
        return self._subscription_repository.archive(subscription_id)

    # ---- 🔎 Проверить сейчас / ⛔ Остановить мониторинг (см. design report
    # Stage 4, раздел "UI completion") ----

    def list_actionable_subscriptions(
        self, telegram_user_id: int,
    ) -> list[FineMonitoringSubscription]:
        """Подписки, которые этот пользователь может вручную проверить
        через "🔎 Проверить сейчас" — свои (owner) плюс delegated, которые
        он создал (creator), в статусе active/pending_claim/stopped/expired
        (см. _CHECK_NOW_STATUSES — OFF НЕ исключает ручную проверку, только
        фоновый мониторинг). Дедуп по id — та же строка МОЖЕТ оказаться и
        "своей", и "созданной им" одновременно (trusted-оператор поставил
        машину на мониторинг для самого себя).

        Просроченные (end_date < today — до перехода на бессрочный
        мониторинг) НЕ исключаются (см. задачу "align Georgia user
        check-now flow" — production-пример O127PX62: раньше истёкшая
        машина молча пропадала из этого списка) — для пользователя это
        выключенный автомобиль, handle_check_now_choice() проверяет его
        так же, как любой другой. Исключён только archived
        (_CHECK_NOW_STATUSES).

        НЕ дедуплицирует по car_number/monitoring_task_id — если у
        пользователя ЕСТЬ две отдельные subscription-строки на один и тот
        же номер (см. production-пример E911EE95, задача "fix: allow
        manual checks for stopped Georgia cars"), обе попадут в список
        отдельными пунктами (тот же принцип, что и в "📋 Мои авто" — этот
        метод показывает РЕАЛЬНЫЕ строки БД, не пытается угадать, какая
        из двух "правильная")."""
        own = self._subscription_repository.list_by_user(telegram_user_id)
        managed = self._subscription_repository.list_managed_by_creator(telegram_user_id)

        seen_ids = {s.id for s in own}
        combined = own + [s for s in managed if s.id not in seen_ids]

        return [s for s in combined if s.status in _CHECK_NOW_STATUSES]

    def get_actionable_subscription(
        self, subscription_id: int, *, telegram_user_id: int,
    ) -> FineMonitoringSubscription | None:
        """None, если подписка не существует ИЛИ telegram_user_id не её
        владелец и не создавший её trusted-оператор — единственная
        server-side проверка владения перед 🔎/⛔ (см. design report:
        "никаких действий с чужими subscriptions по callback payload").
        callback_data несёт только subscription_id (публичный, не секрет) —
        доказательством авторизации служит ИСКЛЮЧИТЕЛЬНО этот запрос к БД,
        а не сам факт, что id пришёл в правильном формате."""
        subscription = self._subscription_repository.get(subscription_id)
        if subscription is None:
            return None
        if telegram_user_id in (subscription.telegram_user_id, subscription.created_by_telegram_user_id):
            return subscription
        return None

    async def check_now(
        self, subscription_id: int, *, telegram_user_id: int,
        on_check_started: Callable[[], Awaitable[None]] | None = None,
    ) -> CheckNowOutcome | None:
        """None — подписка не найдена/не принадлежит/не создана этим
        пользователем (см. get_actionable_subscription) — вызывающий код
        должен показать "недоступно", ничего не проверяя.
        CHECK_ALREADY_IN_PROGRESS — проверка этой же задачи (task.id) уже
        выполняется прямо сейчас (см. "Fix the Georgia public bot Check Now
        flow") — вызывающий код должен ничего не отправлять, кроме уже
        сделанного event.answer() (см. handlers.py).

        Иначе — ТОТ ЖЕ FineCheckService.check_task(), что и у фонового
        FineJob/ClientFineJob и у self-service/delegated add_car — никакой
        отдельной реализации проверки/обхода дедупа (см. явное требование
        задачи). flush_pending() здесь намеренно НЕ вызывается — та же
        причина, что и в add_car()/add_delegated_car(): NotificationFlushJob
        (см. reader/jobs/notification_flush_job.py) в main-процессе
        подхватит результат в течение ~30 секунд, без риска double-send
        между процессами.

        on_check_started — опциональный хук (см. "Fix the Georgia public
        bot Check Now flow"), awaited РОВНО ОДИН раз, сразу после того, как
        guard успешно захвачен и ПЕРЕД медленным check_task_or_read_cached()
        — handlers.py использует это, чтобы отправить "⏳" именно в этот
        момент, а не раньше (дубль-клик до этой точки не должен порождать
        второй "⏳", см. CHECK_ALREADY_IN_PROGRESS выше)."""
        subscription = self.get_actionable_subscription(subscription_id, telegram_user_id=telegram_user_id)
        if subscription is None:
            return None

        task = self._task_repository.get(subscription.monitoring_task_id)
        if task is None:
            return None

        if not await self._enter_task_check(task.id):
            return CHECK_ALREADY_IN_PROGRESS
        try:
            if on_check_started is not None:
                await on_check_started()

            # check_task_or_read_cached (не check_task()) — см. задачу "back
            # off when police.ge is unavailable" + "EMERGENCY MODE USER
            # BEHAVIOR": circuit breaker открыт -> читаем последнее
            # достоверное состояние из нашей БД, БЕЗ единого обращения к
            # police.ge и БЕЗ предупреждения пользователю (см. check_service.py
            # докстрок).
            check_result = await self._check_service.check_task_or_read_cached(task)

            return CheckNowOutcome(
                car_number=subscription.car_number,
                check_ok=check_result.shows_as_ok,
                fines=check_result.current_fines if check_result.shows_as_ok else [],
                is_owner=subscription.telegram_user_id == telegram_user_id,
                provider_unavailable=check_result.provider_unavailable,
                subscription_id=subscription.id,
            )
        finally:
            # try/finally (а не просто код после await) — освобождает guard
            # на ВСЕХ путях выхода, включая asyncio.CancelledError (см.
            # задачу: "released after... cancellation") — finally
            # выполняется даже когда эта корутина отменена снаружи.
            self._release_task_check(task.id)

    # ---- trusted-operator task-level admin (см. design report: пересмотр
    # архитектуры — fine_monitoring_tasks = source of truth автомобилей/
    # monitoring jobs, subscriptions = ТОЛЬКО access/delivery для реальных
    # клиентов). Авторизация ("is_trusted") — ИСКЛЮЧИТЕЛЬНО ответственность
    # вызывающего кода (ConversationController._is_trusted(), сверяет
    # numeric event.sender_id с config public_bot.trusted_operator_user_ids
    # заново на КАЖДОМ вызове) — ни один метод здесь сам эту проверку не
    # делает и не имеет доступа к конфигу trusted-списка. task_id,
    # приходящий из callback_data, — публичный идентификатор, НЕ
    # доказательство авторизации сам по себе (тот же принцип, что и у
    # subscription_id для 🔎/⛔ выше) — get_active_task_for_trusted_admin()
    # обязателен перед любым действием. ----

    def list_all_active_tasks(self) -> list[FineMonitoringTask]:
        """ВСЕ активные задачи мониторинга — операторские И клиентские,
        с subscription и без неё (см. design report) — полный аналог уже
        существующего reader/commands/fine.py::_handle_list
        (FineMonitoringTaskRepository.list_active(), тот же метод, никакой
        второй реализации). reader/commands/fine.py/FineJob/monitoring
        scopes/dedup этим не затрагиваются — только чтение.

        Используется ТОЛЬКО ⛔ Остановить мониторинг (picker, см. design
        report: "пока существующую реализацию не переделывай") — 📋 Мои
        авто теперь пагинирован (см. count_active_tasks/
        list_active_tasks_page ниже), полный список без limit ей больше не
        нужен."""
        return self._task_repository.list_active()

    def count_active_tasks(self) -> int:
        """Общее число активных задач — используется ТОЛЬКО для вычисления
        числа страниц 📋 Мои авто (см. design report: пагинация вместо
        hard cap "первые 50 из N")."""
        return self._task_repository.count_active()

    def list_active_tasks_page(self, *, page: int, page_size: int) -> list[FineMonitoringTask]:
        """Одна страница активных задач (0-indexed page) — см. design
        report: "по 10 машин на страницу", "стабильная сортировка"
        (FineMonitoringTaskRepository.list_active_page() — ORDER BY id ASC).
        Границы page (отрицательный/за пределами общего числа страниц) —
        ответственность вызывающего кода (ConversationController), не
        проверяются здесь: этот метод просто возвращает то, что просят,
        пустой список для заведомо невалидного offset."""
        offset = page * page_size
        return self._task_repository.list_active_page(offset=offset, limit=page_size)

    def count_all_tasks(self) -> int:
        """Общее число ВСЕХ задач (любой status) — используется для
        пагинации manager-facing "📋 Мои авто" ON/OFF (см. design report:
        менеджер должен видеть и OFF-машины, не только активные), в
        отличие от count_active_tasks() выше, который остаётся
        потребителем ТОЛЬКО ⛔ picker'а (без изменений)."""
        return self._task_repository.count_all()

    def list_all_tasks_page(self, *, page: int, page_size: int) -> list[FineMonitoringTask]:
        """Как list_active_tasks_page(), но БЕЗ фильтра по status (см.
        FineMonitoringTaskRepository.list_all_page) — см. design report
        про per-car ON/OFF toggle в "📋 Мои авто" для менеджера."""
        offset = page * page_size
        return self._task_repository.list_all_page(offset=offset, limit=page_size)

    def owner_telegram_user_id_for_car(self, car_number: str, *, today: date) -> int | None:
        """Numeric telegram_user_id первого (стабильно — ORDER BY id ASC,
        см. list_active_subscribers_for_car) активного подписчика этого
        номера — ТОЛЬКО для manager-facing "📋 Мои авто" (см. задачу
        "показывать владельца в manager car list"), чисто display: НЕ
        identity/authorization, ничей доступ этим не расширяется и не
        проверяется. Несколько активных подписчиков на одну машину
        теоретически возможны — берётся первый, а не "все" (упрощение,
        достаточное для display одной строки). None — ни одного активного
        подписчика (например, задача без клиента, см.
        add_delegated_car_without_client) — вызывающий код тогда не
        показывает username вовсе."""
        subscribers = self._subscription_repository.list_active_subscribers_for_car(
            car_number, today=today,
        )
        return subscribers[0].telegram_user_id if subscribers else None

    def get_task_for_trusted_admin(self, task_id: int) -> FineMonitoringTask | None:
        """Как get_active_task_for_trusted_admin(), но БЕЗ требования
        status == 'active' — используется manager-facing ON/OFF toggle
        (см. design report): задача может быть уже OFF (stopped/
        completed), и её всё равно нужно найти, чтобы показать экран
        "▶️ Продолжить мониторинг"/переключить обратно на ON. None —
        ТОЛЬКО если задача не существует вовсе."""
        return self._task_repository.get(task_id)

    def resume_task_for_trusted_admin(
        self, task_id: int, *, today: date,
    ) -> FineMonitoringTask | None:
        """▶️ Продолжить мониторинг (см. design report про manager-facing
        ON/OFF) — переиспользует УЖЕ существующий
        FineMonitoringTaskRepository.return_to_active_monitoring() (тот же
        метод, что и у архивных задач, см. его докстрок): мониторинг
        включается бессрочно ([today, UNLIMITED_END_DATE], срок больше не
        выбирается — см. задачу "убрать выбор срока мониторинга"), status
        возвращается в 'active', архивный режим (если был) выключается.
        Работает независимо от текущего status задачи (active/stopped/
        completed) — идемпотентно безопасно вызвать даже для уже активной
        задачи.

        Клиентские подписки, отключённые предыдущим ⛔ менеджера, возвращаются
        (см. resume_task_with_client_subscriptions).

        None — задача не существует."""
        outcome = self.resume_task_with_client_subscriptions(task_id, today=today)
        return outcome.task if outcome is not None else None

    def resume_task_with_client_subscriptions(
        self, task_id: int, *, today: date, now: datetime | None = None,
    ) -> TrustedResumeOutcome | None:
        """▶️ менеджера: включает задачу (как resume_task_for_trusted_admin) и
        возвращает клиентские подписки, которые отключило ИМЕННО последнее ⛔
        менеджера по этой задаче и которые с тех пор никто не менял (см.
        FineSubscriptionRepository.restore_after_manager_resume): решения
        клиентов (выключил сам до или после, удалил машину), истёкшие
        приглашения и подписки без записи о причине отключения не трогаются.
        Для каждой восстановленной подписки все уже известные штрафы номера
        явно исключаются из рассылки — после включения клиент получает
        только новые штрафы. Повторное нажатие ничего не восстанавливает и
        ничего не дублирует. Без restored_history_excluder подписки не
        восстанавливаются.

        None — задача не существует."""
        task = self._task_repository.get(task_id)
        if task is None:
            return None

        self._task_repository.return_to_active_monitoring(
            task_id, start_date=today, end_date=UNLIMITED_END_DATE,
        )
        restored: list[FineMonitoringSubscription] = []
        moment = now or datetime.now(timezone.utc).replace(tzinfo=None)
        if self._restored_history_excluder is not None:
            # Исключение известных штрафов — ДО включения каждой подписки (см.
            # restore_after_manager_resume): сбой посередине ничего не включает.
            restored, outcomes = self._subscription_repository.restore_after_manager_resume(
                task_id, now=moment, before_restore=self._restored_history_excluder,
            )
            if outcomes:
                logger.info(
                    "Georgia manager resume task=%d: client subscriptions %s",
                    task_id, ", ".join(f"{name}={count}" for name, count in sorted(outcomes.items())),
                )
        restored_external = 0
        if self._external_subscribers is not None:
            try:
                restored_external = self._external_subscribers.restore_after_manager_resume(task_id, now=moment)
            except Exception:
                logger.exception("Georgia manager resume task=%d: external subscriptions not restored", task_id)
        return TrustedResumeOutcome(
            task=self._task_repository.get(task_id), restored_subscriptions=restored,
            restored_external_count=restored_external,
        )

    def get_active_task_for_trusted_admin(self, task_id: int) -> FineMonitoringTask | None:
        """None — задача не существует ИЛИ уже не 'active' (завершена/
        остановлена) — единственная server-side проверка СУЩЕСТВОВАНИЯ и
        АКТУАЛЬНОСТИ задачи перед task-level 🔎/⛔ (см. design report:
        "task_id считать только идентификатором, не authorization").
        Проверку самого is_trusted() этот метод НЕ делает — она уже должна
        быть сделана вызывающим кодом ДО обращения сюда (см. докстрок
        класса выше)."""
        task = self._task_repository.get(task_id)
        if task is None or task.status != "active":
            return None
        return task

    def count_active_or_pending_subscribers_for_task(self, task_id: int) -> int:
        """Сколько ещё actionable (active/pending_claim) client-подписок у
        этой задачи — используется ПЕРЕД показом подтверждения ⛔, чтобы
        честно предупредить trusted-оператора, что остановка затронет
        клиента(ов), а не только его самого (см. design report)."""
        count = self._subscription_repository.count_active_or_pending_for_task(task_id)
        if self._external_subscribers is not None:
            try:
                count += self._external_subscribers.count_active_for_task(task_id)
            except Exception:
                logger.exception("Georgia task=%d: external subscribers not counted", task_id)
        return count

    async def check_now_task(self, task_id: int) -> CheckNowOutcome | None:
        """Task-level 🔎 Проверить сейчас для trusted-оператора ПО task_id —
        БЕЗ привязки к subscription вовсе (см. design report: "наличие
        fine_monitoring_subscription для trusted operator НЕ требуется").
        None — задача не существует/не активна (см.
        get_active_task_for_trusted_admin). Иначе — ТОТ ЖЕ
        FineCheckService.check_task()/дедуп, что и везде — никакой
        отдельной реализации проверки.

        Переиспользуется check_now_task_by_car_number() ниже — единственный
        UI-путь к 🔎 для trusted-оператора теперь ввод номера (см. design
        report: "искать автомобиль в списке неудобно"), но сам примитив
        "проверить конкретную активную задачу по id" остаётся отдельным,
        независимо тестируемым методом."""
        task = self.get_active_task_for_trusted_admin(task_id)
        if task is None:
            return None

        # check_task_or_read_cached — см. check_now() выше, тот же приём.
        check_result = await self._check_service.check_task_or_read_cached(task)

        return CheckNowOutcome(
            car_number=task.car_number,
            check_ok=check_result.shows_as_ok,
            fines=check_result.current_fines if check_result.shows_as_ok else [],
            is_owner=False,  # task-level admin — всегда trusted-оператор, не владелец
            provider_unavailable=check_result.provider_unavailable,
        )

    async def check_now_task_by_car_number(self, car_number: str) -> CheckNowOutcome | None:
        """Trusted-operator task-level 🔎 Проверить сейчас ПО НОМЕРУ (см.
        design report: ввод номера вместо списка — "искать автомобиль в
        списке неудобно") — ищет active fine_monitoring_task напрямую по
        car_number, subscription не требуется вовсе. None — такой активной
        задачи нет (car_number НЕ добавляется автоматически — вызывающий
        код должен показать "не найден", а не молча создать мониторинг)."""
        tasks = self._task_repository.get_active_by_car_number(car_number)
        if not tasks:
            return None
        # Обычно у номера ровно одна активная задача — то же допущение,
        # что и в reader/commands/fine.py::_handle_check/_handle_stop.
        return await self.check_now_task(tasks[0].id)

    async def check_now_task_by_car_number_guarded(
        self, car_number: str, *, on_check_started: Callable[[], Awaitable[None]] | None = None,
    ) -> CheckNowOutcome | object | None:
        """То же, что check_now_task_by_car_number() (тот же check_now_task()
        с check_task_or_read_cached()), но с guard'ом _check_in_progress по
        task.id и хуком on_check_started, как у check_now(): для кнопок
        trusted-менеджера (см. ConversationController.
        _trusted_plate_check_from_button), где двойное нажатие не должно
        запускать вторую проверку задачи, а "⏳" должно появиться. Текстовый
        ввод номера по-прежнему идёт через check_now_task_by_car_number().
        None — у номера нет активной задачи."""
        tasks = self._task_repository.get_active_by_car_number(car_number)
        if not tasks:
            return None
        task_id = tasks[0].id  # то же допущение, что и в check_now_task_by_car_number()
        if not await self._enter_task_check(task_id):
            return CHECK_ALREADY_IN_PROGRESS
        try:
            if on_check_started is not None:
                await on_check_started()
            return await self.check_now_task(task_id)
        finally:
            self._release_task_check(task_id)

    def has_active_task_for_car(self, car_number: str) -> bool:
        """Есть ли у номера active fine_monitoring_task — ТОТ ЖЕ источник,
        что и у check_now_task_by_car_number() выше, но без проверки: по
        нему ConversationController решает ДО запроса к police.ge, идти ли
        существующим task-level путём (активная задача — без изменений)
        или разовой проверкой без сохранения (см. check_plate_once)."""
        return bool(self._task_repository.get_active_by_car_number(car_number))

    async def check_plate_once(
        self, car_number: str, *, telegram_user_id: int,
        on_check_started: Callable[[], Awaitable[None]] | None = None,
    ) -> OneOffCheckResult | object:
        """Разовая проверка номера trusted-менеджером БЕЗ сохранения (см.
        задачу "GE-1" и FineCheckService.check_plate_readonly) — ни задача,
        ни подписка, ни detected_fines не создаются и не меняются, поэтому
        ни одно уведомление не запускается. Авторизация — забота
        вызывающего кода (ConversationController._is_trusted), как и у
        остальных trusted-методов этого сервиса.

        CHECK_ALREADY_IN_PROGRESS — не больше одной такой проверки на номер
        и одной на менеджера одновременно (повторный ввод номера или второй
        клик, пока первая проверка ещё идёт). on_check_started — тот же
        хук, что и у check_now(): awaited РОВНО ОДИН раз, сразу после
        захвата guard'а и ДО медленного запроса к police.ge/REDNET."""
        if (
            car_number in self._one_off_plates_in_progress
            or telegram_user_id in self._one_off_users_in_progress
        ):
            return CHECK_ALREADY_IN_PROGRESS
        self._one_off_plates_in_progress.add(car_number)
        self._one_off_users_in_progress.add(telegram_user_id)
        try:
            if on_check_started is not None:
                await on_check_started()
            return await self._check_service.check_plate_readonly(car_number)
        finally:
            # См. check_now(): finally освобождает guard и при отмене.
            self._one_off_plates_in_progress.discard(car_number)
            self._one_off_users_in_progress.discard(telegram_user_id)

    def find_representative_task_for_inactive_car(self, car_number: str) -> FineMonitoringTask | None:
        """Trusted-operator "🔎 Проверить сейчас" по номеру (см. задачу
        "expired Georgia Check Now UX") — вызывается ПОСЛЕ того, как
        check_now_task_by_car_number() вернул None (нет active задачи):
        ищет ЛЮБУЮ историческую (completed/stopped) задачу этого
        car_number через list_tasks_for_car() (тот же источник, что и у
        Search), чтобы показать "мониторинг завершён/выключен"-карточку
        вместо голого "не найден". None — для этого car_number вообще нет
        ни одной задачи (вызывающий код должен показать старый NOT_FOUND).

        Несколько исторических задач на один car_number (редкий, но
        возможный случай дублирующихся строк на один physical car, см.
        design report про check_plate_for_tasks) — выбирается ОДНА
        representative-задача, ТОТ ЖЕ tie-break, что и у
        FineCheckService._pick_freshest_task/FineMonitoringTaskRepository.
        list_debt_car_groups() (max last_successful_checked_at, при
        равенстве — больший task.id), а не новая формула — см. design
        report про переиспользование уже существующего project-wide
        соглашения."""
        tasks = self.list_tasks_for_car(car_number)
        if not tasks:
            return None
        return max(
            tasks,
            key=lambda t: (t.last_successful_checked_at or datetime.min.replace(tzinfo=timezone.utc), t.id),
        )

    async def check_now_task_for_search(
        self, task_id: int, *, on_check_started: Callable[[], Awaitable[None]] | None = None,
    ) -> CheckNowOutcome | None:
        """Как check_now_task(), но БЕЗ требования status=='active' (см.
        get_task_for_trusted_admin вместо get_active_task_for_trusted_admin)
        — manager/trusted Search (см. задачу) должен показывать реальный
        текущий долг даже для OFF/completed задачи (тот же принцип, что и у
        manager car list, который тоже показывает OFF-машины, а не только
        активные, см. SubscriptionService.list_all_tasks_page). ТОТ ЖЕ
        FineCheckService.check_task() — никакой отдельной реализации
        проверки/расчёта штрафов. None — задача не существует.
        CHECK_ALREADY_IN_PROGRESS/on_check_started — см. check_now() выше,
        ТОТ ЖЕ guard (общий self._check_in_progress, ключ — task.id) — так
        owner-инициированный check_now() и trusted Search для ОДНОЙ и той же
        задачи корректно не дублируют друг друга."""
        task = self.get_task_for_trusted_admin(task_id)
        if task is None:
            return None

        if not await self._enter_task_check(task.id):
            return CHECK_ALREADY_IN_PROGRESS
        try:
            if on_check_started is not None:
                await on_check_started()

            check_result = await self._check_service.check_task(task)

            return CheckNowOutcome(
                car_number=task.car_number,
                check_ok=check_result.shows_as_ok,
                fines=check_result.current_fines if check_result.shows_as_ok else [],
                is_owner=False,
                provider_unavailable=check_result.provider_unavailable,
            )
        finally:
            self._release_task_check(task.id)

    def list_tasks_for_car(self, car_number: str) -> list[FineMonitoringTask]:
        """ВСЕ fine_monitoring_tasks с этим car_number, ЛЮБОГО статуса (см.
        FineMonitoringTaskRepository.list_by_car_number) — источник задач
        для manager/trusted Search по номеру, включая задачи БЕЗ единого
        подписчика (см. add_delegated_car_without_client) — такие задачи
        list_subscriptions_for_car() выше не найдёт вовсе (нет ни одной
        строки в fine_monitoring_subscriptions), но они всё равно валидный
        результат поиска по номеру (owner отображается как "—", тот же
        принцип, что и в manager car list)."""
        return self._task_repository.list_by_car_number(car_number)

    def list_subscriptions_for_car(self, car_number: str) -> list[FineMonitoringSubscription]:
        """ВСЕ подписки (любого владельца) на этот car_number, КРОМЕ
        'archived' (см. FineSubscriptionRepository.list_by_car_number) —
        источник владельцев для manager/trusted Search по номеру (см.
        задачу п.6/п.7: "не делать dedup, показать каждую связь отдельно",
        "использовать наиболее прямую существующую связь с numeric
        telegram_user_id" — subscription.telegram_user_id ИМЕННО такая
        связь, прямее, чем "первый активный подписчик", используемый в
        manager car list). archived исключается тем же принципом, что и у
        list_my_cars — удалённый пользователем автомобиль не должен
        находиться Search'ем как всё ещё "его"."""
        return [
            subscription for subscription in self._subscription_repository.list_by_car_number(car_number)
            if subscription.status != "archived"
        ]

    def list_subscriptions_for_cars(self, car_numbers: list[str]) -> list[FineMonitoringSubscription]:
        """list_subscriptions_for_car() сразу для нескольких номеров — ОДИН
        запрос (см. FineSubscriptionRepository.list_by_car_numbers),
        источник привязанных пользователей для debt-списка 📊 Статистика
        (см. ConversationController._debt_owners_by_car). archived
        исключается по тому же принципу: удалённый пользователем
        автомобиль больше не "его"."""
        return [
            subscription for subscription in self._subscription_repository.list_by_car_numbers(car_numbers)
            if subscription.status != "archived"
        ]

    def get_telegram_profiles(self, telegram_user_ids: list[int]) -> dict[int, TelegramUserInfo]:
        """Telegram-профили (имя/username) из users одним запросом — запасной
        источник для debt-списка 📊 Статистика: клиент, которому машину
        добавил менеджер (add_delegated_car), мог ни разу не написать боту
        (его нет в bot_known_users), но его профиль сохранён в users при
        добавлении (см. sync_user_and_car). Только чтение по numeric id
        САМОГО подписчика — никаких новых записей пользователей."""
        return self._user_repository.get_many(telegram_user_ids)

    def stop_task_for_trusted_admin(self, task_id: int, *, stopped_by: int | None = None) -> bool:
        """Task-level ⛔ Остановить мониторинг для trusted-оператора —
        останавливает саму задачу (тот же task_repository.set_status(...,
        "stopped"), что и у reader/commands/fine.py::_handle_stop — не
        новая семантика lifecycle), а НЕ отдельную subscription.

        Одновременно останавливает ВСЕ ещё actionable (active/
        pending_claim) client-подписки этой задачи (см.
        FineSubscriptionRepository.stop_all_for_task) — см. design report:
        "не оставляй после этого misleading active subscriptions" — клиент
        не должен продолжать видеть "✅ Активен" в "Мои авто" для задачи,
        которую только что остановил trusted-оператор. Переиспользует уже
        существующий статус 'stopped' (тот же путь отображения, что и при
        обычном user-initiated Stop) — новой колонки/статуса не требуется.

        Какие подписки отключены этим действием, записывается (stopped_by —
        менеджер): по этой записи ▶️ вернёт ровно их (см.
        resume_task_with_client_subscriptions).

        False — задача не существует/уже не активна (см.
        get_active_task_for_trusted_admin) — вызывающий код не должен
        показывать "остановлено" в этом случае."""
        task = self.get_active_task_for_trusted_admin(task_id)
        if task is None:
            return False

        self._task_repository.set_status(task_id, "stopped")
        self._subscription_repository.stop_all_for_task_by_manager(task_id, stopped_by=stopped_by)
        if self._external_subscribers is not None:
            try:
                self._external_subscribers.stop_for_task_by_manager(task_id, stopped_by=stopped_by)
            except Exception:
                logger.exception("Georgia manager stop task=%d: external subscriptions not stopped", task_id)
        return True
