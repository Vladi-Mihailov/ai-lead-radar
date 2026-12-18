"""MAX-бот Грузии внутри процесса @GEShtrafbot (reader/max_bot/georgia/):
сквозные сценарии через настоящие репозитории SQLite, FineCheckService,
SubscriptionService, ConversationController и PayableAmountService — те же
объекты, что у Telegram-бота. police.ge, Georgian Card, MAX API и Telegram —
заглушки. Номера, ID и имена синтетические.

По пунктам аудита PR #74: ⏳ при добавлении/проверке; суммы как у Telegram;
нет «чужих» оплаченных; общий circuit breaker и guard проверки задачи;
MAX-подписки в автоматических проверках суммы и в ⛔/▶️ менеджера; точка
отсчёта только по живой проверке; «штрафов нет» в MAX; пауза; MAX выключен —
ничего не запускается. По замечаниям ревью Turkey: без всплеска истории после
простоя MAX; точка отсчёта не сдвигается назад; сбой сборки хуков не мешает
Telegram; «уже проверяется» — по (MAX-пользователь, номер); недоступным
MAX-получателям — ни уведомлений, ни сессий Georgian Card."""

import asyncio
import functools
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.fines.check_service import FineCheckService  # noqa: E402
from reader.fines.detected_fine_repository import DetectedFineRepository  # noqa: E402
from reader.fines.georgian_card_client import AmountQuote  # noqa: E402
from reader.fines.models import UNLIMITED_END_DATE, ParsedFineRecord  # noqa: E402
from reader.fines.notification_control import GeorgiaNotificationControl  # noqa: E402
from reader.fines.payable_amount import OUTCOME_OK, PayableAmountRepository  # noqa: E402
from reader.fines.payment_status import PRESENCE_UNVERIFIED, FineStatusRepository, FineStatusTracker  # noqa: E402
from reader.fines.plate_bootstrap_repository import GeorgiaPlateBootstrapRepository  # noqa: E402
from reader.fines.police_ge_circuit_breaker import PoliceGeCircuitBreaker  # noqa: E402
from reader.fines.provider import FineProvider  # noqa: E402
from reader.fines.task_repository import FineMonitoringTaskRepository  # noqa: E402
from reader.max_bot.formatting import telethon_md_to_html  # noqa: E402
from reader.max_bot.georgia import texts as max_texts  # noqa: E402
from reader.max_bot.georgia.conversation import MaxGeorgiaBot  # noqa: E402
from reader.max_bot.api import MaxApiError  # noqa: E402
from reader.max_bot.georgia.delivery import (  # noqa: E402
    EXCLUSION_HISTORY,
    EXCLUSION_MAX_PAUSED,
    EXCLUSION_RECIPIENT_UNAVAILABLE,
    EXCLUSION_STALE,
    EXCLUSION_SUPERSEDED,
    MaxGeorgiaDelivery,
)
from reader.max_bot.georgia.embedded import (  # noqa: E402
    MaxGeorgiaDeps,
    build_max_georgia_runtime,
    run_delivery_loop,
)
from reader.max_bot.georgia import hooks as hooks_module  # noqa: E402
from reader.max_bot.georgia.hooks import (  # noqa: E402
    NOTIFIER_ALIVE_SECONDS,
    MaxGeorgiaSubscriberHooks,
    build_max_georgia_hooks,
    max_recipient_available,
)
from reader.max_bot.georgia.repository import STOP_CLIENT, STOP_MANAGER, MaxGeorgiaRepository  # noqa: E402
from reader.max_bot.georgia.service import (  # noqa: E402
    BASELINE_ADD_CHECK,
    BASELINE_BOOTSTRAP,
    BASELINE_CACHED_ADD,
    BASELINE_FULL_CHECK,
    CHECK_SKIPPED,
    MaxGeorgiaService,
)
from reader.max_bot.runtime import MaxDispatcher, MaxResponder, run_embedded_max_bot  # noqa: E402
from reader.max_bot.settings import MaxBotConfig  # noqa: E402
from reader.max_bot.storage import MaxBotStorage  # noqa: E402
from reader.max_bot.updates import parse_update  # noqa: E402
from reader.public_bot import texts  # noqa: E402
from reader.public_bot.conversation import ConversationController  # noqa: E402
from reader.public_bot.conversation_state_repository import BotConversationStateRepository  # noqa: E402
from reader.public_bot.delivery_repository import ClientFineDeliveryRepository  # noqa: E402
from reader.public_bot.delivery_service import exclude_known_fines_for_subscription  # noqa: E402
from reader.public_bot.known_users_repository import BotKnownUsersRepository  # noqa: E402
from reader.public_bot.manual_bootstrap_service import ManualBootstrapService  # noqa: E402
from reader.public_bot.payable_amount_service import PayableAmountService  # noqa: E402
from reader.public_bot.statistics_service import BotStatisticsService  # noqa: E402
from reader.public_bot.subscription_repository import FineSubscriptionRepository  # noqa: E402
from reader.public_bot.subscription_service import CHECK_ALREADY_IN_PROGRESS, SubscriptionService  # noqa: E402
from reader.public_bot.unwatched_plates import UnwatchedMaxPlateFilter  # noqa: E402
from reader.users.repository import UserRepository  # noqa: E402

_TBILISI = ZoneInfo("Asia/Tbilisi")
_MAX_USER = 880001
_OTHER_MAX_USER = 880002
_TRUSTED = 900000001
_TELEGRAM_OWNER = 900000101
_CAR = "AA111BB"
_OTHER_CAR = "BB222CC"
_IN_TERM = "2099-12-31"
_PAY_URL = "https://t.me/payhelp"
_FIXED_NOW = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)


async def _instant(_seconds):
    pass


async def _yield(_seconds):
    await asyncio.sleep(0)


def _record(car, protocol_no, amount, *, last_date=_IN_TERM, active_date=None):
    raw = {"protocolNo": protocol_no, "lastDate": last_date}
    if active_date:
        raw["activeDate"] = active_date
    return ParsedFineRecord(
        car_number=car, external_fine_id=protocol_no, penalty_date=date(2026, 11, 1),
        due_date=date.fromisoformat(last_date), delivered_status="Не вручено", fingerprint=f"fp-{car}-{protocol_no}",
        raw_data=raw, amount=amount,
    )


class _Provider(FineProvider):
    """police.ge за общим circuit breaker; gate — «долгий» запрос."""

    def __init__(self, breaker: PoliceGeCircuitBreaker):
        self.breaker = breaker
        self.records: dict[str, list[ParsedFineRecord]] = {}
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None
        self.active = 0
        self.max_active = 0

    def is_available(self) -> bool:
        return self.breaker.allow_request()

    async def search_by_plate(self, plate):
        self.calls.append(plate)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.gate is not None:
                await self.gate.wait()
            return list(self.records.get(plate, []))
        finally:
            self.active -= 1


class _FakeGeorgianCard:
    def __init__(self):
        self.configured = True
        self.amounts: dict[str, float] = {}
        self.calls: list[str] = []

    async def fetch_amount(self, *, car_number, protocol_no, base_amount):
        self.calls.append(protocol_no)
        return AmountQuote(OUTCOME_OK, amount=self.amounts.get(protocol_no, base_amount), currency="GEL")


class _FakeMaxApi:
    """Записывает всё, что бот отправил бы в MAX, в порядке отправки."""

    def __init__(self):
        self.log: list[dict] = []

    async def send_message(self, **kwargs):
        self.log.append({"kind": "send", "text": kwargs["text"], "attachments": kwargs.get("attachments")})
        return f"mid-{len(self.log)}"

    async def answer_callback(self, callback_id, *, message=None, notification=None, pace_key=None):
        if message is not None:
            self.log.append({"kind": "answer", "text": message["text"], "attachments": message.get("attachments")})
        if notification is not None:
            self.log.append({"kind": "notify", "text": notification, "attachments": None})

    async def edit_message(self, message_id, *, text, attachments=None, fmt=None, pace_key=None):
        self.log.append({"kind": "edit", "text": text, "attachments": attachments})

    def last_text(self) -> str:
        return self.log[-1]["text"]

    def last_payloads(self) -> list[str]:
        for entry in reversed(self.log):
            if entry["attachments"]:
                rows = entry["attachments"][0]["payload"]["buttons"]
                return [button.get("payload") or button.get("url") for row in rows for button in row]
        return []

    def all_text(self) -> str:
        return "\n".join(entry["text"] for entry in self.log)


