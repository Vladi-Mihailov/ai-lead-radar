"""MAX-бот Турции внутри процесса Telegram-бота: общие лимиты и очередь GİB,
отсутствие лишних запросов к источникам, изоляция данных пользователей,
уведомления (без исторических и без «новой задолженности» при подключении),
пауза и выключатель, независимость Telegram-прохода от сбоев MAX.

Без сети: настоящий UnifiedTurkeyCheckService с фейковыми провайдерами
(считают запросы), настоящая очередь и суточный лимит GİB, временная SQLite,
фейковый MAX API."""

import asyncio
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.max_bot.api import MaxApiError  # noqa: E402
from reader.max_bot.runtime import MaxDispatcher, MaxResponder  # noqa: E402
from reader.max_bot.storage import MaxBotStorage  # noqa: E402
from reader.max_bot.turkey import keyboards as kb  # noqa: E402
from reader.max_bot.turkey.conversation import MaxTurkeyBot  # noqa: E402
from reader.max_bot.settings import load_max_bot_config  # noqa: E402
from reader.max_bot.turkey import embedded  # noqa: E402
from reader.max_bot.turkey.embedded import (  # noqa: E402
    build_runtime_factory,
    create_monitoring_hook,
    monitored_plates_limit,
    run_max_turkey,
)
from reader.max_bot.turkey.monitoring import MaxTurkeyMonitoringHook  # noqa: E402
from reader.max_bot.turkey.repository import MaxTurkeyRepository  # noqa: E402
from reader.max_bot.turkey.service import (  # noqa: E402
    CHECK_IN_PROGRESS,
    MAX_CARS_PER_USER,
    MaxTurkeyService,
    MonitoredPlatesLimitReached,
)
from reader.max_bot.updates import parse_update  # noqa: E402
from reader.turkey_bot.avrasya.models import AvrasyaCaptchaChallenge, AvrasyaSubmitOutcome  # noqa: E402
from reader.turkey_bot.gib.daily_queue import MAX_GIB_RESERVE, GibCheckQueue, GibDailyBudget  # noqa: E402
from reader.turkey_bot.gib.models import CaptchaChallenge  # noqa: E402
from reader.turkey_bot.gib.parser import parse_submit_response  # noqa: E402
from reader.turkey_bot.kgm.models import KgmCaptchaChallenge, KgmSubmitOutcome  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import TurkeyMonitoringSubscriptionRepository  # noqa: E402
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import (  # noqa: E402
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402

PLATE = "A123AA123"
PLATE2 = "B456BB456"
USER = 4201
OTHER = 4202
TELEGRAM_USER = 9101
# 18.12.2026 18:00 UTC = 21:00 по Стамбулу — плановый проход.
DAY1 = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
_NO_DEBT_TEXT = "Girdiğiniz plakaya ait borç bulunamadı."
_GIB_NO_DEBT = {"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]}


def _gib_debt(amount):
    return {"BORCLAR": [{"KK_BORC": amount, "KK_GECIKMEZAMMI": "0.00", "KK_INDIRIM_MIKTARI": "0.00",
                         "KK_TUTANAKNO": "XX00000001"}], "messages": None}


class _Clock:
    def __init__(self, start=DAY1):
        self.now = start

    def __call__(self):
        return self.now


class _Closeable:
    async def aclose(self):
        pass


class _Gib:
    def __init__(self):
        self.answers = {}
        self.submits = []

    def factory(self):
        gib = self

        class _Provider:
            async def start(self):
                return CaptchaChallenge(image_id="cid", image_png=b"PNG")

            async def refresh_captcha(self):
                return CaptchaChallenge(image_id="cid2", image_png=b"PNG")

            async def submit(self, *, plate, image_id, captcha_code):
                gib.submits.append(plate)
                return parse_submit_response(gib.answers.get(plate, _GIB_NO_DEBT))

        return _Closeable(), _Provider()


class _Counting:
    def __init__(self, challenge, outcome):
        self.challenge, self.outcome, self.submits = challenge, outcome, []

    async def start(self):
        return self.challenge

    async def refresh_captcha(self):
        return self.challenge

    async def submit(self, *, plate, captcha_code):
        self.submits.append(plate)
        return self.outcome


class _FixedCaptcha:
    async def resolve(self, *, provider, image_png):
        return "ABCDE"


_KGM_NO_DEBT = KgmSubmitOutcome(kind="no_debt", kgm_total=Decimal(0), yid_total=Decimal(0), grand_total=Decimal(0))
_KGM_REJECTED = KgmSubmitOutcome(kind="rejected", kgm_total=None, yid_total=None, grand_total=None)


class FakeApi:
    def __init__(self):
        self.calls = []
        self._mid = 0

    async def send_message(self, *, text, user_id=None, chat_id=None, attachments=None, fmt="html", notify=True):
        self._mid += 1
        self.calls.append({"op": "send", "user_id": user_id, "text": text, "attachments": attachments})
        return f"mid{self._mid}"

    async def answer_callback(self, callback_id, *, message=None, notification=None, pace_key=None):
        self.calls.append({"op": "answer", "message": message, "notification": notification})

    async def edit_message(self, message_id, *, text, attachments=None, fmt="html", pace_key=None):
        self.calls.append({"op": "edit", "message_id": message_id, "text": text, "attachments": attachments})


class FakeSender:
    def __init__(self, fail_for=(), blocked_for=()):
        self.sent, self.blocked = [], []
        self.fail_for, self.blocked_for = set(fail_for), set(blocked_for)

    async def send_notification(self, max_user_id, text, keyboard):
        if max_user_id in self.blocked_for:
            raise MaxApiError(method="POST", path="/messages", status=403, code="chat.denied", message=None)
        if max_user_id in self.fail_for:
            raise MaxApiError(method="POST", path="/messages", status=500, code="internal", message=None)
        self.sent.append((max_user_id, text))

    def mark_blocked(self, max_user_id):
        self.blocked.append(max_user_id)


class FakeTelegramNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


def _plain(html):
    return re.sub(r"<[^>]+>", "", html or "").replace("&amp;", "&")


class World:
    """Процесс turkeybot в миниатюре: общий check_service, очередь и лимит
    GİB, Telegram-подписки и MAX-часть на одной БД."""

    def __init__(self, tmp_path, *, max_hook=True):
        db = tmp_path / "users.db"
        self.db = db
        self.clock = _Clock()
        self.gib = _Gib()
        self.avrasya = _Counting(
            AvrasyaCaptchaChallenge(image_png=b"A"),
            AvrasyaSubmitOutcome(kind="no_debt", status_code=404, messages=(), raw_data=None),
        )
        self.kgm = _Counting(KgmCaptchaChallenge(image_png=b"K"), _KGM_NO_DEBT)
        self.budget = GibDailyBudget(db, clock=self.clock)
        self.queue = GibCheckQueue(db)
        self.check_service = UnifiedTurkeyCheckService(
            self.gib.factory, lambda: (_Closeable(), self.avrasya), lambda: (_Closeable(), self.kgm),
            captcha_resolver=_FixedCaptcha(), gib_daily_budget=self.budget, avrasya_enabled=False,
        )
        self.runs = TurkeyCheckRunRepository(db)
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(db)
        self.storage = MaxBotStorage(db, bot="tr")
        self.repo = MaxTurkeyRepository(db)
        self.hook = MaxTurkeyMonitoringHook(self.repo, self.runs, self.storage) if max_hook else None
        if self.hook is not None:
            self.hook.mark_alive()  # как run_notifier работающей MAX-части
        self.telegram = FakeTelegramNotifier()
        self.monitoring = TurkeyMonitoringService(
            self.check_service, self.runs, self.subscriptions, self.telegram,
            gib_queue=self.queue, gib_budget=self.budget, clock=self.clock, max_hook=self.hook,
        )
        self.service = MaxTurkeyService(self.repo, self.runs, self.check_service, clock=self.clock)
        self.api = FakeApi()
        self.bot = MaxTurkeyBot(self.service, self.storage, payment_help_url="https://t.me/example_operator")
        self.dispatcher = MaxDispatcher(self.storage, self.bot, MaxResponder(self.api))
        self.storage.allow(USER)
        self.storage.allow(OTHER)

    def telegram_subscribe(self, plate, user=TELEGRAM_USER):
        self.subscriptions.enable(
            telegram_user_id=user, telegram_chat_id=user, plate=plate, next_check_at=DAY1 - timedelta(minutes=1),
        )

    def max_car(self, plate, user=USER, *, monitoring=True):
        car, _ = self.service.add_car(max_user_id=user, plate=plate)
        if monitoring:
            self.service.enable_monitoring(car)
        return car

    async def message(self, text, user=USER, mid="m1"):
        await self.dispatcher.process(parse_update({
            "update_type": "message_created", "timestamp": 1797000000000,
            "message": {"sender": {"user_id": user}, "recipient": {"chat_id": 1, "chat_type": "dialog"},
                        "body": {"mid": mid, "text": text}},
        }))

    async def press(self, payload, user=USER, ts=1797000000001):
        await self.dispatcher.process(parse_update({
            "update_type": "message_callback", "timestamp": ts,
            "callback": {"callback_id": f"cb{ts}", "payload": payload, "user": {"user_id": user}},
            "message": {"recipient": {"chat_id": 1, "chat_type": "dialog"}, "body": {"mid": "mid-kb"}},
        }))

    def last_text(self):
        for call in reversed(self.api.calls):
            if call["op"] in ("send", "edit"):
                return _plain(call["text"])
            if call["op"] == "answer" and call["message"]:
                return _plain(call["message"]["text"])
        return ""

    async def pass_and_notify(self, sender=None):
        await self.monitoring.run_scheduled_batch("21:00")
        sender = sender or FakeSender()
        await self.hook.notify_pending(sender)
        return sender

    def runs_by_owner(self):
        return dict(self.runs._conn.execute(
            "SELECT telegram_user_id, COUNT(*) FROM turkey_check_runs GROUP BY telegram_user_id").fetchall())


def _provider(name, status, total="0", *, error_type=None):
    status = ProviderStatus(status)
    return ProviderCheckResult(
        provider=name, status=status, debt_count=1 if status == ProviderStatus.HAS_DEBT else 0,
        principal_amount=None, penalty_amount=None, total_amount=Decimal(total), items=(),
        error_type=error_type or ("transport_error" if status == ProviderStatus.ERROR else None), checked_at=DAY1,
    )


def _unified(plate, *providers):
    return UnifiedCheckResult(
        plate=plate, started_at=DAY1, finished_at=DAY1, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers), providers=tuple(providers),
    )


# ---- ручная проверка: без GİB и Avrasya, только KGM ----


async def test_manual_check_requests_only_kgm_never_gib_or_avrasya(tmp_path):
    world = World(tmp_path)
    await world.message(PLATE)
    car = world.repo.get_car_by_plate(USER, PLATE)
    assert car is not None
    await world.press(kb.action("chk", car.id))

    assert world.gib.submits == [] and world.avrasya.submits == [] and world.kgm.submits == [PLATE]
    assert world.budget.used_today() == 0
    text = world.last_text()
    # Тоннель — раздел KGM; выключенная прямая проверка Avrasya не показывается.
    assert "🚇 Евразийский тоннель —" in text and "🛣 Платные дороги и мосты —" in text
    assert "Avrasya" not in text and "приостановлена" not in text


async def test_check_result_never_shows_gib_or_history_of_telegram_users_or_other_max_users(tmp_path):
    world = World(tmp_path)
    world.gib.answers[PLATE] = _gib_debt("1500.00")
    # Telegram-клиент с мониторингом: проход нашёл долг GİB по его номеру.
    world.telegram_subscribe(PLATE)
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.gib.submits == [PLATE]
    # Другой MAX-пользователь проверял тот же номер.
    world.max_car(PLATE, OTHER, monitoring=False)
    await world.service.check_now(world.repo.get_car_by_plate(OTHER, PLATE))

    car = world.max_car(PLATE, USER, monitoring=False)
    assert world.service.history(USER, PLATE) == []
    view = await world.service.check_now(car)
    assert view.saved_gib is None and not view.has_debt
    assert len(world.service.history(USER, PLATE)) == 1
    text = world.bot._check_reply(car, view).text
    assert "1 500" not in text and "1500" not in text


async def test_after_own_monitoring_pass_saved_gib_is_shown_with_date_and_debt_buttons(tmp_path):
    world = World(tmp_path)
    world.gib.answers[PLATE] = _gib_debt("1500.00")
    car = world.max_car(PLATE)
    await world.pass_and_notify()
    view = await world.service.check_now(car)
    assert view.saved_gib is not None and view.saved_gib.result.status == ProviderStatus.HAS_DEBT
    assert view.has_debt and not view.offer_monitoring
    reply = world.bot._check_reply(car, view)
    assert "1 500" in reply.text
    labels = [button.text for row in reply.keyboard for button in row]
    assert kb.PAYMENT_HELP_LABEL in labels


# ---- плановый проход: одна проверка номера, общий лимит GİB ----


async def test_plate_with_telegram_and_max_subscribers_is_checked_once(tmp_path):
    world = World(tmp_path)
    world.gib.answers[PLATE] = _gib_debt("1500.00")
    world.telegram_subscribe(PLATE)
    world.max_car(PLATE)
    sender = await world.pass_and_notify()

    assert world.gib.submits == [PLATE] and world.kgm.submits == [PLATE] and world.avrasya.submits == []
    assert world.budget.used_today() == 1
    # Telegram-подписчик получил своё, MAX-подписчик — своё.
    assert any("1 500" in text for _, text in world.telegram.sent)
    assert len(sender.sent) == 1 and sender.sent[0][0] == USER
    assert "на момент подключения" in sender.sent[0][1] and "Новая задолженность" not in sender.sent[0][1]
    # MAX выдана та же проверка Telegram-подписки — второй записи в истории нет.
    assert world.runs_by_owner() == {TELEGRAM_USER: 1}
    assert len(world.service.history(USER, PLATE)) == 1


_MAX_PLATES = [f"M{index:03d}MM34" for index in range(1, 8)]


def _spend(world, attempts):
    for _ in range(attempts):
        assert world.budget.try_consume()


async def test_max_reserve_goes_first_and_takes_at_most_five_attempts(tmp_path):
    world = World(tmp_path)
    assert MAX_GIB_RESERVE == 5
    world.telegram_subscribe(PLATE2)
    world.queue.plan([PLATE2], now=DAY1 - timedelta(days=3), seed_last_success=lambda _plate: DAY1 - timedelta(days=3))
    for plate in _MAX_PLATES[:6]:
        world.max_car(plate)
    await world.pass_and_notify()

    # Резерв: 5 номеров MAX в начале; затем Telegram; шестой номер MAX — в
    # конце, из остатка лимита. Каждый номер — один раз GİB и один раз KGM.
    first, rest = world.gib.submits[:5], world.gib.submits[5:]
    assert set(first) <= set(_MAX_PLATES[:6]) and len(set(first)) == 5
    assert rest == [PLATE2, (set(_MAX_PLATES[:6]) - set(first)).pop()]
    assert sorted(world.kgm.submits) == sorted([PLATE2, *_MAX_PLATES[:6]])
    assert world.budget.used_today() == 7


async def test_max_reserve_stays_inside_the_daily_limit(tmp_path):
    world = World(tmp_path)
    world.telegram_subscribe(PLATE2)
    for plate in _MAX_PLATES[:6]:
        world.max_car(plate)
    _spend(world, 97)
    await world.pass_and_notify()
    # В сутках осталось 3 попытки: резерв MAX берёт их, лимит 100 не превышен.
    assert len(world.gib.submits) == 3 and set(world.gib.submits) <= set(_MAX_PLATES)
    assert world.budget.used_today() == 100 and world.budget.try_consume() is False
    assert sorted(world.kgm.submits) == sorted([PLATE2, *_MAX_PLATES[:6]])


async def test_unused_max_reserve_goes_to_telegram_plates(tmp_path):
    world = World(tmp_path)
    telegram_plates = [f"T{index:03d}TT34" for index in range(1, 6)]
    for plate in telegram_plates:
        world.telegram_subscribe(plate)
    world.max_car(PLATE)
    _spend(world, 94)
    await world.pass_and_notify()
    # MAX взял из резерва 1 попытку — оставшиеся 5 достались Telegram.
    assert world.gib.submits[0] == PLATE and sorted(world.gib.submits[1:]) == sorted(telegram_plates)
    assert world.budget.used_today() == 100


async def test_max_reserve_is_per_day_a_repeated_pass_gets_only_the_rest(tmp_path):
    world = World(tmp_path)
    for plate in _MAX_PLATES[:3]:
        world.max_car(plate)
    await world.pass_and_notify()
    assert sorted(world.gib.submits) == sorted(_MAX_PLATES[:3]) and world.budget.reserve_used_today() == 3

    # Повторный проход в те же сутки (рестарт процесса в минуту прохода):
    # резерв — только оставшиеся 2 попытки, третий новый номер MAX — после Telegram.
    for plate in _MAX_PLATES[3:6]:
        world.max_car(plate)
    world.telegram_subscribe(PLATE2)
    world.gib.submits.clear()
    await world.pass_and_notify()
    assert set(world.gib.submits[:2]) <= set(_MAX_PLATES[3:6]) and world.gib.submits[2] == PLATE2
    assert sorted(world.gib.submits[:2] + world.gib.submits[3:]) == sorted(_MAX_PLATES[3:6])
    assert world.budget.reserve_used_today() == 5


async def test_max_reserve_failure_never_stops_the_telegram_pass(tmp_path):
    world = World(tmp_path)
    world.telegram_subscribe(PLATE2)
    world.max_car(PLATE)

    def broken(_attempts):
        raise sqlite3.OperationalError("database is locked")

    world.budget.reserve_for = broken
    await world.pass_and_notify()
    # Резерв не сработал — Telegram как обычно, номер MAX — в конце прохода.
    assert world.gib.submits == [PLATE2, PLATE] and world.kgm.submits == [PLATE2, PLATE]


async def test_max_reserve_rotates_so_no_max_plate_waits_forever(tmp_path):
    world = World(tmp_path)
    for plate in _MAX_PLATES:
        world.max_car(plate)
    checked_by_day = []
    for day in range(2):
        world.clock.now = DAY1 + timedelta(days=day)
        _spend(world, 95)  # как будто остальное сутки уже израсходовали номера Telegram
        world.gib.submits.clear()
        await world.pass_and_notify()
        checked_by_day.append(list(world.gib.submits))
    assert [len(checked) for checked in checked_by_day] == [5, 5]
    # На вторые сутки первыми — два номера, которым вчера не хватило резерва.
    assert set(checked_by_day[1][:2]) == set(_MAX_PLATES) - set(checked_by_day[0])
    assert set(checked_by_day[0]) | set(checked_by_day[1]) == set(_MAX_PLATES)


async def test_max_down_no_max_only_checks_and_no_burst_after_recovery(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    world.max_car(PLATE2)
    world.telegram_subscribe(PLATE2)
    world.hook._alive_at = None  # MAX-часть не запустилась / перезапускается
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.kgm.submits == [PLATE2] and world.gib.submits == [PLATE2]
    assert world.hook.pending() == 0 and world.service.history(USER, PLATE2) == []
    assert world.runs_by_owner() == {TELEGRAM_USER: 1}

    # Работает: несколько результатов одного номера до рассылки — один, последний.
    world.hook.mark_alive()
    for total in ("100", "250"):
        await world.hook.on_plate_result(PLATE, _unified(PLATE, _provider("gib", "has_debt", total)), initiator="t")
    await world.hook.on_plate_result(PLATE, _unified(PLATE, _provider("kgm", "no_debt")), initiator="t_retry")
    assert world.hook.pending() == 1
    sender = FakeSender()
    await world.hook.notify_pending(sender)
    assert len(sender.sent) == 1 and "250" in sender.sent[0][1] and "100" not in sender.sent[0][1]
    assert set(world.repo.get_seen(world.repo.get_monitoring(USER, PLATE).id)) == {"gib", "kgm"}


class _OnTelegramSend(FakeTelegramNotifier):
    """Действие в середине прохода — во время Telegram-части."""

    def __init__(self, action):
        super().__init__()
        self._action = action

    async def send(self, *, telegram_chat_id, text):
        await super().send(telegram_chat_id=telegram_chat_id, text=text)
        self._action()


async def test_max_paused_during_the_pass_its_plates_are_not_checked(tmp_path):
    world = World(tmp_path)
    world.monitoring._max_gib_reserve = 0  # номер MAX дожидается конца прохода
    world.gib.answers[PLATE2] = _gib_debt("1500.00")
    world.telegram_subscribe(PLATE2)
    world.max_car(PLATE)
    world.monitoring._notifier = _OnTelegramSend(lambda: world.storage.set_paused(True))
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.gib.submits == [PLATE2] and world.kgm.submits == [PLATE2]
    assert world.budget.used_today() == 1


async def test_max_paused_during_its_reserve_no_further_max_plates_are_checked(tmp_path):
    world = World(tmp_path)
    world.telegram_subscribe(PLATE2)
    world.max_car(PLATE)
    world.max_car(PLATE2.replace("B", "C"))
    real_submit = world.kgm.submit

    async def pause_after_first(*, plate, captcha_code):
        outcome = await real_submit(plate=plate, captcha_code=captcha_code)
        world.storage.set_paused(True)
        return outcome

    world.kgm.submit = pause_after_first
    await world.monitoring.run_scheduled_batch("21:00")
    first_max = world.kgm.submits[0]
    assert world.kgm.submits == [first_max, PLATE2] and world.gib.submits == [first_max, PLATE2]


async def test_max_started_during_the_pass_its_plates_are_checked_at_the_end(tmp_path):
    world = World(tmp_path)
    world.gib.answers[PLATE2] = _gib_debt("1500.00")
    world.telegram_subscribe(PLATE2)
    world.max_car(PLATE)
    world.hook._alive_at = None  # процесс только что перезапущен
    world.monitoring._notifier = _OnTelegramSend(world.hook.mark_alive)
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.gib.submits == [PLATE2, PLATE] and world.kgm.submits == [PLATE2, PLATE]
    assert len(world.service.history(USER, PLATE)) == 1


async def test_retry_error_never_replaces_a_successful_result_in_the_queue(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    await world.hook.on_plate_result(PLATE, _unified(PLATE, _provider("gib", "has_debt", "150")), initiator="t")
    await world.hook.on_plate_result(PLATE, _unified(PLATE, _provider("gib", "error")), initiator="t_retry")
    sender = FakeSender()
    await world.hook.notify_pending(sender)
    assert len(sender.sent) == 1 and "на момент подключения" in sender.sent[0][1]


async def test_older_result_than_already_seen_is_not_notified(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    subscription_id = world.repo.get_monitoring(USER, PLATE).id
    world.repo.set_seen(subscription_id, _provider("kgm", "has_debt", "90"))  # ручная проверка, DAY1
    older = ProviderCheckResult(
        provider="kgm", status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=None, penalty_amount=None,
        total_amount=Decimal(0), items=(), error_type=None, checked_at=DAY1 - timedelta(hours=1),
    )
    sender = FakeSender()
    await world.hook.notify_plate(PLATE, _unified(PLATE, older), sender)
    assert sender.sent == []


async def test_stale_pending_result_is_not_sent(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    now = [1000.0]
    world.hook._clock = lambda: now[0]
    world.hook.mark_alive()
    await world.hook.on_plate_result(PLATE, _unified(PLATE, _provider("gib", "has_debt", "150")), initiator="t")
    now[0] += 7 * 3600
    sender = FakeSender()
    await world.hook.notify_pending(sender)
    assert sender.sent == [] and world.repo.get_seen(world.repo.get_monitoring(USER, PLATE).id) == {}


async def test_max_only_plate_shares_the_gib_queue_and_the_daily_limit(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    for _ in range(100):
        world.budget.try_consume()

    await world.pass_and_notify()
    assert world.gib.submits == [] and world.kgm.submits == [PLATE]

    world.clock.now += timedelta(days=1)
    await world.pass_and_notify()
    assert world.gib.submits == [PLATE] and world.budget.used_today() == 1
    # Второй проход в те же сутки GİB для номера больше не запрашивает.
    await world.pass_and_notify()
    assert world.gib.submits == [PLATE] and world.budget.used_today() == 1


async def test_two_max_subscribers_of_one_plate_cause_one_check(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE, USER)
    world.max_car(PLATE, OTHER)
    await world.pass_and_notify()
    assert world.gib.submits == [PLATE] and world.kgm.submits == [PLATE]
    assert len(world.service.history(USER, PLATE)) == 1 and len(world.service.history(OTHER, PLATE)) == 1


async def test_max_only_plate_captcha_failure_gets_one_retry_without_telegram_side_effects(tmp_path):
    world = World(tmp_path)
    world.kgm.outcome = _KGM_REJECTED
    world.max_car(PLATE)
    await world.monitoring.run_scheduled_batch("21:00")
    first = len(world.kgm.submits)
    assert world.monitoring.has_due_retries(DAY1 + timedelta(minutes=6))

    world.kgm.outcome = _KGM_NO_DEBT
    await world.monitoring.run_due_retries(DAY1 + timedelta(minutes=6))
    assert len(world.kgm.submits) == first + 1
    assert world.gib.submits == [PLATE]  # GİB — только в основном проходе
    assert world.telegram.sent == []
    owners = {row[0] for row in world.runs._conn.execute("SELECT DISTINCT telegram_user_id FROM turkey_check_runs")}
    assert owners == {0}
    await world.monitoring.run_due_retries(DAY1 + timedelta(minutes=20))
    assert len(world.kgm.submits) == first + 1


async def test_max_only_retry_is_skipped_when_max_was_paused_after_the_pass(tmp_path):
    world = World(tmp_path)
    world.kgm.outcome = _KGM_REJECTED
    world.max_car(PLATE)
    await world.monitoring.run_scheduled_batch("21:00")
    first = len(world.kgm.submits)
    world.storage.set_paused(True)
    await world.monitoring.run_due_retries(DAY1 + timedelta(minutes=6))
    assert len(world.kgm.submits) == first


# ---- уведомления ----


async def test_first_result_is_state_at_connection_then_only_changes(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    hook, sender = world.hook, FakeSender()

    await hook.notify_plate(PLATE, _unified(PLATE, _provider("gib", "has_debt", "150"), _provider("kgm", "no_debt")),
                            sender)
    assert len(sender.sent) == 1
    assert "на момент подключения" in sender.sent[0][1] and "Новая задолженность" not in sender.sent[0][1]

    await hook.notify_plate(PLATE, _unified(PLATE, _provider("gib", "has_debt", "150"), _provider("kgm", "no_debt")),
                            sender)
    assert len(sender.sent) == 1

    # Ошибка и неполный ответ KGM не сравниваются и ничего не «гасят».
    await hook.notify_plate(PLATE, _unified(
        PLATE, _provider("gib", "error"), _provider("kgm", "error", error_type="partial_unchecked:otoyol"),
    ), sender)
    assert len(sender.sent) == 1

    await hook.notify_plate(PLATE, _unified(PLATE, _provider("gib", "has_debt", "200")), sender)
    assert len(sender.sent) == 2 and "Изменение задолженности" in sender.sent[1][1]

    await hook.notify_plate(PLATE, _unified(PLATE, _provider("gib", "no_debt"), _provider("kgm", "has_debt", "90")),
                            sender)
    assert "погашена" in sender.sent[2][1] and "Новая задолженность" in sender.sent[3][1]


async def test_no_debt_first_result_is_silent_baseline(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    sender = await world.pass_and_notify()
    assert sender.sent == []
    assert set(world.repo.get_seen(world.repo.get_monitoring(USER, PLATE).id)) == {"gib", "kgm"}


async def test_debt_already_seen_in_manual_check_is_not_notified_again(tmp_path):
    world = World(tmp_path)
    world.kgm.outcome = KgmSubmitOutcome(kind="has_debt", kgm_total=Decimal(90), yid_total=Decimal(0),
                                         grand_total=Decimal(90))
    car = world.max_car(PLATE)
    await world.service.check_now(car)
    sender = await world.pass_and_notify()
    assert not any("KGM" in text for _, text in sender.sent)


async def test_seen_snapshot_never_moves_backwards(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    subscription_id = world.repo.get_monitoring(USER, PLATE).id
    newer = _provider("kgm", "has_debt", "90")
    older = ProviderCheckResult(
        provider="kgm", status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=None, penalty_amount=None,
        total_amount=Decimal(0), items=(), error_type=None, checked_at=DAY1 - timedelta(hours=1),
    )
    world.repo.set_seen(subscription_id, newer)
    world.repo.set_seen(subscription_id, older)
    assert world.repo.get_seen(subscription_id)["kgm"].total_amount == Decimal(90)


async def test_failed_delivery_keeps_the_change_and_blocked_user_is_marked(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE, USER)
    world.max_car(PLATE, OTHER)
    result = _unified(PLATE, _provider("gib", "has_debt", "150"))
    sender = FakeSender(fail_for={USER}, blocked_for={OTHER})
    outcome = await world.hook.notify_plate(PLATE, result, sender)
    assert outcome.sent == 0 and sender.blocked == [OTHER]
    retry = FakeSender()
    await world.hook.notify_plate(PLATE, result, retry)
    assert [user for user, _ in retry.sent] == [USER, OTHER]


# ---- пауза, допуск, выключатель, изоляция сбоев ----


async def test_paused_max_causes_no_checks_no_runs_and_no_messages(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE)
    world.storage.set_paused(True)
    await world.pass_and_notify()
    assert world.gib.submits == [] and world.kgm.submits == []
    world.telegram_subscribe(PLATE2)
    world.max_car(PLATE2)
    await world.pass_and_notify()
    assert world.service.history(USER, PLATE2) == []
    await world.message("hi", mid="p1")
    assert world.api.calls == []


async def test_blocked_or_not_allowlisted_subscribers_are_not_served(tmp_path):
    world = World(tmp_path)
    world.max_car(PLATE, USER)
    world.max_car(PLATE2, OTHER)
    await world.message("/start", user=OTHER, mid="o1")  # отметка blocked — только у известного боту пользователя
    world.storage.revoke(USER)
    world.storage.mark_blocked(OTHER)
    assert world.storage.get_user(OTHER).blocked_at is not None
    await world.pass_and_notify()
    assert world.gib.submits == [] and world.kgm.submits == []


async def test_max_failure_never_breaks_the_telegram_pass(tmp_path):
    class _BrokenHook:
        def active_plates(self):
            raise RuntimeError("MAX DB unavailable")

        async def on_plate_result(self, plate, result, *, initiator):
            raise RuntimeError("MAX DB unavailable")

    world = World(tmp_path)
    world.monitoring._max_hook = _BrokenHook()
    world.gib.answers[PLATE] = _gib_debt("1500.00")
    world.telegram_subscribe(PLATE)
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.gib.submits == [PLATE]
    assert any("1 500" in text for _, text in world.telegram.sent)


async def test_switch_off_by_default_no_hook_and_nothing_started(tmp_path):
    db = tmp_path / "users.db"
    runs = TurkeyCheckRunRepository(db)
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM", encoding="utf-8")
    valid = {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
             "MAX_CA_BUNDLE": str(ca)}
    assert create_monitoring_hook({}, db, runs) is None
    assert create_monitoring_hook({**valid, "MAX_TR_ENABLED": "yes"}, db, runs) is None
    # Включён, но настроен неверно: MAX не запустится — и в проход его номера не попадают.
    assert create_monitoring_hook({"MAX_TR_ENABLED": "on"}, db, runs) is None
    assert create_monitoring_hook({**valid, "MAX_CA_BUNDLE": str(tmp_path / "missing.pem")}, db, runs) is None
    await asyncio.wait_for(run_max_turkey({}, db, None, runs, None, payment_help_url=None), 1)
    await asyncio.wait_for(run_max_turkey({"MAX_TR_ENABLED": "on"}, db, None, runs, None, payment_help_url=None), 1)
    hook = create_monitoring_hook(valid, db, runs)
    assert hook is not None and not hook._public_access
    assert create_monitoring_hook({**valid, "MAX_TR_ACCESS": "public"}, db, runs)._public_access


async def test_hook_factory_failure_never_stops_the_telegram_bot(tmp_path, monkeypatch):
    from reader.max_bot.turkey import embedded

    def broken(*args, **kwargs):
        raise RuntimeError("MAX schema failed")

    monkeypatch.setattr(embedded, "MaxTurkeyRepository", broken)
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM", encoding="utf-8")
    env = {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32, "MAX_CA_BUNDLE": str(ca)}
    assert create_monitoring_hook(env, tmp_path / "users.db", TurkeyCheckRunRepository(tmp_path / "users.db")) is None


async def test_max_part_not_started_without_its_monitoring_hook(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM", encoding="utf-8")
    env = {"MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32,
           "MAX_CA_BUNDLE": str(ca), "MAX_API_BASE_URL": "http://127.0.0.1:9"}
    runs = TurkeyCheckRunRepository(tmp_path / "users.db")
    await asyncio.wait_for(run_max_turkey(env, tmp_path / "users.db", None, runs, None, payment_help_url=None), 1)


async def test_telegram_client_paths_ignore_max_checks(tmp_path):
    world = World(tmp_path)
    car = world.max_car(PLATE, monitoring=False)
    await world.service.check_now(car)
    assert world.runs.latest_successful_provider_result_id(PLATE, "kgm") is None
    assert world.runs.get_latest_reliable_run_for_plate(PLATE) is None


async def test_without_max_hook_telegram_pass_is_unchanged(tmp_path):
    world = World(tmp_path, max_hook=False)
    world.repo.add_car(max_user_id=USER, plate=PLATE2)  # MAX-машина при выключенном MAX
    world.telegram_subscribe(PLATE)
    await world.monitoring.run_scheduled_batch("21:00")
    assert world.gib.submits == [PLATE] and world.kgm.submits == [PLATE]


# ---- права и лимиты в диалоге ----


async def test_buttons_of_someone_elses_car_do_nothing(tmp_path):
    world = World(tmp_path)
    other_car = world.max_car(PLATE, OTHER, monitoring=False)
    await world.press(kb.action("chk", other_car.id), user=USER)
    await world.press(kb.action("hist", other_car.id), user=USER, ts=1797000000002)
    await world.press(kb.action("delok", other_car.id), user=USER, ts=1797000000003)
    assert world.kgm.submits == []
    assert world.repo.get_owned_car(other_car.id, max_user_id=OTHER) is not None
    assert all(call["op"] == "answer" and call["message"] is None for call in world.api.calls)


async def test_check_in_progress_guard_is_per_user(tmp_path):
    world = World(tmp_path)
    gate = asyncio.Event()
    real_submit = world.kgm.submit

    async def slow_submit(*, plate, captcha_code):
        await gate.wait()
        return await real_submit(plate=plate, captcha_code=captcha_code)

    world.kgm.submit = slow_submit
    mine = world.max_car(PLATE, USER, monitoring=False)
    theirs = world.max_car(PLATE, OTHER, monitoring=False)
    first = asyncio.create_task(world.service.check_now(mine))
    await asyncio.sleep(0.05)
    assert await world.service.check_now(mine) is CHECK_IN_PROGRESS
    second = asyncio.create_task(world.service.check_now(theirs))
    await asyncio.sleep(0.05)
    gate.set()
    assert (await first) is not CHECK_IN_PROGRESS and (await second) is not CHECK_IN_PROGRESS


async def test_car_limit_per_user(tmp_path):
    world = World(tmp_path)
    for index in range(MAX_CARS_PER_USER):
        world.max_car(f"A{index:03d}AA77", monitoring=False)
    await world.message("B999BB99", mid="m-limit")
    assert "максимум" in world.last_text()
    assert world.repo.count_cars_for_user(USER) == MAX_CARS_PER_USER


async def test_closed_test_limits_how_many_plates_are_under_max_monitoring(tmp_path):
    world = World(tmp_path)
    world.service._monitored_plates_limit = 3
    cars = [world.max_car(plate) for plate in _MAX_PLATES[:3]]
    fourth = world.max_car(_MAX_PLATES[3], monitoring=False)
    with pytest.raises(MonitoredPlatesLimitReached):
        world.service.enable_monitoring(fourth)
    assert not world.service.monitoring_active(USER, _MAX_PLATES[3])

    # Номер, который уже под MAX-мониторингом, места не занимает: второй
    # подписчик и повторное включение — без ограничения.
    world.max_car(_MAX_PLATES[0], OTHER)
    world.service.enable_monitoring(cars[1])
    assert world.service.monitoring_active(OTHER, _MAX_PLATES[0])

    # Кнопки: подписка не создаётся, пользователь видит причину и карточку.
    await world.press(kb.action("on", fourth.id))
    assert "закрытое тестирование" in world.last_text() and _MAX_PLATES[3] in world.last_text()
    await world.press(kb.action("offeron", fourth.id), ts=1797000000002)
    assert any(call["op"] == "send" and "закрытое тестирование" in _plain(call["text"]) for call in world.api.calls)
    assert not world.service.monitoring_active(USER, _MAX_PLATES[3])
    assert world.repo.monitored_plates() == set(_MAX_PLATES[:3])

    # Отключение освобождает место.
    world.service.disable_monitoring(cars[2])
    world.service.enable_monitoring(fourth)
    assert world.repo.monitored_plates() == {*_MAX_PLATES[:2], _MAX_PLATES[3]}


def test_monitored_plates_limit_setting_defaults_to_three():
    name = "MAX_TR_MONITORED_PLATES_LIMIT"
    assert monitored_plates_limit({}) == 3
    assert monitored_plates_limit({name: " 2 "}) == 2
    assert monitored_plates_limit({name: "0"}) == 0
    assert monitored_plates_limit({name: "OFF"}) is None
    assert monitored_plates_limit({name: "three"}) == 3 and monitored_plates_limit({name: "-1"}) == 3


def test_runtime_service_gets_the_monitored_plates_limit(tmp_path, monkeypatch):
    seen = []

    class _Recording(MaxTurkeyService):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("monitored_plates_limit"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(embedded, "MaxTurkeyService", _Recording)
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM", encoding="utf-8")
    config = load_max_bot_config("tr", {
        "MAX_TR_ENABLED": "on", "MAX_TR_BOT_TOKEN": "t", "MAX_TR_WEBHOOK_SECRET": "a" * 32, "MAX_CA_BUNDLE": str(ca),
    })
    db = tmp_path / "users.db"
    runs = TurkeyCheckRunRepository(db)
    runtime = build_runtime_factory(db, None, runs, None, payment_help_url=None, monitored_plates_limit=2)(
        config, FakeApi(),
    )
    runtime.close()
    assert seen == [2]


async def test_enable_from_check_result_offer_keeps_the_result_on_screen(tmp_path):
    world = World(tmp_path)
    car = world.max_car(PLATE, monitoring=False)
    await world.press(kb.action("offeron", car.id))
    assert world.service.monitoring_active(USER, PLATE)
    assert any(call["op"] == "send" and "Мониторинг включён" in _plain(call["text"]) for call in world.api.calls)


async def test_delete_removes_access_to_previous_checks(tmp_path):
    world = World(tmp_path)
    car = world.max_car(PLATE)
    await world.service.check_now(car)
    assert len(world.service.history(USER, PLATE)) == 1
    world.service.delete_car(car)
    world.max_car(PLATE)
    assert world.service.history(USER, PLATE) == []


@pytest.mark.parametrize("payload", ["tr:stats", "tr:search", "tr:link", "tr:import", "ge:cars"])
async def test_manager_and_linking_actions_do_not_exist(tmp_path, payload):
    world = World(tmp_path)
    await world.press(payload)
    assert world.api.calls and world.api.calls[-1]["op"] == "answer" and world.api.calls[-1]["message"] is None


async def test_an_old_direct_avrasya_debt_is_not_shown_and_gives_no_payment_button(tmp_path):
    """Прямая проверка Avrasya выключена: её давний долг не «последние
    известные данные» и не кнопка оплаты под «✅ Задолженностей не
    обнаружено» (тоннель — раздел KGM)."""
    from reader.max_bot.turkey.service import MAX_RUN_OWNER

    world = World(tmp_path)
    car = world.max_car(PLATE, USER, monitoring=False)
    old = _unified(PLATE, _provider("avrasya", "has_debt", "1125"), _provider("kgm", "no_debt"))
    run_id = world.runs.save(old, telegram_user_id=MAX_RUN_OWNER, telegram_chat_id=MAX_RUN_OWNER,
                             initiator="max_manual")
    world.repo.grant_run(USER, run_id, PLATE)

    view = await world.service.check_now(car)

    assert "avrasya" not in view.last_known and not view.has_debt
    reply = world.bot._check_reply(car, view)
    labels = [button.text for row in reply.keyboard for button in row]
    assert kb.PAYMENT_HELP_LABEL not in labels and "1 125" not in reply.text
