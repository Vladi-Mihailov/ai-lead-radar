"""
Очередь мониторинга GİB: не больше 100 запросов GİB за стамбульские сутки,
только плановым проходом; ручные проверки и массовое обновление менеджера
GİB не запрашивают и показывают сохранённый результат с датой. Номера, до
которых не дошла очередь, завтра идут первыми; счётчик и очередь — в БД.
Реальная сеть не используется, время — фиктивное.
"""

import asyncio
import sys
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.turkey_bot.avrasya.models import AvrasyaCaptchaChallenge, AvrasyaSubmitOutcome  # noqa: E402
from reader.turkey_bot.conversation import ConversationController  # noqa: E402
from reader.turkey_bot.conversation_state_repository import TurkeyConversationStateRepository  # noqa: E402
from reader.turkey_bot.debt_refresh_service import TurkeyDebtRefreshService  # noqa: E402
from reader.turkey_bot.gib import daily_queue  # noqa: E402
from reader.turkey_bot.gib.daily_queue import (  # noqa: E402
    DAILY_REQUEST_LIMIT,
    MAX_GIB_RESERVE,
    GibCheckQueue,
    GibDailyBudget,
    GibQueueEntry,
    order_queue,
    quota_day,
)
from reader.turkey_bot.gib.models import CaptchaChallenge  # noqa: E402
from reader.turkey_bot.gib.parser import parse_submit_response  # noqa: E402
from reader.turkey_bot.gib.session import GibTransportError  # noqa: E402
from reader.turkey_bot.kgm.models import KgmCaptchaChallenge, KgmSubmitOutcome  # noqa: E402
from reader.turkey_bot.known_users_repository import TurkeyBotKnownUsersRepository  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import (  # noqa: E402
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.statistics_service import TurkeyStatisticsService  # noqa: E402
from reader.turkey_bot.texts import (  # noqa: E402
    RESULT_FINES_NO_DATA_WARNING,
    RESULT_STATUS_HAS_DEBT,
    RESULT_STATUS_INCOMPLETE,
    RESULT_STATUS_NO_DEBT,
    format_debt_refresh_summary,
    format_history_messages,
)
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import (  # noqa: E402
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository  # noqa: E402

# 29.11.2026 18:00 UTC = 21:00 по Стамбулу — время планового прохода.
_DAY1 = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)
_NO_DEBT_TEXT = "Girdiğiniz plakaya ait borç bulunamadı."
_CAPTCHA_REJECTED_TEXT = "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."


class _Clock:
    def __init__(self, start=_DAY1):
        self.now = start

    def __call__(self):
        return self.now

    def next_day(self, days=1):
        self.now += timedelta(days=days)


class _TickingClock(_Clock):
    """Как настоящие часы во время прохода: каждый вызов — на секунду позже."""

    def __call__(self):
        moment = self.now
        self.now += timedelta(seconds=1)
        return moment


# ---- Суточный счётчик ----

def test_budget_allows_100_requests_and_refuses_the_101st(tmp_path):
    budget = GibDailyBudget(tmp_path / "users.db", clock=_Clock())
    assert DAILY_REQUEST_LIMIT == 100 and budget.daily_limit == 100
    assert all(budget.try_consume() for _ in range(100))
    assert budget.try_consume() is False
    assert budget.used_today() == 100 and budget.remaining_today() == 0


def test_reserve_is_per_istanbul_day_and_stays_inside_the_daily_limit(tmp_path):
    clock = _Clock()
    budget = GibDailyBudget(tmp_path / "users.db", clock=clock)
    assert MAX_GIB_RESERVE == 5
    for _ in range(10):
        budget.try_consume()
    with budget.reserve_for(MAX_GIB_RESERVE):
        assert budget.remaining_today() == 5
        assert [budget.try_consume() for _ in range(3)] == [True] * 3
    assert budget.reserve_used_today() == 3
    # После резерва — снова весь остаток суточного лимита; вне резерва
    # попытки в резерв не засчитываются.
    assert budget.used_today() == 13 and budget.remaining_today() == 87
    budget.try_consume()
    assert budget.reserve_used_today() == 3

    # Повторный проход в те же сутки (рестарт): только остаток резерва.
    restarted = GibDailyBudget(tmp_path / "users.db", clock=clock)
    with restarted.reserve_for(MAX_GIB_RESERVE):
        assert restarted.remaining_today() == 2
        assert [restarted.try_consume() for _ in range(3)] == [True, True, False]
    with restarted.reserve_for(MAX_GIB_RESERVE):
        assert restarted.remaining_today() == 0 and restarted.try_consume() is False
    assert restarted.used_today() == 16 and restarted.reserve_used_today() == 5

    # Новые сутки — снова 5, но не сверх суточного лимита.
    clock.next_day()
    for _ in range(98):
        restarted.try_consume()
    with restarted.reserve_for(MAX_GIB_RESERVE):
        assert restarted.remaining_today() == 2
        assert [restarted.try_consume() for _ in range(3)] == [True, True, False]
    assert restarted.used_today() == DAILY_REQUEST_LIMIT and restarted.try_consume() is False


def test_budget_survives_a_restart(tmp_path):
    clock = _Clock()
    budget = GibDailyBudget(tmp_path / "users.db", clock=clock)
    for _ in range(60):
        budget.try_consume()
    budget.close()

    restarted = GibDailyBudget(tmp_path / "users.db", clock=clock)
    assert restarted.used_today() == 60
    assert sum(restarted.try_consume() for _ in range(100)) == 40


def test_budget_resets_at_istanbul_midnight_not_utc_midnight(tmp_path):
    clock = _Clock(datetime(2026, 11, 29, 20, 59, 59, tzinfo=timezone.utc))  # 23:59:59 Стамбула
    budget = GibDailyBudget(tmp_path / "users.db", daily_limit=3, clock=clock)
    assert [budget.try_consume() for _ in range(4)] == [True, True, True, False]
    clock.now = datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)  # 00:00 Стамбула, 30.11
    assert budget.used_today() == 0
    assert budget.try_consume() is True
    clock.now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)  # всё ещё 30.11 по Стамбулу
    assert budget.used_today() == 1
    assert quota_day(datetime(2026, 11, 29, 20, 59, tzinfo=timezone.utc)) == "2026-11-29"
    assert quota_day(datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)) == "2026-11-30"