class _NotificationSender:
    def __init__(self):
        self.sent: list[tuple[int, str, object]] = []
        self.blocked: list[int] = []

    async def send_notification(self, max_user_id, text, keyboard):
        self.sent.append((max_user_id, text, keyboard))

    def mark_blocked(self, max_user_id):
        self.blocked.append(max_user_id)


class _Fixture:
    def __init__(self, tmp_path, *, with_hooks=True, payable_clock=None):
        self.db_path = tmp_path / "users.db"
        db = self.db_path
        self.tasks = FineMonitoringTaskRepository(db)
        self.fines = DetectedFineRepository(db)
        self.telegram_subscriptions = FineSubscriptionRepository(db)
        self.telegram_deliveries = ClientFineDeliveryRepository(db)
        self.users = UserRepository(db)
        self.states = BotConversationStateRepository(db)
        self.known = BotKnownUsersRepository(db)
        self.status_repository = FineStatusRepository(db)
        self.tracker = FineStatusTracker(self.status_repository)
        self.amounts = PayableAmountRepository(db)
        self.control = GeorgiaNotificationControl(db)
        self.bootstrap = GeorgiaPlateBootstrapRepository(db)
        self.breaker = PoliceGeCircuitBreaker(failure_threshold=1)
        self.provider = _Provider(self.breaker)
        self.gc = _FakeGeorgianCard()
        self.check_service = FineCheckService(
            self.provider, self.tasks, self.fines, sleep=_instant, status_tracker=self.tracker,
        )
        # Часы heartbeat доставки MAX (hooks.notifier_alive); доставка «жива».
        self.hook_clock = [1000.0]
        self.hooks = MaxGeorgiaSubscriberHooks(
            MaxGeorgiaRepository(db), MaxBotStorage(db, bot="ge"), public_access=True,
            clock=lambda: self.hook_clock[0],
        ) if with_hooks else None
        if self.hooks is not None:
            self.hooks.mark_alive()
        self.subscription_service = SubscriptionService(
            self.tasks, self.telegram_subscriptions, self.users, self.check_service,
            plate_bootstrap_repository=self.bootstrap,
            restored_history_excluder=functools.partial(
                exclude_known_fines_for_subscription, detected_fine_repository=self.fines,
                delivery_repository=self.telegram_deliveries, reason="subscription_restored",
            ),
            external_subscribers=self.hooks,
        )
        self.payable = PayableAmountService(
            self.amounts, self.gc, self.tracker, self.telegram_subscriptions, tz=_TBILISI,
            trusted_user_ids=frozenset({_TRUSTED}), clock=payable_clock, external_subscribers=self.hooks,
        )
        self.controller = ConversationController(
            self.states, self.subscription_service,
            BotStatisticsService(self.known, self.telegram_subscriptions, self.fines), self.known, tz=_TBILISI,
            trusted_operator_user_ids=frozenset({_TRUSTED}), payment_help_contact_username="payhelp",
            fine_status_tracker=self.tracker, payable_amount_service=self.payable,
        )
        self.repository = MaxGeorgiaRepository(db)
        self.service = MaxGeorgiaService(
            self.repository, task_repository=self.tasks, check_service=self.check_service,
            subscription_service=self.subscription_service, tz=_TBILISI, payable_amount_service=self.payable,
            plate_bootstrap=self.bootstrap, sleep=_yield,
        )
        self.storage = MaxBotStorage(db, bot="ge")
        self.api = _FakeMaxApi()
        self.alerts: list[tuple[str, str | None]] = []
        self.bot = MaxGeorgiaBot(
            self.service, self.storage, self.controller, payment_help_url=_PAY_URL, manager_alert=self._alert,
        )
        self.dispatcher = MaxDispatcher(self.storage, self.bot, MaxResponder(self.api), public_access=True)
        self.sender = _NotificationSender()
        self.amounts.set_increase_notifications(enabled=True, at=datetime(2026, 11, 1))
        self._seq = 0

    async def _alert(self, text, bootstrap_car_number):
        self.alerts.append((text, bootstrap_car_number))

    def delivery(self):
        return MaxGeorgiaDelivery(
            self.repository, self.fines, self.sender, tz=_TBILISI, payment_help_url=_PAY_URL,
            status_tracker=self.tracker, notification_control=self.control, payable_repository=self.amounts,
            plate_bootstrap=self.bootstrap, max_paused=self.storage.is_paused,
            recipient_available=lambda max_user_id: max_recipient_available(
                self.storage, max_user_id, public_access=True,
            ),
        )

    def _next(self):
        self._seq += 1
        return self._seq

    async def text(self, text, *, user=_MAX_USER):
        raw = {
            "update_type": "message_created", "timestamp": self._next(),
            "message": {"sender": {"user_id": user, "first_name": "Тест"},
                        "recipient": {"chat_id": user + 1, "chat_type": "dialog"},
                        "body": {"mid": f"mid-in-{self._seq}", "text": text}},
        }
        await self.dispatcher.process(parse_update(raw))

    async def press(self, payload, *, user=_MAX_USER):
        raw = {
            "update_type": "message_callback", "timestamp": self._next(),
            "callback": {"callback_id": f"cb-{self._seq}", "payload": payload,
                         "user": {"user_id": user, "first_name": "Тест"}},
            "message": {"recipient": {"chat_id": user + 1, "chat_type": "dialog"}, "body": {"mid": f"kb-{self._seq}"}},
        }
        await self.dispatcher.process(parse_update(raw))

    async def add_car(self, car=_CAR, *, user=_MAX_USER):
        await self.press("ge:add", user=user)
        await self.text(car, user=user)
        await self.press("ge:addok", user=user)
        return self.repository.get_for_user_and_car(user, car)

    def sql(self, statement, params=()):
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        conn.close()
        return rows

    def backdate_history(self):
        """Всё, что уже известно (штрафы, создание и точки отсчёта MAX-
        подписок), — минутой раньше: следующая проверка теста точно позже."""
        self.sql("UPDATE detected_fines SET first_detected_at = '2026-01-01 00:00:00'")
        self.sql("UPDATE max_ge_subscriptions SET created_at = '2026-01-01 00:00:10', "
                 "activated_at = '2026-01-01 00:00:10'")
        self.sql("UPDATE max_ge_subscriptions SET baseline_at = '2026-01-01 00:00:30' WHERE baseline_at IS NOT NULL")

    def telegram_subscription(self, car=_CAR, user=_TELEGRAM_OWNER):
        task = self.tasks.get_active_by_car_number(car)
        task_id = task[0].id if task else self.tasks.create(
            car_number=car, label=None, start_date=date(2026, 11, 1), end_date=UNLIMITED_END_DATE,
            telegram_chat_id=user, created_by_user_id=user, monitoring_scope="client_bot",
        ).id
        return self.telegram_subscriptions.create(
            monitoring_task_id=task_id, car_number=car, telegram_user_id=user, telegram_chat_id=user,
            telegram_username=None, start_date=date(2026, 11, 1), end_date=UNLIMITED_END_DATE,
        )

    async def monitoring_check(self, car=_CAR):
        """Плановая/любая полная проверка номера тем же FineCheckService."""
        task = self.tasks.get_active_by_car_number(car)[0]
        await self.check_service.check_task(task)

    def unverified_status(self, car, protocol_no, amount=40):
        status = self.status_repository.insert_listed(
            car_number=car, protocol_no=protocol_no, amount=amount, at=datetime(2026, 10, 1), source="check",
        )
        self.status_repository._conn.execute(
            "UPDATE georgia_fine_status SET presence = ? WHERE id = ?", (PRESENCE_UNVERIFIED, status.id),
        )
        self.status_repository._conn.commit()

    def store_amount(self, car, protocol_no, amount, *, at=_FIXED_NOW):
        self.amounts.store_amount(
            car_number=car, protocol_no=protocol_no, amount=amount, currency="GEL",
            observed_at=at.astimezone(timezone.utc).replace(tzinfo=None), source="manual", check_id=None,
        )

    def close(self):
        if self.hooks is not None:
            self.hooks.close()
        for repository in (self.repository, self.storage, self.bootstrap, self.control, self.amounts,
                           self.status_repository, self.known, self.states, self.users, self.telegram_deliveries,
                           self.telegram_subscriptions, self.fines, self.tasks):
            repository.close()


@pytest.fixture()
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _html(telegram_md: str) -> str:
    return telethon_md_to_html(telegram_md)


# ---- MAX выключен: ничего не запускается, общие сервисы без изменений ----


def _enabled_env(tmp_path, **overrides):
    """MAX Грузии включён и настроен так, что run_embedded_max_bot его
    запустил бы (polling, фиктивный токен и сертификат). None — убрать."""
    ca_bundle = tmp_path / "max-ca-test.pem"
    ca_bundle.write_text("test-only", encoding="utf-8")
    env = {
        "MAX_GE_ENABLED": "on", "MAX_GE_BOT_TOKEN": "t" * 32, "MAX_GE_MODE": "polling",
        "MAX_CA_BUNDLE": str(ca_bundle),
    }
    env.update(overrides)
    return {key: value for key, value in env.items() if value is not None}


async def test_max_off_starts_nothing_and_adds_no_hooks(tmp_path):
    built = []
    db = tmp_path / "users.db"
    not_starting = [
        {}, {"MAX_GE_ENABLED": "off"}, {"MAX_GE_ENABLED": "yes"},
        # Включён, но не запустится: нет токена, нет/не найден сертификат.
        _enabled_env(tmp_path, MAX_GE_BOT_TOKEN=None),
        _enabled_env(tmp_path, MAX_CA_BUNDLE=None),
        _enabled_env(tmp_path, MAX_CA_BUNDLE=str(tmp_path / "missing.pem")),
    ]
    for env in not_starting:
        await asyncio.wait_for(run_embedded_max_bot("ge", env, lambda config, api: built.append(config)), 1)
        assert build_max_georgia_hooks(env, db) is None
    assert built == []
    # Хуки не создали ни таблиц, ни файла БД.
    assert not db.exists()
    hooks = build_max_georgia_hooks(_enabled_env(tmp_path), db)
    assert isinstance(hooks, MaxGeorgiaSubscriberHooks)
    hooks.close()


async def test_hooks_factory_failure_never_stops_telegram(tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(hooks_module, "MaxGeorgiaRepository", broken)
    assert build_max_georgia_hooks(_enabled_env(tmp_path), tmp_path / "users.db") is None
    monkeypatch.setattr(hooks_module, "embedded_max_bot_config", broken)
    assert build_max_georgia_hooks(_enabled_env(tmp_path), tmp_path / "users.db") is None


# ---- 1. ⏳ при добавлении и проверке ----


async def test_add_and_check_with_unverified_receipt_match_telegram(fx):
    fx.unverified_status(_CAR, "U-1")
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]

    subscription = await fx.add_car()
    add_text = fx.api.last_text()
    unverified_line = _html(texts.format_unverified_line(1))
    assert unverified_line in add_text
    assert max_texts.NOTIFICATIONS_NOTE in add_text

    telegram = fx.telegram_subscription()
    telegram_reply = await fx.controller.handle_my_car_check_now_once(telegram.id, telegram_user_id=_TELEGRAM_OWNER)
    await fx.press(f"ge:chk:{subscription.id}")
    assert fx.api.last_text() == _html(telegram_reply.text)
    assert unverified_line in fx.api.last_text()
    # Результат добавления — тот же текст проверки, что у «🔎».
    assert _html(telegram_reply.text) in add_text


# ---- 2. Суммы, сроки, просрочка — как у Telegram ----


async def test_check_amounts_identical_to_telegram_output(fx):
    fx.provider.records[_CAR] = [
        _record(_CAR, "P-1", 50),  # в сроке
        _record(_CAR, "P-2", 70, last_date="2026-11-01", active_date="2026-10-02"),  # просрочен
        _record(_CAR, "P-3", 30, last_date="2026-11-20"),  # предварительный срок
    ]
    subscription = await fx.add_car()
    fx.store_amount(_CAR, "P-2", 140)
    telegram = fx.telegram_subscription()

    telegram_reply = await fx.controller.handle_my_car_check_now_once(telegram.id, telegram_user_id=_TELEGRAM_OWNER)
    await fx.press(f"ge:chk:{subscription.id}")

    assert fx.api.last_text() == _html(telegram_reply.text)
    assert "140" in fx.api.last_text()
    payloads = fx.api.last_payloads()
    assert f"ge:amt:{subscription.id}" in payloads  # «🔄 Уточнить сумму», как у Telegram
    assert _PAY_URL in payloads  # кнопки оплаты владельцу, как у Telegram
    telegram_rows = [label for row in telegram_reply.cta_buttons for label, _ in row]
    assert telegram_rows[0] == "🔄 Уточнить сумму"


async def test_refresh_card_identical_to_telegram_and_limits_shared(tmp_path):
    def build(name):
        path = tmp_path / name
        path.mkdir()
        return _Fixture(path, payable_clock=lambda: _FIXED_NOW)

    max_fx, telegram_fx = build("max"), build("telegram")
    try:
        for fixture in (max_fx, telegram_fx):
            fixture.provider.records[_CAR] = [
                _record(_CAR, "P-1", 50), _record(_CAR, "P-2", 70, last_date="2026-11-01", active_date="2026-10-02"),
            ]
            fixture.gc.amounts = {"P-1": 50, "P-2": 140}
        subscription = await max_fx.add_car()
        await telegram_fx.add_car(user=_OTHER_MAX_USER)  # та же задача и статусы
        telegram = telegram_fx.telegram_subscription()

        await max_fx.press(f"ge:amt:{subscription.id}")
        telegram_reply = await telegram_fx.controller.handle_payable_amount_refresh(
            telegram.id, telegram_user_id=_TELEGRAM_OWNER, chat_id=_TELEGRAM_OWNER,
        )
        assert max_fx.api.last_text() == _html(telegram_reply.text)
        assert max_fx.gc.calls == ["P-1", "P-2"]
        today = _FIXED_NOW.astimezone(_TBILISI).date()
        assert max_fx.amounts.manual_sessions_by_user_on(-_MAX_USER, today) == 2
        assert max_fx.amounts.manual_sessions_by_user_on(_MAX_USER, today) == 0

        # Тот же PayableAmountService: свежую сумму заново не запрашивает ни
        # Telegram, ни MAX.
        max_telegram = max_fx.telegram_subscription()
        await max_fx.controller.handle_payable_amount_refresh(
            max_telegram.id, telegram_user_id=_TELEGRAM_OWNER, chat_id=_TELEGRAM_OWNER,
        )
        await max_fx.press(f"ge:amt:{subscription.id}")
        assert max_fx.gc.calls == ["P-1", "P-2"]
        assert _html(texts.PAYABLE_AMOUNT_RECENT_TEXT) in max_fx.api.last_text()
    finally:
        max_fx.close()
        telegram_fx.close()


# ---- 3. Никаких «чужих» данных ----