def test_parallel_consumers_on_one_database_never_overspend(tmp_path):
    """Два потребителя (как два процесса) на одной БД, 8 потоков: ровно 100."""
    clock = _Clock()
    db = tmp_path / "users.db"
    GibDailyBudget(db, clock=clock).close()
    granted = []
    lock = threading.Lock()

    def worker():
        budget = GibDailyBudget(db, clock=clock)
        mine = sum(budget.try_consume() for _ in range(40))
        budget.close()
        with lock:
            granted.append(mine)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(granted) == 100
    assert GibDailyBudget(db, clock=clock).used_today() == 100


# ---- Порядок очереди ----

def _entry(plate, success=None, attempt=None, day=None, failures=0):
    return GibQueueEntry(
        plate=plate, last_success_at=success, last_attempt_at=attempt, last_attempt_day=day,
        failures_in_row=failures,
    )


def test_new_plates_go_first_then_the_oldest_successful_check():
    entries = [
        _entry("CC", success=_DAY1 - timedelta(days=1)),
        _entry("NEW"),
        _entry("AA", success=_DAY1 - timedelta(days=3)),
        _entry("BB", success=_DAY1 - timedelta(days=2)),
    ]
    assert [e.plate for e in order_queue(entries, today="2026-11-29")] == ["NEW", "AA", "BB", "CC"]


def test_a_plate_already_tried_today_is_not_planned_again():
    entries = [
        _entry("AA", success=_DAY1, attempt=_DAY1, day="2026-11-29"),
        _entry("BB", success=_DAY1 - timedelta(days=1), attempt=_DAY1, day="2026-11-29", failures=1),
        _entry("CC", success=_DAY1 - timedelta(days=1)),
    ]
    assert [e.plate for e in order_queue(entries, today="2026-11-29")] == ["CC"]
    assert [e.plate for e in order_queue(entries, today="2026-11-30")] == ["BB", "CC", "AA"]


def test_one_failure_keeps_priority_repeated_failures_rotate_with_the_rest():
    old = _DAY1 - timedelta(days=5)
    once = _entry("ONCE", success=old, attempt=_DAY1, day="2026-11-29", failures=1)
    twice = _entry("TWICE", success=old, attempt=_DAY1, day="2026-11-29", failures=2)
    fresh = _entry("FRESH", success=_DAY1 - timedelta(hours=1))
    order = [e.plate for e in order_queue([once, twice, fresh], today="2026-11-30")]
    assert order == ["ONCE", "FRESH", "TWICE"]


def test_queue_state_and_order_survive_a_restart(tmp_path):
    db = tmp_path / "users.db"
    history = {"AA": _DAY1 - timedelta(days=2), "BB": _DAY1 - timedelta(days=1), "CC": None}
    queue = GibCheckQueue(db)
    plan = queue.plan(["AA", "BB", "CC"], now=_DAY1, seed_last_success=history.get)
    assert [e.plate for e in plan] == ["CC", "AA", "BB"]
    queue.record_success("CC", at=_DAY1)
    queue.record_failure("AA", at=_DAY1)
    queue.close()

    restarted = GibCheckQueue(db)
    same_day = restarted.plan(["AA", "BB", "CC"], now=_DAY1 + timedelta(hours=1), seed_last_success=history.get)
    assert [e.plate for e in same_day] == ["BB"]
    next_day = restarted.plan(["AA", "BB", "CC"], now=_DAY1 + timedelta(days=1), seed_last_success=history.get)
    assert [e.plate for e in next_day] == ["AA", "BB", "CC"]


def test_history_seeds_only_plates_new_to_the_queue(tmp_path):
    queue = GibCheckQueue(tmp_path / "users.db")
    calls = []

    def seed(plate):
        calls.append(plate)
        return _DAY1 - timedelta(days=1)

    queue.ensure(["AA", "AA", "BB"], seed_last_success=seed)
    queue.record_success("AA", at=_DAY1)
    queue.ensure(["AA", "BB", "CC"], seed_last_success=seed)
    assert calls == ["AA", "BB", "CC"]
    by_plate = {e.plate: e for e in queue.entries(["AA", "BB", "CC"])}
    assert by_plate["AA"].last_success_at == _DAY1


def test_no_car_starves_and_a_failing_car_does_not_take_the_head_every_day(tmp_path):
    """10 машин, бюджет — 4 машины в сутки, одна машина GİB не проверить
    никогда: каждая исправная машина проверяется не реже чем раз в 3 суток,
    проблемная — не каждый день."""
    queue = GibCheckQueue(tmp_path / "users.db")
    plates = [f"P{i:02d}" for i in range(9)] + ["BAD"]
    last_ok = {plate: None for plate in plates}
    max_gap = {plate: 0 for plate in plates}
    bad_attempts = []
    for day in range(30):
        now = _DAY1 + timedelta(days=day)
        plan = queue.plan(plates, now=now, seed_last_success=lambda _plate: None)
        for minute, entry in enumerate(plan[:4]):
            at = now + timedelta(minutes=minute)
            if entry.plate == "BAD":
                queue.record_failure("BAD", at=at)
                bad_attempts.append(day)
            else:
                queue.record_success(entry.plate, at=at)
                if last_ok[entry.plate] is not None:
                    max_gap[entry.plate] = max(max_gap[entry.plate], day - last_ok[entry.plate])
                last_ok[entry.plate] = day
    assert all(last_ok[p] is not None and last_ok[p] >= 27 for p in plates if p != "BAD")
    assert max(max_gap[p] for p in plates if p != "BAD") <= 3
    assert 8 <= len(bad_attempts) <= 16  # по кругу вместе со всеми, а не каждый день


# ---- Проверка: попытки GİB и суточный лимит ----

class _Closeable:
    async def aclose(self):
        pass


class _Gib:
    """GİB по номеру: список ответов submit по очереди (последний
    повторяется); "raise" — ошибка связи."""

    def __init__(self, answers):
        self.answers = {plate: list(items) for plate, items in answers.items()}
        self.submits: list[str] = []
        self.factory_calls = 0
        self.after_submit = {}  # plate -> callable, вызывается после отправки формы

    def factory(self):
        self.factory_calls += 1
        return _Closeable(), _GibProvider(self)


class _GibProvider:
    def __init__(self, gib):
        self._gib = gib

    async def start(self):
        return CaptchaChallenge(image_id="cid-1", image_png=b"PNG")

    async def refresh_captcha(self):
        return CaptchaChallenge(image_id="cid-2", image_png=b"PNG")

    async def submit(self, *, plate, image_id, captcha_code):
        self._gib.submits.append(plate)
        if plate in self._gib.after_submit:
            self._gib.after_submit[plate]()
        answers = self._gib.answers[plate]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if answer == "raise":
            raise GibTransportError("timeout")
        return parse_submit_response(answer)


def _borclar(amount):
    return {"BORCLAR": [{"KK_BORC": amount, "KK_GECIKMEZAMMI": "0.00", "KK_INDIRIM_MIKTARI": "0.00",
                         "KK_TUTANAKNO": "XX00000001"}], "messages": None}