async def test_paid_and_payable_screens_are_blocked_and_isolated(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    mine = await fx.add_car()
    telegram = fx.telegram_subscription()

    # Старая кнопка «🟢 Оплаченные» / «💰 К оплате» своей машины — «недоступно».
    for action in ("paid", "pay"):
        await fx.press(f"ge:{action}:{mine.id}")
        assert fx.api.last_text() == max_texts.UNAVAILABLE_IN_MAX_TEXT
        assert "P-1" not in fx.api.last_text()

    # Другой MAX-пользователь: ни карточки, ни проверки, ни сумм чужой подписки.
    fx.api.log.clear()
    for action in ("car", "chk", "amt", "paid", "pay", "off", "delok"):
        await fx.press(f"ge:{action}:{mine.id}", user=_OTHER_MAX_USER)
    assert {entry["text"] for entry in fx.api.log} == {max_texts.NOT_YOURS_TEXT}
    assert fx.repository.get(mine.id).is_active
    await fx.press("ge:cars", user=_OTHER_MAX_USER)
    assert f"ge:car:{mine.id}" not in fx.api.last_payloads()

    # id Telegram-подписки в MAX ничего не открывает (другие таблицы).
    fx.api.log.clear()
    await fx.press(f"ge:chk:{telegram.id + 100}")
    assert fx.api.last_text() == max_texts.NOT_YOURS_TEXT

    # Привязка/перенос из Telegram и экраны менеджера в MAX отсутствуют.
    for action in ("link", "linkcode", "import", "stats", "search"):
        await fx.press(f"ge:{action}")
        assert fx.api.last_text() == max_texts.UNAVAILABLE_IN_MAX_TEXT


# ---- 4. Общий breaker и guard проверки задачи ----


async def test_no_police_ge_request_when_shared_breaker_is_open(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    fx.breaker.record_transport_failure()
    assert fx.breaker.is_open

    subscription = await fx.add_car()
    # Номер ещё ни разу не проверен: «штрафов нет» было бы неправдой.
    added = fx.api.last_text()
    assert _html(max_texts.CHECK_SKIPPED_TEXT) in added and _html(max_texts.BASELINE_PENDING_NOTE) in added
    assert "штрафов нет" not in added.lower() and "не найдено" not in added.lower()
    assert await fx.service.check_now(subscription.id, max_user_id=_MAX_USER) is CHECK_SKIPPED
    await fx.press(f"ge:chk:{subscription.id}")
    assert fx.api.last_text() == max_texts.CHECK_SKIPPED_TEXT

    assert fx.provider.calls == []
    assert fx.repository.get(subscription.id).baseline_pending
    assert fx.bootstrap.get(_CAR).is_completed is False


async def test_no_parallel_check_of_one_plate_from_telegram_and_max(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    telegram = fx.telegram_subscription()
    assert fx.provider.calls == [_CAR]

    fx.provider.gate = asyncio.Event()
    telegram_check = asyncio.create_task(
        fx.subscription_service.check_now(telegram.id, telegram_user_id=_TELEGRAM_OWNER),
    )
    while fx.provider.active == 0:
        await asyncio.sleep(0)

    # «🔎» в MAX и добавление того же номера другим MAX-пользователем, пока
    # задачу проверяет Telegram: чужая проверка не раскрывается — MAX ждёт её
    # конца и показывает её результат без второго запроса к police.ge.
    max_check = asyncio.create_task(fx.press(f"ge:chk:{subscription.id}"))
    other_add = asyncio.create_task(fx.add_car(user=_OTHER_MAX_USER))
    for _ in range(50):
        await asyncio.sleep(0)
    assert fx.provider.calls == [_CAR, _CAR]
    assert not max_check.done()
    fx.provider.gate.set()
    await telegram_check
    await max_check
    await other_add

    assert fx.provider.calls == [_CAR, _CAR]
    assert fx.provider.max_active == 1
    shown = fx.api.all_text()
    assert max_texts.IN_PROGRESS_TEXT not in shown and max_texts.CHECK_SKIPPED_TEXT not in shown
    assert shown.count("P-1") >= 2  # оба ответа MAX — с результатом проверки Telegram
    assert fx.repository.get_for_user_and_car(_OTHER_MAX_USER, _CAR).baseline_source == BASELINE_ADD_CHECK


async def test_already_checking_is_per_max_user_and_plate(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    mine = await fx.add_car()
    other = await fx.add_car(user=_OTHER_MAX_USER)
    fx.provider.gate = asyncio.Event()
    first = asyncio.create_task(fx.service.check_now(mine.id, max_user_id=_MAX_USER))
    while fx.provider.active == 0:
        await asyncio.sleep(0)

    # Тот же пользователь и номер — «уже проверяется».
    assert await fx.service.check_now(mine.id, max_user_id=_MAX_USER) is CHECK_ALREADY_IN_PROGRESS
    # Другой пользователь того же номера: не «уже проверяется», а ожидание
    # и результат первой проверки — без второго запроса к police.ge.
    second = asyncio.create_task(fx.service.check_now(other.id, max_user_id=_OTHER_MAX_USER))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not second.done()
    fx.provider.gate.set()
    first_outcome, second_outcome = await first, await second
    assert first_outcome.check_ok and second_outcome.check_ok
    assert [fine.external_fine_id for fine in second_outcome.fines] == ["P-1"]
    assert fx.provider.calls == [_CAR] * 3
    assert fx.provider.max_active == 1

    async def busy(*_args, **_kwargs):
        return CHECK_ALREADY_IN_PROGRESS

    fx.service.check_now = busy
    await fx.press(f"ge:chk:{mine.id}")
    assert fx.api.last_text() == max_texts.IN_PROGRESS_TEXT


async def test_check_skipped_when_the_task_stays_busy(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    task_id = subscription.monitoring_task_id
    fx.service._guard_wait_seconds = 1.0
    assert fx.subscription_service.try_begin_task_check(task_id)
    try:
        assert await fx.service.check_now(subscription.id, max_user_id=_MAX_USER) is CHECK_SKIPPED
        await fx.press(f"ge:chk:{subscription.id}")
        assert fx.api.last_text() == max_texts.CHECK_SKIPPED_TEXT
        added = await fx.add_car(user=_OTHER_MAX_USER)
        assert _html(max_texts.CHECK_SKIPPED_TEXT) in fx.api.last_text()
        assert _html(max_texts.BASELINE_PENDING_NOTE) in fx.api.last_text()
        assert fx.repository.get(added.id).baseline_pending
    finally:
        fx.subscription_service.end_task_check(task_id)
    assert fx.provider.calls == [_CAR]


async def test_telegram_check_now_waits_for_max_check(fx):
    """Telegram «🔎» во время MAX-проверки того же номера не пропадает: ждёт
    её окончания и проверяет сам (последовательно); второе нажатие Telegram
    за это время — «уже выполняется», как и раньше; MAX, пришедший позже,
    пропускает ждущий Telegram вперёд и показывает его результат."""
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    other = await fx.add_car(user=_OTHER_MAX_USER)
    telegram = fx.telegram_subscription()
    fx.provider.gate = asyncio.Event()
    max_check = asyncio.create_task(fx.press(f"ge:chk:{subscription.id}"))
    while fx.provider.active == 0:
        await asyncio.sleep(0)

    started = []

    async def on_started():
        started.append(True)

    telegram_check = asyncio.create_task(fx.subscription_service.check_now(
        telegram.id, telegram_user_id=_TELEGRAM_OWNER, on_check_started=on_started,
    ))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not telegram_check.done() and started == []
    assert await fx.subscription_service.check_now(
        telegram.id, telegram_user_id=_TELEGRAM_OWNER,
    ) is CHECK_ALREADY_IN_PROGRESS
    late_max = asyncio.create_task(fx.service.check_now(other.id, max_user_id=_OTHER_MAX_USER))
    for _ in range(20):
        await asyncio.sleep(0)

    # Проверка Telegram (4-й запрос) находит новый штраф P-9: по нему видно,
    # чей результат показал поздний MAX.
    original = fx.provider.search_by_plate

    async def search(plate):
        if len(fx.provider.calls) == 3:
            fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50), _record(_CAR, "P-9", 70)]
        return await original(plate)

    fx.provider.search_by_plate = search
    fx.provider.gate.set()
    await max_check
    outcome = await telegram_check
    late = await late_max
    assert outcome.check_ok and {fine.external_fine_id for fine in outcome.fines} == {"P-1", "P-9"}
    assert started == [True]
    # Поздний MAX пропустил ждущий Telegram вперёд и показал его результат.
    assert late.check_ok and {fine.external_fine_id for fine in late.fines} == {"P-1", "P-9"}
    # добавления (2) + MAX «🔎» + Telegram «🔎»; поздний MAX — без запроса.
    assert fx.provider.calls == [_CAR] * 4
    assert fx.provider.max_active == 1


async def test_waiting_max_reuses_a_failed_check_without_a_new_request(fx):
    """Чужая проверка, которую ждал MAX, не удалась (police.ge не ответил):
    MAX показывает последнее известное состояние без своего запроса."""
    from reader.fines.provider import FineProviderError

    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    telegram = fx.telegram_subscription()
    # Последняя удачная проверка — час назад; точка отсчёта подписки ещё не
    # определена: неудачная чужая проверка не должна её поставить.
    fx.sql("UPDATE fine_monitoring_tasks SET last_checked_at = datetime('now', '-1 hour'), "
           "last_successful_checked_at = datetime('now', '-1 hour')")
    fx.sql("UPDATE max_ge_subscriptions SET baseline_at = NULL, baseline_source = NULL")
    gate = asyncio.Event()
    original = fx.provider.search_by_plate

    async def failing(plate):
        fx.provider.calls.append(plate)
        await gate.wait()
        raise FineProviderError("timeout")

    fx.provider.search_by_plate = failing
    telegram_check = asyncio.create_task(
        fx.subscription_service.check_now(telegram.id, telegram_user_id=_TELEGRAM_OWNER),
    )
    while len(fx.provider.calls) < 2:
        await asyncio.sleep(0)
    max_check = asyncio.create_task(fx.service.check_now(subscription.id, max_user_id=_MAX_USER))
    for _ in range(20):
        await asyncio.sleep(0)
    gate.set()
    await telegram_check
    outcome = await max_check
    fx.provider.search_by_plate = original

    assert fx.provider.calls == [_CAR, _CAR]
    assert outcome.check_ok and [fine.external_fine_id for fine in outcome.fines] == ["P-1"]
    assert fx.repository.get(subscription.id).baseline_pending


async def test_waiting_max_checks_itself_when_nobody_checked(fx):
    """Guard держали, но police.ge за это время никто не спрашивал — MAX
    проверяет сам (один запрос), а не показывает старое."""
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    task_id = subscription.monitoring_task_id
    fx.sql("UPDATE fine_monitoring_tasks SET last_checked_at = datetime('now', '-1 hour'), "
           "last_successful_checked_at = datetime('now', '-1 hour')")
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))
    assert fx.subscription_service.try_begin_task_check(task_id)
    max_check = asyncio.create_task(fx.service.check_now(subscription.id, max_user_id=_MAX_USER))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not max_check.done()
    fx.subscription_service.end_task_check(task_id)
    outcome = await max_check

    assert fx.provider.calls == [_CAR, _CAR]
    assert {fine.external_fine_id for fine in outcome.fines} == {"P-1", "P-2"}


async def test_second_waiter_reuses_the_check_it_found_in_progress(fx):
    """Два MAX-пользователя ждут одну долгую проверку (police.ge ответил
    задолго до её конца): оба показывают её результат, ни одного своего
    запроса — второй ориентируется на застанную им проверку, а не на
    повторное использование первым."""
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    mine = await fx.add_car()
    other = await fx.add_car(user=_OTHER_MAX_USER)
    task_id = mine.monitoring_task_id
    calls_before = list(fx.provider.calls)
    assert fx.subscription_service.try_begin_task_check(task_id)
    # Проверка-держатель началась 10 с назад, ответ police.ge записан 5 с назад.
    fx.subscription_service._task_check_started_at[task_id] = datetime.now(timezone.utc) - timedelta(seconds=10)
    fx.sql("UPDATE fine_monitoring_tasks SET last_checked_at = datetime('now', '-5 seconds'), "
           "last_successful_checked_at = datetime('now', '-5 seconds')")
    first = asyncio.create_task(fx.service.check_now(mine.id, max_user_id=_MAX_USER))
    second = asyncio.create_task(fx.service.check_now(other.id, max_user_id=_OTHER_MAX_USER))
    for _ in range(20):
        await asyncio.sleep(0)
    fx.subscription_service.end_task_check(task_id)
    first_outcome, second_outcome = await first, await second

    assert fx.provider.calls == calls_before
    assert [fine.external_fine_id for fine in first_outcome.fines] == ["P-1"]
    assert [fine.external_fine_id for fine in second_outcome.fines] == ["P-1"]


async def test_reused_live_add_check_completes_the_plate_bootstrap(fx):
    """MAX добавляет номер, который сейчас проверяет Telegram «🔎»: живой
    ответ police.ge этой проверки — первичная проверка номера выполнена
    (без ручной проверки менеджера и без запроса REDNET)."""
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    telegram = fx.telegram_subscription()
    assert fx.bootstrap.get(_CAR) is None
    fx.provider.gate = asyncio.Event()
    telegram_check = asyncio.create_task(
        fx.subscription_service.check_now(telegram.id, telegram_user_id=_TELEGRAM_OWNER),
    )
    while fx.provider.active == 0:
        await asyncio.sleep(0)
    add = asyncio.create_task(fx.add_car())
    for _ in range(50):
        await asyncio.sleep(0)
    fx.provider.gate.set()
    await telegram_check
    subscription = await add

    assert fx.provider.calls == [_CAR]
    assert fx.bootstrap.get(_CAR).is_completed is True
    assert fx.repository.get(subscription.id).baseline_source == BASELINE_ADD_CHECK
    assert fx.alerts and fx.alerts[-1][1] is None  # без кнопок первичной проверки


# ---- 6. Точка отсчёта: существующие штрафы не приходят новыми ----


async def test_fines_existing_at_subscription_are_never_notified(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50), _record(_CAR, "P-2", 60)]
    subscription = await fx.add_car()
    assert not fx.repository.get(subscription.id).baseline_pending
    fx.backdate_history()

    delivery = fx.delivery()
    await delivery.run_once()
    assert fx.sender.sent == []
    reasons = {row[0] for row in fx.sql(
        "SELECT exclusion_reason FROM max_ge_fine_deliveries WHERE subscription_id = ?", (subscription.id,),
    )}
    assert reasons == {EXCLUSION_HISTORY}

    fx.provider.records[_CAR].append(_record(_CAR, "P-3", 80))
    await fx.monitoring_check()
    await delivery.run_once()
    await delivery.run_once()
    assert len(fx.sender.sent) == 1
    max_user_id, text, keyboard = fx.sender.sent[0]
    assert max_user_id == _MAX_USER and "P-3" in text
    assert keyboard is not None