_NO_DEBT = {"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]}
_REJECTED = {"messages": [{"type": "ERROR", "text": _CAPTCHA_REJECTED_TEXT}]}


class _CountingProvider:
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


def _service(gib, *, budget=None, kgm_amount=Decimal(0)):
    avrasya = _CountingProvider(
        AvrasyaCaptchaChallenge(image_png=b"A"),
        AvrasyaSubmitOutcome(kind="no_debt", status_code=404, messages=(), raw_data=None),
    )
    kgm_kind = "has_debt" if kgm_amount else "no_debt"
    kgm = _CountingProvider(
        KgmCaptchaChallenge(image_png=b"K"),
        KgmSubmitOutcome(kind=kgm_kind, kgm_total=kgm_amount, yid_total=Decimal(0), grand_total=kgm_amount),
    )
    service = UnifiedTurkeyCheckService(
        gib.factory, lambda: (_Closeable(), avrasya), lambda: (_Closeable(), kgm),
        captcha_resolver=_FixedCaptcha(), gib_daily_budget=budget,
    )
    return service, avrasya, kgm


_PLATE = "ZZ9999TST"


async def test_a_failed_request_still_uses_the_quota(tmp_path):
    budget = GibDailyBudget(tmp_path / "users.db", clock=_Clock())
    gib = _Gib({_PLATE: ["raise"]})
    service, _, _ = _service(gib, budget=budget)
    result = await service.check(_PLATE, max_attempts=5, mode="scheduled")
    assert result.provider_result("gib").error_type == "transport_error"
    assert budget.used_today() == 1


async def test_every_captcha_retry_is_a_request_and_the_101st_is_never_sent(tmp_path):
    budget = GibDailyBudget(tmp_path / "users.db", clock=_Clock())
    for _ in range(97):
        budget.try_consume()
    gib = _Gib({_PLATE: [_REJECTED]})
    service, avrasya, kgm = _service(gib, budget=budget)

    result = await service.check(_PLATE, max_attempts=25, mode="scheduled")

    assert gib.submits == [_PLATE] * 3  # 98-й, 99-й, 100-й; 101-й не отправлен
    gib_result = result.provider_result("gib")
    assert gib_result.status == ProviderStatus.ERROR and gib_result.error_type == "daily_quota"
    assert budget.used_today() == 100
    assert avrasya.submits == [_PLATE] and kgm.submits == [_PLATE]  # Avrasya и KGM как обычно


async def test_gib_max_attempts_caps_only_gib(tmp_path):
    budget = GibDailyBudget(tmp_path / "users.db", clock=_Clock())
    gib = _Gib({_PLATE: [_REJECTED]})
    service, _, _ = _service(gib, budget=budget)
    result = await service.check(_PLATE, max_attempts=25, mode="scheduled", gib_max_attempts=5)
    assert len(gib.submits) == 5 and budget.used_today() == 5
    assert result.provider_result("gib").error_type == "captcha_rejected"


@pytest.mark.parametrize("mode", ["manual", "scheduled_retry"])
async def test_with_a_budget_gib_is_never_requested_outside_the_scheduled_pass(tmp_path, mode):
    budget = GibDailyBudget(tmp_path / "users.db", clock=_Clock())
    gib = _Gib({_PLATE: [_NO_DEBT]})
    service, avrasya, kgm = _service(gib, budget=budget)
    result = await service.check(_PLATE, max_attempts=35, mode=mode)
    assert gib.factory_calls == 0 and gib.submits == [] and budget.used_today() == 0
    gib_result = result.provider_result("gib")
    assert gib_result.status == ProviderStatus.ERROR and gib_result.error_type == "not_requested"
    assert avrasya.submits == [_PLATE] and kgm.submits == [_PLATE]


# ---- Плановый проход на настоящих репозиториях ----

class _Notifier:
    def __init__(self):
        self.sent = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


class _Fixture:
    def __init__(self, tmp_path, answers, *, limit=DAILY_REQUEST_LIMIT, kgm_amount=Decimal(0)):
        self.db = tmp_path / "users.db"
        self.clock = _TickingClock()
        self.gib = _Gib(answers)
        self.limit = limit
        self.kgm_amount = kgm_amount
        self.notifier = _Notifier()
        self.runs = TurkeyCheckRunRepository(self.db)
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(self.db)
        self.restart()

    def restart(self):
        """Новый процесс: новые объекты бюджета, очереди и сервисов на той же БД."""
        self.budget = GibDailyBudget(self.db, daily_limit=self.limit, clock=self.clock)
        self.queue = GibCheckQueue(self.db)
        self.service, self.avrasya, self.kgm = _service(self.gib, budget=self.budget, kgm_amount=self.kgm_amount)
        self.monitoring = TurkeyMonitoringService(
            self.service, self.runs, self.subscriptions, self.notifier,
            gib_queue=self.queue, gib_budget=self.budget, clock=self.clock,
        )

    def subscribe(self, user_id, plate):
        self.subscriptions.enable(telegram_user_id=user_id, telegram_chat_id=user_id, plate=plate)

    def seed_gib(self, user_id, plate, amount, at):
        """Сохранённая плановая проверка с долгом GİB (база сравнения подписчика)."""
        gib = ProviderCheckResult(
            provider="gib", status=ProviderStatus.HAS_DEBT, debt_count=1, principal_amount=amount,
            penalty_amount=Decimal(0), total_amount=amount, items=(), error_type=None, checked_at=at,
        )
        others = tuple(
            ProviderCheckResult(
                provider=name, status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=Decimal(0),
                penalty_amount=Decimal(0), total_amount=Decimal(0), items=(), error_type=None, checked_at=at,
            )
            for name in ("avrasya", "kgm")
        )
        self.runs.save(
            UnifiedCheckResult(plate=plate, started_at=at, finished_at=at, overall_status=OverallStatus.HAS_DEBT,
                               total_amount=amount, providers=(gib, *others)),
            telegram_user_id=user_id, telegram_chat_id=user_id, initiator="monitoring_21:00",
        )

    async def run_day(self):
        await self.monitoring.run_scheduled_batch("21:00")

    def next_day(self):
        self.clock.next_day()
        self.gib.submits.clear()
        self.avrasya.submits.clear()
        self.kgm.submits.clear()


_PLATES = ["AA0001TST", "BB0002TST", "CC0003TST", "DD0004TST", "EE0005TST"]


async def test_batch_stops_at_the_limit_and_carries_the_rest_over_to_the_next_day(tmp_path):
    fx = _Fixture(tmp_path, {plate: [_borclar("3000.00")] for plate in _PLATES}, limit=3)
    for index, plate in enumerate(_PLATES):
        fx.subscribe(100 + index, plate)
        # Последняя успешная проверка: AA — самая давняя, EE — самая свежая.
        fx.seed_gib(100 + index, plate, Decimal("3000.00"), _DAY1 - timedelta(days=10 - index))

    await fx.run_day()

    assert fx.gib.submits == _PLATES[:3]  # 3 запроса — остановка, 4-й не отправлен
    assert fx.budget.used_today() == 3
    assert fx.avrasya.submits == _PLATES and fx.kgm.submits == _PLATES  # Avrasya и KGM — у всех
    assert fx.notifier.sent == []
    for index, plate in enumerate(_PLATES[3:], start=3):
        # Без запроса GİB: строки GİB в проверке нет, долг и база сравнения прежние.
        assert fx.runs.get_latest_for_owner(plate=plate, telegram_user_id=100 + index).provider_result("gib") is None
        _attempt, success = fx.runs.get_latest_provider_results_for_plate(plate, "gib")
        assert success.result.total_amount == Decimal("3000.00")
        baseline = fx.runs.get_last_successful_provider_result_for_subscriber(plate, "gib", telegram_user_id=100 + index)
        assert baseline.total_amount == Decimal("3000.00")
    assert not fx.monitoring.has_due_retries(_DAY1 + timedelta(days=365))

    fx.next_day()
    await fx.run_day()
    assert fx.gib.submits == ["DD0004TST", "EE0005TST", "AA0001TST"]  # сначала не проверенные вчера

    fx.next_day()
    await fx.run_day()
    assert fx.gib.submits == ["BB0002TST", "CC0003TST", "DD0004TST"]


async def test_queue_and_counter_survive_a_restart_mid_day(tmp_path):
    fx = _Fixture(tmp_path, {plate: [_NO_DEBT] for plate in _PLATES[:4]}, limit=2)
    for index, plate in enumerate(_PLATES[:4]):
        fx.subscribe(100 + index, plate)
    await fx.run_day()
    assert fx.gib.submits == _PLATES[:2]

    fx.restart()
    for subscription in fx.subscriptions.list_due(now=_DAY1 + timedelta(days=2)):
        fx.subscriptions.mark_checked(subscription.id, checked_at=_DAY1, next_check_at=_DAY1)
    fx.gib.submits.clear()
    await fx.run_day()  # тот же день после рестарта: лимит уже израсходован
    assert fx.gib.submits == []
    assert fx.budget.used_today() == 2

    fx.next_day()
    await fx.run_day()
    assert fx.gib.submits == _PLATES[2:4]


async def test_a_restart_does_not_recheck_plates_already_tried_today(tmp_path):
    fx = _Fixture(tmp_path, {_PLATES[0]: [_NO_DEBT], _PLATES[1]: [_REJECTED]}, limit=50)
    fx.subscribe(101, _PLATES[0])
    fx.subscribe(102, _PLATES[1])
    await fx.run_day()
    assert fx.gib.submits == [_PLATES[0]] + [_PLATES[1]] * 5

    fx.restart()
    for subscription in fx.subscriptions.list_due(now=_DAY1 + timedelta(days=2)):
        fx.subscriptions.mark_checked(subscription.id, checked_at=_DAY1, next_check_at=_DAY1)
    fx.gib.submits.clear()
    await fx.run_day()  # те же сутки, лимит ещё есть — но обе машины сегодня уже пробовали
    assert fx.gib.submits == []
    assert fx.avrasya.submits[-2:] == [_PLATES[0], _PLATES[1]]  # Avrasya и KGM — как обычно


async def test_a_pass_running_past_istanbul_midnight_stops_gib_and_leaves_the_next_budget(tmp_path):
    """Review: проход, затянувшийся за 00:00 по Стамбулу, не продолжает GİB на
    бюджет следующих суток — оставшиеся номера ждут следующего прохода."""
    fx = _Fixture(tmp_path, {plate: [_NO_DEBT] for plate in _PLATES[:4]}, limit=10)
    for index, plate in enumerate(_PLATES[:4]):
        fx.subscribe(100 + index, plate)

    def midnight():
        fx.clock.now = datetime(2026, 11, 29, 21, 0, 30, tzinfo=timezone.utc)  # 00:00:30 Стамбула, 30.11

    fx.gib.after_submit[_PLATES[1]] = midnight
    await fx.run_day()
    assert fx.gib.submits == _PLATES[:2]
    assert fx.avrasya.submits == _PLATES[:4] and fx.kgm.submits == _PLATES[:4]
    assert fx.budget.used_today() == 0  # бюджет 30.11 не тронут

    fx.gib.after_submit.clear()
    fx.clock.now = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)  # плановый проход 30.11
    fx.gib.submits.clear()
    await fx.run_day()
    assert fx.gib.submits == [_PLATES[2], _PLATES[3], _PLATES[0], _PLATES[1]]
    assert fx.budget.used_today() == 4