async def test_cache_only_add_waits_for_a_live_full_check(fx):
    # Номер уже известен (Telegram-клиент), штраф в БД.
    fx.telegram_subscription()
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.monitoring_check()
    fx.breaker.record_transport_failure()

    subscription = await fx.add_car()
    assert fx.repository.get(subscription.id).baseline_pending
    assert max_texts.BASELINE_PENDING_NOTE in fx.api.last_text()
    delivery = fx.delivery()
    for _ in range(3):  # по времени точка отсчёта не назначается
        await delivery.run_once()
    assert fx.repository.get(subscription.id).baseline_pending
    assert fx.sender.sent == []

    fx.sql("UPDATE max_ge_subscriptions SET created_at = '2026-01-01 00:00:10'")
    fx.breaker.record_success()
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))  # уже был у police.ge при добавлении
    await fx.monitoring_check()
    await delivery.run_once()

    refreshed = fx.repository.get(subscription.id)
    assert refreshed.baseline_source == BASELINE_FULL_CHECK
    # Ни P-1, ни P-2 новыми не пришли — только итог первой проверки.
    assert len(fx.sender.sent) == 1
    assert "Неоплаченных штрафов: 2" in fx.sender.sent[0][1]
    await delivery.run_once()
    assert len(fx.sender.sent) == 1


async def test_cache_only_add_of_a_monitored_plate_sets_the_baseline(fx):
    """Номер уже под мониторингом с завершённой первичной проверкой (новые
    протоколы ловит feed), police.ge сейчас не отвечает: клиент видит то,
    что система знает о номере, — точка отсчёта сразу, без «итога первой
    проверки»; найденное после добавления приходит уведомлением."""
    fx.telegram_subscription()
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.monitoring_check()
    fx.bootstrap.ensure_pending(_CAR)
    fx.bootstrap.mark_completed(_CAR, completed_at=datetime(2026, 11, 2))
    fx.backdate_history()
    fx.breaker.record_transport_failure()

    subscription = await fx.add_car()
    assert fx.provider.calls == [_CAR]
    refreshed = fx.repository.get(subscription.id)
    assert refreshed.baseline_source == BASELINE_CACHED_ADD and refreshed.notice_state == "none"
    baseline_at = refreshed.baseline_at.replace(tzinfo=None)
    assert abs((datetime.now(timezone.utc).replace(tzinfo=None) - baseline_at).total_seconds()) < 60
    assert "P-1" in fx.api.last_text() and _html(max_texts.NOTIFICATIONS_NOTE) in fx.api.last_text()

    fx.breaker.record_success()
    fx.sql("UPDATE max_ge_subscriptions SET baseline_at = '2026-01-01 00:00:30'")
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))
    await fx.monitoring_check()
    delivery = fx.delivery()
    await delivery.run_once()
    assert [("P-2" in text, "P-1" in text) for _, text, _ in fx.sender.sent] == [(True, False)]