async def test_a_failed_save_of_the_first_subscription_does_not_lose_the_gib_result(tmp_path):
    """Review: сбой сохранения первой подписки номера — запрос GİB не
    теряется: исход записан в очередь, вторая подписка получает результат."""
    plate = _PLATES[0]
    fx = _Fixture(tmp_path, {plate: [_borclar("3800.00")]})
    fx.subscribe(101, plate)
    fx.subscribe(102, plate)
    fx.seed_gib(101, plate, Decimal("3000.00"), _DAY1 - timedelta(days=1))
    fx.seed_gib(102, plate, Decimal("3000.00"), _DAY1 - timedelta(days=1))
    original_save = fx.runs.save
    calls = []

    def flaky_save(result, **kwargs):
        calls.append(kwargs["telegram_user_id"])
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return original_save(result, **kwargs)

    fx.runs.save = flaky_save
    await fx.run_day()

    assert fx.gib.submits == [plate] and fx.budget.used_today() == 1
    (entry,) = fx.queue.entries([plate])
    assert entry.failures_in_row == 0 and entry.last_attempt_day == "2026-11-29"
    run = fx.runs.get_latest_for_owner(plate=plate, telegram_user_id=102)
    assert run.provider_result("gib").total_amount == Decimal("3800.00")
    assert [chat for chat, _text in fx.notifier.sent] == [102]


async def test_a_queue_planning_failure_still_checks_avrasya_and_kgm_for_everyone(tmp_path):
    fx = _Fixture(tmp_path, {plate: [_NO_DEBT] for plate in _PLATES[:3]})
    for index, plate in enumerate(_PLATES[:3]):
        fx.subscribe(100 + index, plate)

    def broken_plan(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    fx.queue.plan = broken_plan
    await fx.run_day()
    assert fx.gib.submits == [] and fx.budget.used_today() == 0
    assert sorted(fx.avrasya.submits) == _PLATES[:3] and sorted(fx.kgm.submits) == _PLATES[:3]


async def test_one_gib_request_per_plate_and_one_notification_per_subscriber(tmp_path):
    plate = _PLATES[0]
    fx = _Fixture(tmp_path, {plate: [_NO_DEBT]})
    fx.subscribe(101, plate)
    fx.subscribe(102, plate)
    fx.seed_gib(101, plate, Decimal("3000.00"), _DAY1 - timedelta(days=1))
    fx.seed_gib(102, plate, Decimal("3000.00"), _DAY1 - timedelta(days=1))

    await fx.run_day()

    assert fx.gib.submits == [plate]  # один номер — один запрос GİB
    assert fx.budget.used_today() == 1
    assert sorted(chat for chat, _text in fx.notifier.sent) == [101, 102]  # погашение — каждому один раз
    for user_id in (101, 102):
        run = fx.runs.get_latest_for_owner(plate=plate, telegram_user_id=user_id)
        assert run.provider_result("gib").status == ProviderStatus.NO_DEBT

    fx.notifier.sent.clear()
    fx.next_day()
    await fx.run_day()
    assert fx.notifier.sent == []  # без дублей на следующий день


async def test_a_failed_gib_check_is_not_retried_today_and_goes_first_tomorrow(tmp_path):
    fx = _Fixture(tmp_path, {_PLATES[0]: [_REJECTED], _PLATES[1]: [_borclar("3000.00")],
                             _PLATES[2]: [_borclar("3000.00")]}, limit=7)
    # Самая давняя успешная проверка — у BB, проблемная AA — вторая.
    seeded = {_PLATES[0]: 4, _PLATES[1]: 5, _PLATES[2]: 3}
    for index, plate in enumerate(_PLATES[:3]):
        fx.subscribe(100 + index, plate)
        fx.seed_gib(100 + index, plate, Decimal("3000.00"), _DAY1 - timedelta(days=seeded[plate]))

    await fx.run_day()

    assert fx.gib.submits == [_PLATES[1]] + [_PLATES[0]] * 5 + [_PLATES[2]]  # 5 попыток на машину, не 25
    assert not fx.monitoring.has_due_retries(_DAY1 + timedelta(days=365))  # GİB не в +5-минутном повторе
    assert fx.notifier.sent == []
    (entry,) = fx.queue.entries([_PLATES[0]])
    assert entry.failures_in_row == 1 and entry.last_success_at == _DAY1 - timedelta(days=4)

    fx.next_day()
    await fx.run_day()
    assert fx.gib.submits[0] == _PLATES[0]  # ошибка — не успешная проверка: завтра первой


async def test_a_new_car_joins_the_queue_without_an_immediate_request_and_goes_first(tmp_path):
    fx = _Fixture(tmp_path, {plate: [_NO_DEBT] for plate in _PLATES[:3]}, limit=1)
    fx.subscribe(101, _PLATES[0])
    fx.seed_gib(101, _PLATES[0], Decimal("3000.00"), _DAY1 - timedelta(days=30))
    fx.subscribe(102, _PLATES[1])  # новая машина: истории GİB нет
    assert fx.gib.submits == [] and fx.budget.used_today() == 0

    await fx.run_day()
    assert fx.gib.submits == [_PLATES[1]]


async def test_budget_exhausted_mid_car_keeps_its_place(tmp_path):
    fx = _Fixture(tmp_path, {_PLATES[0]: [_REJECTED, _REJECTED, _NO_DEBT], _PLATES[1]: [_NO_DEBT]}, limit=2)
    fx.subscribe(101, _PLATES[0])
    fx.subscribe(102, _PLATES[1])
    fx.seed_gib(101, _PLATES[0], Decimal("3000.00"), _DAY1 - timedelta(days=3))
    fx.seed_gib(102, _PLATES[1], Decimal("3000.00"), _DAY1 - timedelta(days=2))

    await fx.run_day()
    assert fx.gib.submits == [_PLATES[0], _PLATES[0]]
    _attempt, success = fx.runs.get_latest_provider_results_for_plate(_PLATES[0], "gib")
    assert success.result.total_amount == Decimal("3000.00") and fx.notifier.sent == []
    (entry,) = fx.queue.entries([_PLATES[0]])
    assert entry.failures_in_row == 0 and entry.last_attempt_day is None  # не ошибка машины

    fx.next_day()
    await fx.run_day()
    assert fx.gib.submits[0] == _PLATES[0]  # место в очереди сохранилось


# ---- Ручная проверка и массовое обновление: GİB не запрашивается ----

class _Repos:
    def __init__(self, tmp_path):
        db = tmp_path / "users.db"
        self.db = db
        self.states = TurkeyConversationStateRepository(db)
        self.garage = TurkeyUserCarsRepository(db)
        self.runs = TurkeyCheckRunRepository(db)
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(db)
        self.known = TurkeyBotKnownUsersRepository(db)
        self.statistics = TurkeyStatisticsService(self.known, self.runs, self.subscriptions)


def _seed_gib_run(runs, plate, user_id, *, status, amount, at, initiator="monitoring_21:00"):
    gib = ProviderCheckResult(
        provider="gib", status=status, debt_count=1 if status == ProviderStatus.HAS_DEBT else 0,
        principal_amount=amount, penalty_amount=Decimal(0), total_amount=amount,
        items=(), error_type=None, checked_at=at,
    )
    runs.save(
        UnifiedCheckResult(plate=plate, started_at=at, finished_at=at,
                           overall_status=OverallStatus(status.value), total_amount=amount, providers=(gib,)),
        telegram_user_id=user_id, telegram_chat_id=user_id, initiator=initiator,
    )


def _controller(repos, service):
    return ConversationController(
        repos.states, repos.garage, repos.runs, repos.subscriptions, repos.statistics, service,
        gib_scheduled_only=True,
    )


async def test_manual_check_does_not_contact_gib_and_shows_the_saved_result_with_its_date(tmp_path):
    repos = _Repos(tmp_path)
    budget = GibDailyBudget(repos.db, clock=_Clock())
    gib = _Gib({_PLATE: [_NO_DEBT]})
    service, avrasya, kgm = _service(gib, budget=budget, kgm_amount=Decimal("150.00"))
    car = repos.garage.add_car(telegram_user_id=7, car_number=_PLATE)
    # 28.11.2026 18:07 UTC = 21:07 по Стамбулу.
    _seed_gib_run(repos.runs, _PLATE, 7, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=datetime(2026, 11, 28, 18, 7, tzinfo=timezone.utc))

    reply = await _controller(repos, service).handle_car_action("check", car.id, chat_id=7, telegram_user_id=7)

    assert gib.factory_calls == 0 and gib.submits == [] and budget.used_today() == 0
    assert avrasya.submits == [_PLATE] and kgm.submits == [_PLATE]
    lines = reply.text.split("\n")
    # Сохранённые штрафы — с моментом той проверки и входят в итог.
    assert lines[2] == RESULT_STATUS_HAS_DEBT
    assert lines[4:7] == [
        "👮 Штрафы ГИБДД Турции — 3 000 ₺ · данные на 28.11 21:07",
        "🚇 Евразийский тоннель — 0 ₺",
        "🛣 Платные дороги и мосты — 150 ₺",
    ]
    assert "💰 Итого к оплате — 3 150 ₺" in lines
    details = await _controller(repos, service).handle_result_action(
        "details", car.id, reply.result_screen.run_id, chat_id=7, telegram_user_id=7,
    )
    assert (
        "ℹ️ В этой проверке штрафы не запрашивались: показан результат последней проверки штрафов — "
        "28.11.2026 21:07. Мониторинг выключен — штрафы больше не обновляются. Включите мониторинг автомобиля."
    ) in details.text.split("\n")
    assert gib.factory_calls == 0 and budget.used_today() == 0  # «Подробнее» GİB тоже не запрашивает
    assert reply.cta_buttons  # долг GİB по сохранённым данным — кнопки оплаты
    saved_run = repos.runs.get_latest_for_owner(plate=_PLATE, telegram_user_id=7)
    assert saved_run.provider_result("gib") is None  # ручная проверка не пишет результат GİB


async def test_manual_check_without_saved_gib_says_so_honestly(tmp_path):
    repos = _Repos(tmp_path)
    budget = GibDailyBudget(repos.db, clock=_Clock())
    gib = _Gib({_PLATE: [_NO_DEBT]})
    service, _, _ = _service(gib, budget=budget)
    car = repos.garage.add_car(telegram_user_id=7, car_number=_PLATE)

    reply = await _controller(repos, service).handle_car_action("check", car.id, chat_id=7, telegram_user_id=7)

    assert gib.factory_calls == 0
    lines = reply.text.split("\n")
    # Нет данных о штрафах — не «долга нет» и не 0 ₺: итог не определён.
    assert lines[2] == RESULT_STATUS_INCOMPLETE
    assert lines[4] == "👮 Штрафы ГИБДД Турции — нет данных · нужен мониторинг"
    assert lines[-4:-2] == ["💰 Итого к оплате — не определено", RESULT_FINES_NO_DATA_WARNING]
    assert RESULT_STATUS_NO_DEBT not in lines and "💰 Итого к оплате — 0 ₺" not in lines
    details = await _controller(repos, service).handle_result_action(
        "details", car.id, reply.result_screen.run_id, chat_id=7, telegram_user_id=7,
    )
    assert "Мониторинг этого автомобиля выключен, поэтому данных о штрафах нет." in details.text


async def test_mass_refresh_uses_no_gib_quota_and_keeps_known_gib_debts(tmp_path):
    repos = _Repos(tmp_path)
    budget = GibDailyBudget(repos.db, clock=_Clock())
    gib = _Gib({_PLATE: [_NO_DEBT]})
    service, avrasya, kgm = _service(gib, budget=budget)
    repos.garage.add_car(telegram_user_id=7, car_number=_PLATE)
    _seed_gib_run(repos.runs, _PLATE, 7, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_DAY1 - timedelta(days=1))
    refresh = TurkeyDebtRefreshService(
        repos.garage, repos.runs, service, repos.statistics, sleep=lambda _s: asyncio.sleep(0),
        gib_scheduled_only=True,
    )

    outcome = await refresh.refresh()

    assert gib.factory_calls == 0 and budget.used_today() == 0
    assert avrasya.submits == [_PLATE] and kgm.submits == [_PLATE]
    rows = refresh.list_candidates()
    assert [row.total_amount for row in rows] == [Decimal("3000.00")]  # долг GİB не обнулён
    saved_run = repos.runs.get_latest_for_owner(plate=_PLATE, telegram_user_id=7)
    assert saved_run.provider_result("gib") is None and outcome.successful_plates == 1
    assert "GİB не запрашивался" in format_debt_refresh_summary(outcome)


def test_history_marks_checks_without_gib():
    at = _DAY1
    kgm = ProviderCheckResult(
        provider="kgm", status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=Decimal(0),
        penalty_amount=Decimal(0), total_amount=Decimal(0), items=(), error_type=None, checked_at=at,
    )
    run = UnifiedCheckResult(plate=_PLATE, started_at=at, finished_at=at, overall_status=OverallStatus.NO_DEBT,
                             total_amount=Decimal(0), providers=(kgm,))
    text = format_history_messages(_PLATE, [run])[0]
    assert text.split("\n")[-1] == "29.11 21:00 — ✅ задолженностей нет · штрафы не проверялись"


# ---- Тестовый клон и разработческие скрипты не обращаются к GİB ----

async def test_test_clone_gib_factory_never_opens_a_network_client():
    from reader.turkey_bot_test.unified import check_service as clone

    client, provider = clone.default_gib_check_factory()
    with pytest.raises(clone.GibTransportError):
        await provider.start()
    await client.aclose()


@pytest.mark.parametrize("module_name, call", [
    ("reader.turkey_bot.gib.manual_test", lambda m: m._run("ZZ9999TST")),
    ("reader.turkey_bot_test.gib.manual_test", lambda m: m._run("ZZ9999TST")),
    ("reader.turkey_bot_test.captcha_ocr_diagnostic", lambda m: m._run()),
    ("reader.turkey_bot_test.collect_ocr_samples", lambda m: m._run()),
    ("reader.turkey_bot_test.test_captcha_solver", lambda m: m.test_captcha_solver()),
])
async def test_developer_scripts_refuse_before_any_request(module_name, call, monkeypatch):
    import importlib

    import httpx

    module = importlib.import_module(module_name)

    def no_network(*_args, **_kwargs):
        raise AssertionError("сетевой клиент создан")

    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    with pytest.raises(SystemExit) as raised:
        await call(module)
    assert raised.value.code == 2


def test_main_wires_one_budget_queue_and_scheduled_only_gib():
    source = (PROJECT_ROOT / "reader" / "turkey_bot" / "main.py").read_text(encoding="utf-8")
    assert "gib_daily_budget = GibDailyBudget(db_path)" in source
    assert "gib_daily_budget=gib_daily_budget" in source
    assert "gib_queue=gib_check_queue, gib_budget=gib_daily_budget" in source
    assert source.count("gib_scheduled_only=True") == 2  # «🔎 Проверить сейчас» и «🔄 Проверить авто…»
    assert daily_queue.SCHEDULED_MAX_ATTEMPTS_PER_CAR == 5


# ---- Привязанный клиент ----

class _ProvidersAwareCheck:
    """Сценарная проверка, которая честно не возвращает провайдеров, которых
    не просили (как настоящий check(providers=...))."""

    def __init__(self, inner):
        self.inner = inner
        self.providers = []

    async def check(self, plate, **kwargs):
        from dataclasses import replace

        from reader.turkey_bot.unified.models import derive_overall_status, total_amount_for

        result = await self.inner.check(plate, **kwargs)
        wanted = kwargs.get("providers")
        self.providers.append(wanted)
        if wanted is None:
            return result
        kept = tuple(p for p in result.providers if p.provider in wanted)
        return replace(result, providers=kept, overall_status=derive_overall_status(kept),
                       total_amount=total_amount_for(kept))


async def test_linked_client_gets_nothing_while_gib_waits_and_gets_a_real_change_later(tmp_path):
    from reader.turkey_bot.client_links import TurkeyLinkedClientNotifier
    from tests.test_turkey_client_linking import _CLIENT, _MANAGER
    from tests.test_turkey_client_linking import _Fixture as _LinkFixture
    from tests.test_turkey_client_linking import _PLATE as _LINK_PLATE
    from tests.test_turkey_client_linking import _T0 as _LINK_T0
    from tests.test_turkey_gib_rate_limit import _linked_result

    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()
        fx.runs.save(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3000.00"), _LINK_T0 - timedelta(hours=12)),
                     telegram_user_id=_MANAGER, telegram_chat_id=_MANAGER, initiator="monitoring_21:00")
        await fx.link_client(car)
        fx.notifier.sent.clear()

        clock = _TickingClock(_LINK_T0)
        budget = GibDailyBudget(fx.db, daily_limit=1, clock=clock)
        assert budget.try_consume()  # лимит этих суток уже израсходован
        check = _ProvidersAwareCheck(fx.check)
        monitoring = TurkeyMonitoringService(
            check, fx.runs, fx.subscriptions, fx.notifier,
            linked_clients=TurkeyLinkedClientNotifier(fx.links, fx.runs, fx.subscriptions),
            gib_queue=GibCheckQueue(fx.db), gib_budget=budget, clock=clock,
        )

        # Ответ GİB "оплачено" был бы ложным — но GİB сегодня и не запрашивается.
        fx.check.results.append(_linked_result(ProviderStatus.NO_DEBT, Decimal(0), _LINK_T0))
        await monitoring.run_scheduled_batch("21:00")
        assert check.providers == [("avrasya", "kgm")]
        assert fx.notifier.sent == []
        _, last_success = fx.runs.get_latest_provider_results_for_plate(_LINK_PLATE, "gib")
        assert last_success.result.total_amount == Decimal("3000.00")

        clock.next_day()
        fx.check.results.append(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3800.00"), clock.now))
        await monitoring.run_scheduled_batch("21:00")
        assert check.providers[-1] is None  # на следующие сутки GİB запрошен
        assert sorted(chat for chat, _ in fx.notifier.sent) == [_CLIENT, _MANAGER]
    finally:
        fx.close()