async def test_own_check_drops_the_redundant_first_check_notice(fx):
    """Точку отсчёта определила доставка по чужой проверке, а клиент тут же
    сам нажал «🔎» и видит результат — «первичная проверка выполнена» не
    приходит отдельно."""
    fx.breaker.record_transport_failure()
    subscription = await fx.add_car()
    assert fx.repository.get(subscription.id).baseline_pending
    fx.breaker.record_success()
    fx.sql("UPDATE max_ge_subscriptions SET created_at = '2026-01-01 00:00:10'")
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.monitoring_check()
    delivery = fx.delivery()
    assert delivery.finalize_baselines() == 1
    assert fx.repository.get(subscription.id).notice_state == "pending"

    await fx.press(f"ge:chk:{subscription.id}")
    assert "P-1" in fx.api.last_text()
    assert fx.repository.get(subscription.id).notice_state == "none"
    await delivery.run_once()
    assert fx.sender.sent == []


# ---- «штрафов нет» после ручной первичной проверки ----


async def test_no_fines_result_is_delivered_to_max_after_manual_bootstrap(fx):
    fx.breaker.record_transport_failure()
    subscription = await fx.add_car()
    # Первый автомобиль, police.ge недоступен — менеджерам, с кнопками.
    assert len(fx.alerts) == 1
    alert_text, bootstrap_car = fx.alerts[0]
    assert f"MAX ID: {_MAX_USER}" in alert_text and "⏳ Ожидает проверки" in alert_text
    assert bootstrap_car == _CAR

    fx.sql("UPDATE max_ge_subscriptions SET created_at = '2026-01-01 00:00:10'")
    manual = ManualBootstrapService(fx.bootstrap, fx.tasks, fx.fines, fx.check_service)
    assert manual.confirm_no_fines(_CAR, completed_by_user_id=_TRUSTED)
    # Задача создана из MAX: Telegram-рассылка «штрафов нет» ушла бы в чат 0.
    assert {task.telegram_chat_id for task in manual.tasks_for_plate(_CAR)} == {0}

    await fx.delivery().run_once()
    assert fx.repository.get(subscription.id).baseline_source == BASELINE_BOOTSTRAP
    assert [(user, text) for user, text, _ in fx.sender.sent] == [(_MAX_USER, texts.format_no_fines_found(_CAR))]


async def test_second_car_does_not_alert_managers(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    fx.provider.records[_OTHER_CAR] = [_record(_OTHER_CAR, "P-9", 50)]
    await fx.add_car()
    await fx.add_car(_OTHER_CAR)
    assert len(fx.alerts) == 1
    assert fx.alerts[0][1] is None  # police.ge ответил — кнопки не нужны


# ---- 5. Автоматические проверки суммы и ⛔/▶️ менеджера ----


async def test_max_subscription_counts_in_auto_amount_checks(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    today = date(2026, 12, 18)
    assert fx.payable.client_linked_car_numbers([_CAR], today=today) == {_CAR}
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}

    await fx.press(f"ge:off:{subscription.id}")
    assert fx.repository.get(subscription.id).stop_reason == STOP_CLIENT
    assert fx.payable.client_linked_car_numbers([_CAR], today=today) == set()
    assert fx.payable.auto_car_numbers([_CAR], today=today) == set()

    # Выключено в MAX, но включено в Telegram — номер в проверках.
    fx.telegram_subscription()
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}


async def test_without_hooks_max_only_car_is_not_client_linked(tmp_path):
    fixture = _Fixture(tmp_path, with_hooks=False)
    try:
        fixture.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
        await fixture.add_car()
        today = date(2026, 12, 18)
        assert fixture.payable.client_linked_car_numbers([_CAR], today=today) == set()
        # MAX выключен (или откат): задача, созданная из MAX, — не «номер
        # менеджера без клиента», сессий Georgian Card ради неё нет.
        assert fixture.telegram_subscriptions.monitored_car_numbers() == set()
        assert fixture.payable.auto_car_numbers([_CAR], today=today) == set()
    finally:
        fixture.close()


async def test_manager_car_with_max_subscriber_stays_in_auto_checks(fx):
    """Номер менеджера без клиента (решение владельца 2026-12-06) остаётся в
    автоматических проверках суммы, что бы ни было с MAX-подписчиком на него:
    пауза MAX, MAX-часть не работает, получатель недоступен."""
    today = date(2026, 12, 18)
    fx.tasks.create(
        car_number=_OTHER_CAR, label=None, start_date=date(2026, 11, 1), end_date=UNLIMITED_END_DATE,
        telegram_chat_id=_TRUSTED, created_by_user_id=_TRUSTED, monitoring_scope="client_bot",
    )
    fx.provider.records[_OTHER_CAR] = [_record(_OTHER_CAR, "P-9", 50)]
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.add_car(_OTHER_CAR)
    await fx.add_car(_CAR)  # задача, созданная из MAX
    cars = [_CAR, _OTHER_CAR]
    assert fx.payable.auto_car_numbers(cars, today=today) == {_CAR, _OTHER_CAR}
    fx.storage.set_paused(True)
    assert fx.payable.auto_car_numbers(cars, today=today) == {_OTHER_CAR}
    fx.storage.set_paused(False)
    fx.hook_clock[0] += NOTIFIER_ALIVE_SECONDS + 1
    assert fx.payable.auto_car_numbers(cars, today=today) == {_OTHER_CAR}
    fx.hooks.mark_alive()
    fx.storage.mark_blocked(_MAX_USER)
    assert fx.payable.auto_car_numbers(cars, today=today) == {_OTHER_CAR}


async def test_manager_add_adopts_a_task_created_from_max(fx):
    """Менеджер ставит без клиента номер, задачу которого уже создал MAX:
    задача становится его (как если бы её создал он), и номер остаётся в
    автоматических проверках суммы после удаления MAX-подписки."""
    today = date(2026, 12, 18)
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    task = fx.tasks.get(subscription.monitoring_task_id)
    assert (task.telegram_chat_id, task.created_by_user_id) == (0, 0)

    await fx.subscription_service.add_delegated_car_without_client(
        created_by_telegram_user_id=_TRUSTED, created_by_telegram_chat_id=_TRUSTED, car_number=_CAR, today=today,
    )
    adopted = fx.tasks.get(task.id)
    assert (adopted.telegram_chat_id, adopted.created_by_user_id) == (_TRUSTED, _TRUSTED)
    assert [t.id for t in fx.tasks.get_active_by_car_number(_CAR)] == [task.id]

    assert fx.service.delete(subscription.id, max_user_id=_MAX_USER)
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}

    # Задачу с настоящим владельцем следующий Telegram-пользователь не забирает.
    fx.telegram_subscription(user=_TELEGRAM_OWNER)
    await fx.subscription_service.add_delegated_car_without_client(
        created_by_telegram_user_id=_TELEGRAM_OWNER, created_by_telegram_chat_id=_TELEGRAM_OWNER,
        car_number=_CAR, today=today,
    )
    assert fx.tasks.get(task.id).created_by_user_id == _TRUSTED


async def test_manager_stop_and_resume_include_max_subscriptions(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    fx.telegram_subscription()
    task_id = subscription.monitoring_task_id

    prompt = fx.controller.handle_trusted_stop_pick(task_id, telegram_user_id=_TRUSTED)
    assert prompt.text == texts.format_trusted_stop_confirm_prompt(_CAR, 2)

    fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED)
    stopped = fx.repository.get(subscription.id)
    assert stopped.status == "stopped" and stopped.stop_reason == STOP_MANAGER
    assert fx.payable.auto_car_numbers([_CAR], today=date(2026, 12, 18)) == set()

    fx.backdate_history()
    reply = fx.controller.handle_trusted_task_continue(task_id, 0, telegram_user_id=_TRUSTED)
    assert texts.format_trusted_resume_restored_clients(2) in reply.text
    resumed = fx.repository.get(subscription.id)
    assert resumed.is_active and resumed.baseline_source == "manager_resume"
    await fx.delivery().run_once()
    assert fx.sender.sent == []  # известный штраф после ▶️ новым не пришёл


async def test_manager_resume_keeps_client_decision(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    await fx.press(f"ge:off:{subscription.id}")
    task_id = subscription.monitoring_task_id
    assert fx.controller.handle_trusted_stop_pick(task_id, telegram_user_id=_TRUSTED).text == (
        texts.format_trusted_stop_confirm_prompt(_CAR, 0)
    )
    fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED)
    reply = fx.controller.handle_trusted_task_continue(task_id, 0, telegram_user_id=_TRUSTED)
    assert "Уведомления клиентов включены снова" not in reply.text
    assert fx.repository.get(subscription.id).stop_reason == STOP_CLIENT


async def test_client_turn_on_reactivates_manager_stopped_task(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    task_id = subscription.monitoring_task_id
    fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED)
    assert fx.tasks.get(task_id).status == "stopped"
    await fx.press(f"ge:on:{subscription.id}")
    assert fx.repository.get(subscription.id).is_active
    assert [task.id for task in fx.tasks.get_active_by_car_number(_CAR)] == [task_id]


# ---- Пауза ----


async def test_notifications_skipped_while_max_paused_and_not_sent_after_resume(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    fx.backdate_history()
    delivery = fx.delivery()

    fx.storage.set_paused(True)
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))
    await fx.monitoring_check()
    await delivery.run_once()
    assert fx.sender.sent == []
    reasons = dict(fx.sql(
        "SELECT protocol_no, exclusion_reason FROM max_ge_fine_deliveries WHERE subscription_id = ?",
        (subscription.id,),
    ))
    assert reasons == {"P-1": EXCLUSION_HISTORY, "P-2": EXCLUSION_MAX_PAUSED}

    fx.storage.set_paused(False)
    await delivery.run_once()
    assert fx.sender.sent == []  # накопленное за паузу не рассылается

    fx.provider.records[_CAR].append(_record(_CAR, "P-3", 70))
    await fx.monitoring_check()
    await delivery.run_once()
    assert [("P-3" in text) for _, text, _ in fx.sender.sent] == [True]


async def test_georgia_notification_pause_stops_max_delivery(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.add_car()
    fx.backdate_history()
    fx.control.pause(at=datetime.now(timezone.utc))
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))
    await fx.monitoring_check()
    await fx.delivery().run_once()
    assert fx.sender.sent == []


async def test_first_check_notice_waits_for_resume(fx):
    fx.breaker.record_transport_failure()
    subscription = await fx.add_car()
    fx.sql("UPDATE max_ge_subscriptions SET created_at = '2026-01-01 00:00:10'")
    fx.breaker.record_success()
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.monitoring_check()

    fx.storage.set_paused(True)
    delivery = fx.delivery()
    await delivery.run_once()
    assert fx.sender.sent == []
    assert not fx.repository.get(subscription.id).baseline_pending
    fx.storage.set_paused(False)
    await delivery.run_once()
    assert len(fx.sender.sent) == 1 and "Неоплаченных штрафов: 1" in fx.sender.sent[0][1]


# ---- Идентификаторы MAX и Telegram не смешиваются ----


async def test_max_does_not_write_telegram_identity(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.add_car()
    task = fx.tasks.get_active_by_car_number(_CAR)[0]
    assert (task.telegram_chat_id, task.created_by_user_id) == (0, 0)
    assert fx.sql("SELECT COUNT(*) FROM fine_monitoring_subscriptions") == [(0,)]
    assert fx.sql("SELECT COUNT(*) FROM users") == [(0,)]


# ---- Сборка рантайма и фоновая доставка ----


def _config():
    return MaxBotConfig(
        bot="ge", token="t" * 32, mode="polling", webhook_secret=None, webhook_url=None, webhook_host="127.0.0.1",
        webhook_port=0, webhook_path="/max/ge", access="allowlist", api_base_url="https://max.invalid",
        ca_bundle=None,
    )


async def test_runtime_builds_from_shared_objects(fx):
    deps = MaxGeorgiaDeps(
        db_path=fx.db_path, task_repository=fx.tasks, detected_fine_repository=fx.fines,
        check_service=fx.check_service, subscription_service=fx.subscription_service, controller=fx.controller,
        status_tracker=fx.tracker, notification_control=fx.control, tz=_TBILISI, payment_help_url=_PAY_URL,
        payable_amount_service=fx.payable, plate_bootstrap_repository=fx.bootstrap, hooks=fx.hooks,
    )
    runtime = build_max_georgia_runtime(_config(), _FakeMaxApi(), deps)
    try:
        assert runtime.config.bot == "ge"
        assert len(runtime._background) == 1  # только доставка, своих проверок police.ge нет
    finally:
        runtime.close()


async def test_delivery_loop_survives_errors():
    calls = []

    class _Broken:
        async def run_once(self):
            calls.append(1)
            raise RuntimeError("boom")

    async def stop_after_two(_seconds):
        if len(calls) >= 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_delivery_loop(_Broken(), sleep=stop_after_two)
    assert len(calls) == 2


async def test_delivery_loop_marks_notifier_alive_only_after_a_successful_tick():
    class _Flaky:
        calls = 0

        async def run_once(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")

    delivery, ticks = _Flaky(), []

    async def stop_after_two(_seconds):
        if delivery.calls >= 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_delivery_loop(delivery, on_tick=lambda: ticks.append(delivery.calls), sleep=stop_after_two)
    assert ticks == [2]


# ---- Увеличение суммы к оплате ----


async def test_amount_increase_reaches_max_unless_shown_in_its_own_refresh(fx):
    overdue = {"last_date": "2026-11-01", "active_date": "2026-10-02"}
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50, **overdue)]
    fx.provider.records[_OTHER_CAR] = [_record(_OTHER_CAR, "P-9", 50, **overdue)]
    subscription = await fx.add_car()
    other = await fx.add_car(_OTHER_CAR)
    fx.backdate_history()
    stored_at = datetime.now(timezone.utc) - timedelta(days=40)
    fx.store_amount(_CAR, "P-1", 100, at=stored_at)
    fx.store_amount(_OTHER_CAR, "P-9", 100, at=stored_at)
    fx.gc.amounts = {"P-1": 150, "P-9": 150}

    # Увеличение нашёл Telegram-клиент — MAX-подписчик получает уведомление.
    telegram = fx.telegram_subscription()
    await fx.controller.handle_payable_amount_refresh(
        telegram.id, telegram_user_id=_TELEGRAM_OWNER, chat_id=_TELEGRAM_OWNER,
    )
    # Увеличение показано в ответе на «🔄» в MAX — этой подписке не дублируется.
    await fx.press(f"ge:amt:{other.id}")
    assert "150" in fx.api.last_text()

    delivery = fx.delivery()
    await delivery.run_once()
    await delivery.run_once()
    increases = [(user, text) for user, text, _ in fx.sender.sent if "150" in text]
    assert len(increases) == 1 and increases[0][0] == _MAX_USER and "№: P-1" in increases[0][1]
    assert fx.sql(
        "SELECT exclusion_reason FROM max_ge_amount_deliveries WHERE subscription_id = ?", (other.id,),
    ) == [("shown_in_refresh_reply",)]
    assert fx.sql(
        "SELECT delivered_at IS NOT NULL FROM max_ge_amount_deliveries WHERE subscription_id = ?", (subscription.id,),
    ) == [(1,)]


# ---- Ревью Turkey: без всплеска истории после простоя MAX ----


def _ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


async def test_stale_fines_after_max_downtime_are_not_replayed(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    fx.backdate_history()
    fx.provider.records[_CAR] += [_record(_CAR, "P-2", 60), _record(_CAR, "P-3", 70)]
    await fx.monitoring_check()
    # P-2 впервые увиден 4 дня назад (MAX-часть всё это время не работала).
    fx.sql("UPDATE detected_fines SET first_detected_at = ? WHERE external_fine_id = 'P-2'", (_ago(days=4),))

    await fx.delivery().run_once()
    assert [("P-3" in text) for _, text, _ in fx.sender.sent] == [True]
    reasons = dict(fx.sql(
        "SELECT protocol_no, exclusion_reason FROM max_ge_fine_deliveries WHERE subscription_id = ?",
        (subscription.id,),
    ))
    assert reasons == {"P-1": EXCLUSION_HISTORY, "P-2": EXCLUSION_STALE, "P-3": None}


async def test_only_latest_amount_increase_of_a_receipt_is_sent(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50, last_date="2026-11-01", active_date="2026-10-02")]
    subscription = await fx.add_car()
    fx.backdate_history()
    observed = datetime.now(timezone.utc).replace(tzinfo=None)
    older = fx.amounts.add_increase_event(
        car_number=_CAR, protocol_no="P-1", old_amount=50, new_amount=100, observed_at=observed, check_id=None,
    )
    latest = fx.amounts.add_increase_event(
        car_number=_CAR, protocol_no="P-1", old_amount=100, new_amount=150, observed_at=observed, check_id=None,
    )

    delivery = fx.delivery()
    await delivery.run_once()
    await delivery.run_once()
    assert len(fx.sender.sent) == 1 and "150" in fx.sender.sent[0][1]
    assert dict(fx.sql(
        "SELECT event_id, exclusion_reason FROM max_ge_amount_deliveries WHERE subscription_id = ?",
        (subscription.id,),
    )) == {older: EXCLUSION_SUPERSEDED, latest: None}


# ---- Ревью Turkey: точка отсчёта не сдвигается назад ----


async def test_baseline_never_moves_backwards(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    assert fx.repository.get(subscription.id).baseline_source == BASELINE_ADD_CHECK
    # Точка отсчёта фиксируется один раз.
    assert not fx.repository.set_baseline(subscription.id, at=datetime(2020, 1, 1), source="x", notice=True)

    task_id = subscription.monitoring_task_id
    fx.controller.handle_trusted_task_toggle(task_id, 0, telegram_user_id=_TRUSTED)
    later = "2099-01-01 00:00:00"
    fx.sql("UPDATE max_ge_subscriptions SET baseline_at = ?, activated_at = ? WHERE id = ?",
           (later, later, subscription.id))
    assert fx.repository.restore_after_manager_resume(task_id, now=datetime(2026, 12, 18, 9, 0)) == 1
    resumed = fx.repository.get(subscription.id)
    assert resumed.is_active
    assert (resumed.baseline_at, resumed.activated_at) == (datetime(2099, 1, 1), datetime(2099, 1, 1))
    assert resumed.baseline_source == BASELINE_ADD_CHECK


# ---- Ревью Turkey: недоступным MAX-получателям — ничего, и без запросов ----


async def test_blocked_recipient_gets_nothing_and_costs_no_georgian_card_sessions(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    fx.backdate_history()
    today = date(2026, 12, 18)
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}

    fx.storage.mark_blocked(_MAX_USER)  # пользователь заблокировал бота
    assert fx.payable.client_linked_car_numbers([_CAR], today=today) == set()
    assert fx.payable.auto_car_numbers([_CAR], today=today) == set()
    fx.provider.records[_CAR].append(_record(_CAR, "P-2", 60))
    await fx.monitoring_check()
    delivery = fx.delivery()
    await delivery.run_once()
    await delivery.run_once()
    assert fx.sender.sent == []
    assert dict(fx.sql(
        "SELECT protocol_no, exclusion_reason FROM max_ge_fine_deliveries WHERE subscription_id = ?",
        (subscription.id,),
    )) == {"P-1": EXCLUSION_HISTORY, "P-2": EXCLUSION_RECIPIENT_UNAVAILABLE}
    assert fx.sql("SELECT SUM(attempt_count) FROM max_ge_fine_deliveries") == [(0,)]  # без повторов

    # Вернулся (любое действие снимает отметку): пропущенное не догоняет,
    # новое приходит, номер снова в автоматических проверках суммы.
    await fx.text("/start")
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}
    fx.provider.records[_CAR].append(_record(_CAR, "P-3", 70))
    await fx.monitoring_check()
    await delivery.run_once()
    assert [("P-3" in text) for _, text, _ in fx.sender.sent] == [True]


async def test_georgian_card_skips_max_only_cars_nobody_can_be_told_about(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.add_car()
    today = date(2026, 12, 18)

    def selected():
        return (
            fx.payable.client_linked_car_numbers([_CAR], today=today),
            fx.payable.auto_car_numbers([_CAR], today=today),
        )

    assert selected() == ({_CAR}, {_CAR})
    fx.storage.set_paused(True)  # max_bot_admin.py ge pause
    assert selected() == (set(), set())
    fx.storage.set_paused(False)
    # Доставка MAX не отмечалась дольше NOTIFIER_ALIVE_SECONDS: MAX-часть не работает.
    fx.hook_clock[0] += NOTIFIER_ALIVE_SECONDS + 1
    assert selected() == (set(), set())
    fx.hooks.mark_alive()
    assert selected() == ({_CAR}, {_CAR})

    # Закрытое тестирование: пользователь не в списке допуска (revoke).
    allowlist_hooks = MaxGeorgiaSubscriberHooks(
        MaxGeorgiaRepository(fx.db_path), MaxBotStorage(fx.db_path, bot="ge"), public_access=False,
    )
    try:
        allowlist_hooks.mark_alive()
        assert allowlist_hooks.client_car_numbers([_CAR]) == set()
        fx.storage.allow(_MAX_USER)
        assert allowlist_hooks.client_car_numbers([_CAR]) == {_CAR}
    finally:
        allowlist_hooks.close()

    # Номер с Telegram-подпиской — в проверках как раньше, что бы ни было с MAX.
    fx.telegram_subscription()
    fx.storage.set_paused(True)
    assert fx.payable.auto_car_numbers([_CAR], today=today) == {_CAR}


async def test_max_only_plate_without_an_available_subscriber_gets_no_police_ge_checks(fx):
    """Решение владельца 18.12.2026: MAX выключен, на паузе, тестировщик
    исключён из списка допуска или заблокировал бота — первичной проверки и
    вечерней перепроверки для номера, который мониторит только MAX, нет
    (reader/public_bot/unwatched_plates.py). Подписки и история не
    меняются; доступ вернули — номер снова проверяется. Номер с
    Telegram-подпиской проверяется всегда."""
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    subscription = await fx.add_car()
    plate_filter = UnwatchedMaxPlateFilter(fx.telegram_subscriptions, fx.hooks)
    assert plate_filter.unwatched([_CAR]) == set()

    fx.storage.set_paused(True)  # max_bot_admin.py ge pause
    assert plate_filter.unwatched([_CAR]) == {_CAR}
    fx.storage.set_paused(False)
    fx.storage.mark_blocked(_MAX_USER)
    assert plate_filter.unwatched([_CAR]) == {_CAR}
    await fx.text("/start")  # вернулся — отметка снята
    assert plate_filter.unwatched([_CAR]) == set()
    # MAX выключен: хуков нет.
    assert UnwatchedMaxPlateFilter(fx.telegram_subscriptions, None).unwatched([_CAR]) == {_CAR}

    # Закрытое тестирование: не в списке допуска — без проверок; вернули — снова.
    allowlist_hooks = MaxGeorgiaSubscriberHooks(
        MaxGeorgiaRepository(fx.db_path), MaxBotStorage(fx.db_path, bot="ge"), public_access=False,
    )
    try:
        allowlist_hooks.mark_alive()
        allowlist_filter = UnwatchedMaxPlateFilter(fx.telegram_subscriptions, allowlist_hooks)
        assert allowlist_filter.unwatched([_CAR]) == {_CAR}
        fx.storage.allow(_MAX_USER)
        assert allowlist_filter.unwatched([_CAR]) == set()
    finally:
        allowlist_hooks.close()

    # Подписка, задача и история те же.
    assert fx.repository.get(subscription.id).is_active
    assert [task.status for task in fx.tasks.list_by_car_number(_CAR)] == ["active"]

    # Номер с Telegram-подпиской — в проверках, что бы ни было с MAX.
    fx.telegram_subscription()
    fx.storage.set_paused(True)
    assert plate_filter.unwatched([_CAR]) == set()
    assert UnwatchedMaxPlateFilter(fx.telegram_subscriptions, None).unwatched([_CAR]) == set()


async def test_only_blocking_errors_mark_the_max_user_blocked(fx):
    fx.provider.records[_CAR] = [_record(_CAR, "P-1", 50)]
    await fx.add_car()
    fx.backdate_history()

    class _FailingSender(_NotificationSender):
        def __init__(self, code, status):
            super().__init__()
            self.code, self.status = code, status

        async def send_notification(self, max_user_id, text, keyboard):
            raise MaxApiError(method="POST", path="/messages", status=self.status, code=self.code, message=None)

    for code, status, blocked in (("internal", 500, []), ("user.blocked", 403, [_MAX_USER])):
        sender = _FailingSender(code, status)
        delivery = fx.delivery()
        delivery._sender = sender
        fx.provider.records[_CAR].append(_record(_CAR, f"P-{code}", 60))
        await fx.monitoring_check()
        await delivery.run_once()
        assert sender.blocked == blocked
