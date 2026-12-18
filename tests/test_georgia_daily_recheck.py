"""Ежедневная вечерняя перепроверка (reader/public_bot/daily_recheck.py):
окно 23:00–23:45 Asia/Tbilisi, последовательные пачки с паузами, остановка
на 403/429/открытом circuit breaker/ошибках подряд, перенос по окончанию
окна, продолжение после рестарта, защита от второго запуска того же дня,
общий BatchCheckGate с ручным "🔄 Проверить авто", отсутствие повторных
уведомлений об известных штрафах и ⚪ после двух вечерних проходов.
Часы и паузы — фейковые; номера синтетические."""

import asyncio
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.fines.batch_gate import BatchCheckGate
from reader.fines.check_service import FineCheckService
from reader.fines.detected_fine_repository import DetectedFineRepository
from reader.fines.models import ParsedFineRecord
from reader.fines.payment_status import PRESENCE_GONE, PRESENCE_MISSING, FineStatusRepository, FineStatusTracker
from reader.fines.provider import (
    FineProvider,
    FineProviderError,
    PoliceGeBlockedError,
    PoliceGeUnavailableError,
    ProviderSearchResult,
)
from reader.fines.task_repository import FineMonitoringTaskRepository
from reader.public_bot import daily_recheck as daily_recheck_module
from reader.public_bot.daily_recheck import (
    ITEM_OK,
    RUN_COMPLETED,
    RUN_POSTPONED,
    RUN_RUNNING,
    RUN_STOPPED,
    STOP_INTERRUPTED,
    DailyRecheckRepository,
    DailyRecheckService,
)
from reader.public_bot.debt_refresh_service import DebtRefreshService, RefreshAlreadyInProgressError
from reader.public_bot.subscription_repository import FineSubscriptionRepository
from reader.public_bot.unwatched_plates import UnwatchedMaxPlateFilter

_TBILISI = ZoneInfo("Asia/Tbilisi")
# 23:00:30 по Тбилиси (UTC+4)
_START = datetime(2026, 11, 18, 19, 0, 30, tzinfo=timezone.utc)


class _Clock:
    def __init__(self, now: datetime):
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def naive(self) -> datetime:
        return self.now.astimezone(timezone.utc).replace(tzinfo=None)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


async def _instant(_seconds: float) -> None:
    pass


def _record(car: str, protocol_no: str, amount: float = 50.0) -> ParsedFineRecord:
    return ParsedFineRecord(
        car_number=car, external_fine_id=protocol_no, penalty_date=date(2026, 11, 1), due_date=date(2026, 12, 31),
        delivered_status="Не вручено", fingerprint=f"fp-{car}-{protocol_no}", raw_data={"protocolNo": protocol_no},
        amount=amount,
    )


class _Provider(FineProvider):
    def __init__(self):
        self.records: dict[str, list[ParsedFineRecord]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, bool]] = []

    async def search_by_plate(self, plate):
        return (await self.search_by_plate_detailed(plate)).records

    async def search_by_plate_detailed(self, plate, *, refresh_page=False):
        self.calls.append((plate, refresh_page))
        if plate in self.errors:
            raise self.errors[plate]
        records = list(self.records.get(plate, []))
        return ProviderSearchResult(records=records, reported_count=len(records))


class _Fixture:
    def __init__(self, tmp_path, *, start=_START, **service_kwargs):
        self.db_path = tmp_path / "users.db"
        self.clock = _Clock(start)
        self.tasks = FineMonitoringTaskRepository(self.db_path)
        # В production и время успешной проверки задачи, и позиции прохода
        # пишутся по одним (реальным) часам; здесь позиции идут по
        # фейковым, поэтому и задачи тоже — иначе порядок очереди зависел
        # бы от сегодняшней даты.
        record_successful_check = self.tasks.record_successful_check

        def record_with_fake_clock(task_id, **kwargs):
            record_successful_check(task_id, **kwargs)
            self.tasks._conn.execute(
                "UPDATE fine_monitoring_tasks SET last_successful_checked_at = ? WHERE id = ?",
                (self.clock.naive().strftime("%Y-%m-%d %H:%M:%S"), task_id),
            )
            self.tasks._conn.commit()

        self.tasks.record_successful_check = record_with_fake_clock
        self.fines = DetectedFineRepository(self.db_path)
        self.status_repository = FineStatusRepository(self.db_path)
        self.tracker = FineStatusTracker(
            self.status_repository, disappearance_min_gap=timedelta(hours=12), clock=self.clock.naive,
        )
        self.provider = _Provider()
        self.provider_calls_per_plate = {}
        self.check_service = FineCheckService(
            self.provider, self.tasks, self.fines, sleep=_instant, status_tracker=self.tracker,
            dedupe_known_receipts=True,
        )
        self.gate = BatchCheckGate()
        self.repository = DailyRecheckRepository(self.db_path)
        self.service_kwargs = service_kwargs
        self.service = self.make_service()

    def make_service(self, repository=None) -> DailyRecheckService:
        kwargs = dict(
            gate=self.gate, tz=_TBILISI, start_time=time(23, 0), cutoff_time=time(23, 45),
            inter_car_delay_seconds=8, batch_size=2, batch_pause_seconds=60, max_plates=50,
            max_consecutive_errors=2, busy_wait_seconds=30, sleep=self.clock.sleep, clock=self.clock,
        )
        kwargs.update(self.service_kwargs)
        return DailyRecheckService(
            repository or self.repository, self.tasks, self.check_service, self.tracker, **kwargs,
        )

    def car_with_fines(self, car: str, *protocols: str, checked_at: str | None = None, status: str = "active"):
        """Задача номера с известными штрафами на последней проверке."""
        task = self.tasks.create(
            car_number=car, label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
            telegram_chat_id=-1, created_by_user_id=1,
        )
        records = [_record(car, p) for p in protocols]
        self.provider.records[car] = records
        for record in records:
            fine = self.fines.create(
                monitoring_task_id=task.id, car_number=car, external_fine_id=record.external_fine_id,
                fingerprint=record.fingerprint, penalty_date=None, due_date=None, delivered_status=None,
                raw_data="{}", amount=record.amount,
            )
            self.fines.mark_notification_sent(fine.id)
        self.tasks.record_successful_check(task.id, total_amount=sum(r.amount for r in records))
        if checked_at is not None:
            self.tasks._conn.execute(
                "UPDATE fine_monitoring_tasks SET last_successful_checked_at = ? WHERE id = ?", (checked_at, task.id),
            )
            self.tasks._conn.commit()
        if status != "active":
            self.tasks._conn.execute("UPDATE fine_monitoring_tasks SET status = ? WHERE id = ?", (status, task.id))
            self.tasks._conn.commit()
        self.tracker.seed_from_detected_fines()
        return task

    def close(self):
        self.repository.close()
        self.status_repository.close()
        self.fines.close()
        self.tasks.close()


@pytest.fixture()
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


def _plates_checked(provider):
    return [plate for plate, _ in provider.calls]


async def test_outside_window_does_nothing(tmp_path):
    fixture = _Fixture(tmp_path, start=datetime(2026, 11, 18, 18, 30, tzinfo=timezone.utc))  # 22:30 Тбилиси
    fixture.car_with_fines("AA111BB", "GE1")

    assert await fixture.service.tick() is None
    assert fixture.repository.latest_run() is None
    assert fixture.provider.calls == []
    fixture.close()


async def test_full_pass_is_sequential_paced_and_completes(fx):
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD", "DD444EE", "EE555FF"]):
        fx.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")

    run = await fx.service.tick()

    assert run.status == RUN_COMPLETED and (run.total, run.checked, run.failed) == (5, 5, 0)
    # самые давно проверенные — первыми
    assert _plates_checked(fx.provider) == ["AA111BB", "BB222CC", "CC333DD", "DD444EE", "EE555FF"]
    # страница police.ge перечитывается только в первом запросе прохода
    assert [flag for _, flag in fx.provider.calls] == [True, False, False, False, False]
    # пачки по 2: пауза 8 с внутри пачки, 60 с между пачками
    assert fx.clock.sleeps == [8, 60, 8, 60]


async def test_second_tick_same_day_does_not_start_again(fx):
    fx.car_with_fines("AA111BB", "GE1")
    await fx.service.tick()
    calls = len(fx.provider.calls)

    fx.clock.now += timedelta(minutes=10)
    assert await fx.service.tick() is None
    assert len(fx.provider.calls) == calls


async def test_concurrent_ticks_run_once(fx):
    fx.car_with_fines("AA111BB", "GE1")
    fx.car_with_fines("BB222CC", "GE2")

    results = await asyncio.gather(fx.service.tick(), fx.service.tick())

    assert sum(result is not None for result in results) == 1
    assert sorted(_plates_checked(fx.provider)) == ["AA111BB", "BB222CC"]


@pytest.mark.parametrize("error, reason", [
    (PoliceGeBlockedError("403", status_code=403), "blocked"),
    (PoliceGeUnavailableError("circuit open"), "unavailable"),
])
async def test_stops_immediately_on_blocking_signals(fx, error, reason):
    fx.car_with_fines("AA111BB", "GE1", checked_at="2026-11-10 10:00:00")
    fx.car_with_fines("BB222CC", "GE2", checked_at="2026-11-11 10:00:00")
    fx.car_with_fines("CC333DD", "GE3", checked_at="2026-11-12 10:00:00")
    fx.provider.errors["BB222CC"] = error

    run = await fx.service.tick()

    assert run.status == RUN_STOPPED and run.stop_reason == reason
    assert _plates_checked(fx.provider) == ["AA111BB", "BB222CC"]
    assert fx.repository.pending_plates(run.run_date) == ["CC333DD"]
    assert fx.gate.holder is None


async def test_stops_after_consecutive_errors_but_not_single_error(fx):
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD", "DD444EE", "EE555FF"]):
        fx.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")
    fx.provider.errors["AA111BB"] = FineProviderError("timeout")
    fx.provider.errors["CC333DD"] = FineProviderError("timeout")
    fx.provider.errors["DD444EE"] = FineProviderError("timeout")

    run = await fx.service.tick()

    assert run.status == RUN_STOPPED and run.stop_reason == "errors"
    assert (run.checked, run.failed) == (1, 3)
    assert _plates_checked(fx.provider) == ["AA111BB", "BB222CC", "CC333DD", "DD444EE"]


async def test_errors_do_not_change_statuses(fx):
    fx.car_with_fines("AA111BB", "GE1")
    fx.provider.errors["AA111BB"] = FineProviderError("timeout")

    await fx.service.tick()

    status = fx.tracker.statuses_by_protocol("AA111BB")["GE1"]
    assert status.presence == "listed"


async def test_postponed_when_window_ends(tmp_path):
    fixture = _Fixture(tmp_path, start=datetime(2026, 11, 18, 19, 44, 0, tzinfo=timezone.utc))  # 23:44
    fixture.car_with_fines("AA111BB", "GE1", checked_at="2026-11-10 10:00:00")
    fixture.car_with_fines("BB222CC", "GE2", checked_at="2026-11-11 10:00:00")
    fixture.service_kwargs["inter_car_delay_seconds"] = 90
    service = fixture.make_service()

    run = await service.tick()

    assert run.status == RUN_POSTPONED and run.stop_reason == "cutoff"
    assert _plates_checked(fixture.provider) == ["AA111BB"]
    assert fixture.repository.pending_plates(run.run_date) == ["BB222CC"]
    fixture.close()


async def test_resumes_pending_plates_after_interruption(fx):
    fx.car_with_fines("AA111BB", "GE1", checked_at="2026-11-10 10:00:00")
    fx.car_with_fines("BB222CC", "GE2", checked_at="2026-11-11 10:00:00")
    run_date = date(2026, 11, 18)
    # прошлый процесс начал проход, проверил первый номер и упал
    started = fx.clock.now - timedelta(minutes=20)
    fx.repository.create_run(run_date, ["AA111BB", "BB222CC"], now=started)
    fx.repository.mark_item(run_date, "AA111BB", state=ITEM_OK, now=started)

    run = await fx.make_service().tick()

    assert run.status == RUN_COMPLETED and run.checked == 2
    assert _plates_checked(fx.provider) == ["BB222CC"]


async def test_fresh_running_run_is_not_taken_over(fx):
    fx.car_with_fines("AA111BB", "GE1")
    run_date = date(2026, 11, 18)
    fx.repository.create_run(run_date, ["AA111BB"], now=fx.clock.now - timedelta(seconds=30))

    assert await fx.make_service().tick() is None
    assert fx.provider.calls == []
    assert fx.repository.get_run(run_date).status == RUN_RUNNING


async def test_waits_for_manual_bulk_check_and_postpones_if_window_ends(fx):
    fx.car_with_fines("AA111BB", "GE1")
    assert fx.gate.try_acquire("debt_refresh")

    run = await fx.service.tick()

    assert run.status == RUN_POSTPONED and run.stop_reason == "busy"
    assert fx.provider.calls == []
    assert set(fx.clock.sleeps) == {30}


async def test_manual_refresh_is_refused_while_recheck_runs(fx):
    fx.car_with_fines("AA111BB", "GE1")
    refresh = DebtRefreshService(fx.tasks, fx.check_service, sleep=_instant, gate=fx.gate)

    assert fx.gate.try_acquire("daily_recheck")
    with pytest.raises(RefreshAlreadyInProgressError):
        await refresh.refresh()
    assert fx.provider.calls == []
    fx.gate.release("daily_recheck")

    outcome = await refresh.refresh()
    assert outcome.checked == 1
    assert fx.gate.holder is None


async def test_known_fines_create_no_notifications_new_fine_notifies_once(fx):
    fx.car_with_fines("AA111BB", "GE1")
    assert fx.fines.list_pending_notifications() == []

    fx.provider.records["AA111BB"] = [_record("AA111BB", "GE1"), _record("AA111BB", "GE9")]
    await fx.service.tick()

    pending = fx.fines.list_pending_notifications()
    assert [fine.external_fine_id for fine in pending] == ["GE9"]


async def test_paid_fine_disappears_over_two_evenings(fx):
    fx.car_with_fines("AA111BB", "GE1", "GE2")
    status_id = fx.tracker.statuses_by_protocol("AA111BB")["GE1"].id
    fx.tracker.mark_paid(status_id, actor_user_id=1, note="TBC 1")
    fx.provider.records["AA111BB"] = [_record("AA111BB", "GE2")]  # police.ge убрал оплаченный

    await fx.service.tick()
    assert fx.tracker.get(status_id).presence == PRESENCE_MISSING

    fx.clock.now += timedelta(days=1)
    await fx.make_service().tick()
    status = fx.tracker.get(status_id)
    assert status.presence == PRESENCE_GONE and status.payment_status == "paid"


async def test_all_fines_paid_empty_answers_are_confirmed_and_followed_up(fx):
    fx.car_with_fines("AA111BB", "GE1")
    status_id = fx.tracker.statuses_by_protocol("AA111BB")["GE1"].id
    fx.tracker.mark_paid(status_id, actor_user_id=1, note="BOG 7")
    fx.provider.records["AA111BB"] = []  # police.ge убрал единственный штраф

    await fx.service.tick()
    # каждый пустой ответ подтверждён вторым запросом
    assert _plates_checked(fx.provider) == ["AA111BB", "AA111BB"]
    assert fx.tracker.get(status_id).presence == PRESENCE_MISSING

    fx.clock.now += timedelta(days=1)
    await fx.make_service().tick()
    assert fx.tracker.get(status_id).presence == PRESENCE_GONE

    # номер ещё несколько дней в перепроверке (ложное ⚪ сменилось бы на "снова найден")
    fx.clock.now += timedelta(days=1)
    assert "AA111BB" in fx.make_service().select_plates()
    fx.clock.now += timedelta(days=5)
    assert "AA111BB" not in fx.make_service().select_plates()


async def test_receipt_closed_by_an_empty_answer_gets_one_follow_up_and_no_more(fx):
    """Штраф из базы полиции закрыт пустым ответом: 🟢 сразу, номер
    перепроверяется ещё одной вечерней проверкой (защита от ложного нуля),
    после неё ⚪ — и больше не проверяется; уведомлений нет."""
    fx.car_with_fines("AA111BB", "GE1")
    status_id = fx.tracker.statuses_by_protocol("AA111BB")["GE1"].id
    fx.provider.records["AA111BB"] = []
    await fx.service.tick()
    status = fx.tracker.get(status_id)
    assert (status.presence, status.payment_status) == (PRESENCE_MISSING, "paid")

    fx.clock.now += timedelta(days=1)
    follow_up = fx.make_service()
    assert "AA111BB" in follow_up.select_plates()
    await follow_up.tick()
    assert fx.tracker.get(status_id).presence == PRESENCE_GONE
    calls_after_follow_up = len(fx.provider.calls)

    for _ in range(3):
        fx.clock.now += timedelta(days=1)
        service = fx.make_service()
        assert "AA111BB" not in service.select_plates()
        await service.tick()

    assert len(fx.provider.calls) == calls_after_follow_up
    assert fx.tracker.get(status_id).payment_status == "paid"
    assert fx.fines.list_pending_notifications() == []


async def test_receipt_closed_by_a_non_empty_answer_is_not_followed_up(fx):
    fx.car_with_fines("AA111BB", "GE1", "GE2")
    fx.provider.records["AA111BB"] = [_record("AA111BB", "GE2")]
    await fx.service.tick()
    status = fx.tracker.statuses_by_protocol("AA111BB")["GE1"]
    assert (status.presence, status.payment_status) == (PRESENCE_GONE, "paid")


async def test_yesterdays_failures_go_to_the_end_of_the_queue(fx):
    fx.car_with_fines("AA111BB", "GE1", checked_at="2026-11-10 10:00:00")
    fx.car_with_fines("BB222CC", "GE2", checked_at="2026-11-11 10:00:00")
    fx.car_with_fines("CC333DD", "GE3", checked_at="2026-11-12 10:00:00")
    fx.provider.errors["AA111BB"] = FineProviderError("timeout")
    fx.provider.errors["BB222CC"] = FineProviderError("timeout")

    first = await fx.service.tick()
    assert first.status == RUN_STOPPED and first.stop_reason == "errors"
    assert "CC333DD" not in _plates_checked(fx.provider)
    # номер, который проверили вручную уже после неудачного прохода
    manual_check = (fx.clock.naive() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    fx.car_with_fines("DD444EE", "GE4", checked_at=manual_check)

    fx.provider.calls.clear()
    fx.clock.now += timedelta(days=1)
    second = await fx.make_service().tick()

    # вчерашние "вечно падающие" номера — в конце прохода, даже после
    # проверенного позже них; остальные проверены
    assert _plates_checked(fx.provider) == ["CC333DD", "DD444EE", "AA111BB", "BB222CC"]
    assert second.checked == 2


async def test_inactive_task_gets_snapshot_only_and_new_fine_reaches_operator_once(fx):
    completed = fx.car_with_fines("AA111BB", "GE1", status="completed")
    active = fx.tasks.create(
        car_number="AA111BB", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    tasks, snapshot_only = fx.service._tasks_for_plate("AA111BB")
    assert [t.id for t in tasks] == [active.id] and [t.id for t in snapshot_only] == [completed.id]

    fx.provider.records["AA111BB"] = [_record("AA111BB", "GE1"), _record("AA111BB", "GE9", 30)]
    await fx.service.tick()

    pending = fx.fines.list_pending_notifications()
    assert [fine.external_fine_id for fine in pending].count("GE9") == 1
    # снимок неактивной задачи обновлён — статистика долга видит новую сумму
    assert fx.tasks.get(completed.id).last_successful_total_amount == 80
    assert not [f for f in fx.fines.list_by_car_number("AA111BB") if f.monitoring_task_id == completed.id
                and f.external_fine_id == "GE9"]


async def test_inactive_only_car_is_checked_through_one_freshest_task(fx):
    older = fx.car_with_fines("AA111BB", "GE1", checked_at="2026-11-10 10:00:00", status="completed")
    newer = fx.car_with_fines("AA111BB", "GE1", checked_at="2026-11-12 10:00:00", status="completed")

    tasks, snapshot_only = fx.service._tasks_for_plate("AA111BB")

    assert [t.id for t in tasks] == [newer.id] and [t.id for t in snapshot_only] == [older.id]


async def test_stale_running_run_is_closed_outside_window(tmp_path):
    fixture = _Fixture(tmp_path, start=datetime(2026, 11, 18, 20, 30, tzinfo=timezone.utc))  # 00:30 Тбилиси
    fixture.repository.create_run(date(2026, 11, 18), ["AA111BB"], now=datetime(2026, 11, 18, 19, 40, tzinfo=timezone.utc))

    assert await fixture.service.tick() is None

    run = fixture.repository.get_run(date(2026, 11, 18))
    assert run.status == RUN_POSTPONED and run.stop_reason == STOP_INTERRUPTED
    fixture.close()


async def test_selection_includes_feed_found_cars_and_skips_suppressed(fx, monkeypatch):
    fx.car_with_fines("AA111BB", "GE1")
    hidden = fx.car_with_fines("ZZ999ZZ", "GE5")
    # номер с найденным feed'ом штрафом, но без положительного снимка долга
    feed_task = fx.tasks.create(
        car_number="FF777GG", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    await fx.check_service.persist_feed_match(feed_task, _record("FF777GG", "GE7"))
    monkeypatch.setattr(daily_recheck_module, "is_fine_output_suppressed", lambda car: car == hidden.car_number)

    plates = fx.service.select_plates()

    assert set(plates) == {"AA111BB", "FF777GG"}


async def test_selection_includes_plates_with_unverified_history(fx):
    task = fx.tasks.create(
        car_number="GG888HH", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    fine = fx.fines.create(
        monitoring_task_id=task.id, car_number="GG888HH", external_fine_id="OLD9", fingerprint="fp-old9",
        penalty_date=None, due_date=None, delivered_status=None, raw_data="{}", amount=20,
    )
    fx.tasks.record_successful_check(task.id, total_amount=0)
    fx.fines._conn.execute("UPDATE detected_fines SET last_seen_at = '2026-10-01 10:00:00' WHERE id = ?", (fine.id,))
    fx.fines._conn.commit()
    fx.tracker.seed_from_detected_fines()
    assert fx.tracker.statuses_by_protocol("GG888HH")["OLD9"].presence == "unverified"

    assert "GG888HH" in fx.service.select_plates()


async def test_max_plates_cap(tmp_path):
    fixture = _Fixture(tmp_path, max_plates=2)
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD"]):
        fixture.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")

    assert fixture.service.select_plates() == ["AA111BB", "BB222CC"]
    fixture.close()


async def test_inactive_car_is_checked_through_its_freshest_task(fx):
    task = fx.car_with_fines("AA111BB", "GE1", status="completed")

    tasks, snapshot_only = fx.service._tasks_for_plate("AA111BB")

    assert [t.id for t in tasks] == [task.id] and snapshot_only == []


async def test_invalid_window_is_rejected(fx):
    with pytest.raises(ValueError):
        DailyRecheckService(
            fx.repository, fx.tasks, fx.check_service, fx.tracker, gate=fx.gate, tz=_TBILISI,
            start_time=time(23, 0), cutoff_time=time(22, 0),
        )


# ---- область "debt": пилот на номерах с известным долгом ----


def _history_only_plate(fixture, car: str):
    """Номер, у которого только ⏳ история (старый ответ police.ge её не показал)."""
    task = fixture.tasks.create(
        car_number=car, label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    fine = fixture.fines.create(
        monitoring_task_id=task.id, car_number=car, external_fine_id=f"OLD-{car}", fingerprint=f"fp-old-{car}",
        penalty_date=None, due_date=None, delivered_status=None, raw_data="{}", amount=20,
    )
    fixture.tasks.record_successful_check(task.id, total_amount=0)
    fixture.tasks._conn.execute(
        "UPDATE fine_monitoring_tasks SET last_successful_checked_at = '2026-10-01 10:00:00' WHERE id = ?", (task.id,),
    )
    fixture.tasks._conn.commit()
    fixture.fines._conn.execute("UPDATE detected_fines SET last_seen_at = '2026-09-01 10:00:00' WHERE id = ?", (fine.id,))
    fixture.fines._conn.commit()
    fixture.tracker.seed_from_detected_fines()
    assert fixture.tracker.statuses_by_protocol(car)[f"OLD-{car}"].presence == "unverified"


async def test_debt_scope_selects_only_plates_with_known_debt(tmp_path):
    fixture = _Fixture(tmp_path, scope="debt")
    fixture.car_with_fines("AA111BB", "GE1")
    feed_task = fixture.tasks.create(
        car_number="FF777GG", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    await fixture.check_service.persist_feed_match(feed_task, _record("FF777GG", "GE7"))  # в базе, снимок 0
    _history_only_plate(fixture, "GG888HH")

    assert set(fixture.service.select_plates()) == {"AA111BB", "FF777GG"}
    fixture.close()


async def test_all_scope_still_takes_plates_with_history_only(tmp_path):
    fixture = _Fixture(tmp_path)
    fixture.car_with_fines("AA111BB", "GE1")
    _history_only_plate(fixture, "GG888HH")

    assert set(fixture.service.select_plates()) == {"AA111BB", "GG888HH"}
    fixture.close()


async def test_debt_scope_cap_takes_the_least_recently_checked_debt_plates(tmp_path):
    """Пилот: max_plates номеров с известным долгом, начиная с давно не
    проверявшихся; номера только с ⏳ (даже проверенные ещё раньше) не берутся."""
    fixture = _Fixture(tmp_path, scope="debt", max_plates=2)
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD"]):
        fixture.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")
    _history_only_plate(fixture, "GG888HH")

    assert fixture.service.select_plates() == ["AA111BB", "BB222CC"]
    fixture.close()


async def test_debt_scope_keeps_the_follow_up_of_manager_paid_receipts_that_went_gone(tmp_path):
    fixture = _Fixture(tmp_path, scope="debt")
    fixture.car_with_fines("AA111BB", "GE1")
    fixture.tracker.mark_paid(
        fixture.tracker.statuses_by_protocol("AA111BB")["GE1"].id, actor_user_id=1, note="TBC 1",
    )
    fixture.provider.records["AA111BB"] = []
    await fixture.service.tick()
    fixture.clock.now += timedelta(days=1)
    await fixture.make_service().tick()
    assert fixture.tracker.statuses_by_protocol("AA111BB")["GE1"].presence == PRESENCE_GONE

    fixture.clock.now += timedelta(days=1)
    assert "AA111BB" in fixture.make_service().select_plates()
    fixture.clock.now += timedelta(days=5)
    assert "AA111BB" not in fixture.make_service().select_plates()
    fixture.close()


async def test_debt_scope_takes_unverified_receipts_with_a_manager_mark(tmp_path):
    """Статистика долга показывает ⏳ с отметкой 🟡 (в долге) и 🟢 (оплачено,
    присутствие не перепроверено) — пилот перепроверяет и их; ⏳ без
    отметки — нет."""
    fixture = _Fixture(tmp_path, scope="debt")
    for car in ("GG111HH", "GG222HH", "GG333HH"):
        _history_only_plate(fixture, car)
    fixture.tracker.mark_needs_review(
        fixture.tracker.statuses_by_protocol("GG111HH")["OLD-GG111HH"].id, actor_user_id=1, note=None,
    )
    fixture.tracker.mark_paid(
        fixture.tracker.statuses_by_protocol("GG222HH")["OLD-GG222HH"].id, actor_user_id=1, note="TBC 5",
    )

    assert set(fixture.service.select_plates()) == {"GG111HH", "GG222HH"}
    fixture.close()


async def test_debt_scope_takes_paid_receipts_still_listed(tmp_path):
    """🟢, которую police.ge ещё показывает, — в статистике ("оплачено, ещё
    видно"): без перепроверки она не станет ⚪."""
    fixture = _Fixture(tmp_path, scope="debt")
    feed_task = fixture.tasks.create(
        car_number="FF777GG", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    await fixture.check_service.persist_feed_match(feed_task, _record("FF777GG", "GE7"))  # снимок 0
    fixture.tracker.mark_paid(
        fixture.tracker.statuses_by_protocol("FF777GG")["GE7"].id, actor_user_id=1, note="BOG 3",
    )

    assert fixture.service.select_plates() == ["FF777GG"]
    fixture.close()


async def test_debt_scope_takes_a_positive_snapshot_without_statuses(tmp_path):
    """Операторский процесс обновляет снимок суммы, не записывая статусов:
    новый долг виден в статистике только по снимку — пилот берёт и его."""
    fixture = _Fixture(tmp_path, scope="debt")
    task = fixture.tasks.create(
        car_number="SS555TT", label=None, start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
        telegram_chat_id=-1, created_by_user_id=1,
    )
    fixture.tasks.record_successful_check(task.id, total_amount=70)

    assert fixture.service.select_plates() == ["SS555TT"]
    fixture.close()


async def test_failing_plates_do_not_block_a_capped_pass(tmp_path):
    """max_plates меньше числа номеров, два номера падают каждый раз: после
    неудачи номер уходит в конец очереди (не возвращается в начало через
    ночь) и в своём проходе идёт последним — исправные номера проверяются
    каждую ночь, падающие повторяются в свою очередь."""
    fixture = _Fixture(tmp_path, max_plates=3)
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD", "DD444EE", "EE555FF"]):
        fixture.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")
    failing = {"AA111BB", "BB222CC"}
    for car in failing:
        fixture.provider.errors[car] = FineProviderError("timeout")

    first = await fixture.service.tick()
    assert first.checked == 0  # первая ночь: истории попыток ещё нет

    nights = []
    for _ in range(4):
        fixture.provider.calls.clear()
        fixture.clock.now += timedelta(days=1)
        run = await fixture.make_service().tick()
        nights.append((run, _plates_checked(fixture.provider)))

    assert [calls for _, calls in nights] == [
        ["CC333DD", "DD444EE", "EE555FF"],  # после неудачи падающие ушли в конец очереди
        ["CC333DD", "AA111BB", "BB222CC"],  # дошла их очередь — идут последними
        ["DD444EE", "EE555FF", "CC333DD"],
        ["DD444EE", "AA111BB", "BB222CC"],
    ]
    assert all(run.checked >= 1 for run, _ in nights)
    fixture.close()


async def test_a_failed_plate_is_retried_when_passes_end_before_its_turn(tmp_path):
    """Окно вмещает 3 номера из 5: номер, упавший один раз, не остаётся в
    конце навсегда — в прогоне, где до него не дошли, он не "упал" и на
    следующую ночь идёт в свою очередь."""
    fixture = _Fixture(tmp_path, inter_car_delay_seconds=900, batch_size=100)
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD", "DD444EE", "EE555FF"]):
        fixture.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")
    fixture.provider.errors["AA111BB"] = FineProviderError("timeout")

    first = await fixture.service.tick()
    assert first.status == RUN_POSTPONED
    assert _plates_checked(fixture.provider) == ["AA111BB", "BB222CC", "CC333DD"]
    del fixture.provider.errors["AA111BB"]

    nights = []
    for _ in range(2):
        fixture.provider.calls.clear()
        fixture.clock.now = fixture.clock.now.replace(hour=19, minute=0, second=30) + timedelta(days=1)
        await fixture.make_service().tick()
        nights.append(_plates_checked(fixture.provider))

    assert nights == [
        ["DD444EE", "EE555FF", "BB222CC"],  # упавший — в конце, до него не дошли
        ["AA111BB", "CC333DD", "DD444EE"],  # не дошли — не "упал": идёт в свою очередь
    ]
    fixture.close()


async def test_a_plate_that_recovered_is_not_kept_at_the_end(fx):
    """Упал одну ночь, на следующую прошёл — дальше обычная очередь, а не
    "когда-то падал — всегда в конце"."""
    for index, car in enumerate(["AA111BB", "BB222CC", "CC333DD"]):
        fx.car_with_fines(car, f"GE{index}", checked_at=f"2026-11-1{index} 10:00:00")
    fx.provider.errors["AA111BB"] = FineProviderError("timeout")
    await fx.service.tick()
    del fx.provider.errors["AA111BB"]
    fx.clock.now += timedelta(days=1)
    await fx.make_service().tick()
    # остальные проверили вручную уже после второго прохода
    later = (fx.clock.naive() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    for car in ("BB222CC", "CC333DD"):
        fx.tasks._conn.execute(
            "UPDATE fine_monitoring_tasks SET last_successful_checked_at = ? WHERE car_number = ?", (later, car),
        )
    fx.tasks._conn.commit()

    fx.provider.calls.clear()
    fx.clock.now += timedelta(days=1)
    await fx.make_service().tick()

    assert _plates_checked(fx.provider) == ["AA111BB", "BB222CC", "CC333DD"]


async def test_unknown_scope_is_rejected(fx):
    with pytest.raises(ValueError):
        DailyRecheckService(fx.repository, fx.tasks, fx.check_service, fx.tracker, gate=fx.gate, tz=_TBILISI,
                            scope="everything")


# ---- ⏳ без новой полной проверки (правило «нет в полной проверке — оплачен») ----


# ---- номер только MAX без доступного подписчика (решение владельца 18.12.2026) ----


class _MaxSubscribers:
    def __init__(self, served=(), error=None):
        self.served, self.error = set(served), error

    def client_car_numbers(self, car_numbers):
        if self.error is not None:
            raise self.error
        return {car for car in car_numbers if car in self.served}


def _as_max_created(fixture, car: str) -> None:
    fixture.tasks._conn.execute(
        "UPDATE fine_monitoring_tasks SET telegram_chat_id = 0, created_by_user_id = 0 WHERE car_number = ?", (car,),
    )
    fixture.tasks._conn.commit()


def test_max_only_plate_is_not_rechecked_while_no_max_subscriber_is_available(tmp_path):
    fixture = _Fixture(tmp_path, max_plates=2)
    subscriptions = FineSubscriptionRepository(fixture.db_path)
    try:
        for day, car in enumerate(["MAXONLY", "MAXSHARED", "TG1", "TG2"], start=1):
            fixture.car_with_fines(car, f"P{day}", checked_at=f"2026-10-0{day} 10:00:00")
        _as_max_created(fixture, "MAXONLY")
        _as_max_created(fixture, "MAXSHARED")
        shared = fixture.tasks.list_by_car_number("MAXSHARED")[0]
        subscriptions.create(
            monitoring_task_id=shared.id, car_number="MAXSHARED", telegram_user_id=7001, telegram_chat_id=7001,
            telegram_username=None, start_date=date(2026, 11, 1), end_date=date(2027, 11, 1),
        )
        subscribers = _MaxSubscribers()

        def selected(max_subscribers=subscribers, repository=subscriptions):
            service = fixture.make_service()
            service._plate_filter = UnwatchedMaxPlateFilter(repository, max_subscribers)
            return service.select_plates()

        # Без фильтра (как до решения) — самые давние номера.
        assert fixture.make_service().select_plates() == ["MAXONLY", "MAXSHARED"]
        # Подписчик MAX недоступен — номер пропущен, место — следующему.
        assert selected() == ["MAXSHARED", "TG1"]
        assert selected(None) == ["MAXSHARED", "TG1"]  # MAX выключен
        assert selected(_MaxSubscribers(error=RuntimeError("MAX DB"))) == ["MAXSHARED", "TG1"]
        # Доступ вернули — номер снова в проходе.
        subscribers.served.add("MAXONLY")
        assert selected() == ["MAXONLY", "MAXSHARED"]

        class _Broken:
            def max_created_only_car_numbers(self, car_numbers):
                raise RuntimeError("tasks DB")

        # Сбой чтения задач — проход как без фильтра (Telegram не страдает).
        assert selected(_MaxSubscribers(), _Broken()) == ["MAXONLY", "MAXSHARED"]
    finally:
        subscriptions.close()
        fixture.close()


async def test_max_only_plate_whose_subscriber_became_unavailable_during_the_run_is_skipped(tmp_path):
    fixture = _Fixture(tmp_path, max_plates=10)
    subscriptions = FineSubscriptionRepository(fixture.db_path)
    try:
        fixture.car_with_fines("MAXONLY", "P1", checked_at="2026-10-01 10:00:00")
        fixture.car_with_fines("TG1", "P2", checked_at="2026-10-02 10:00:00")
        _as_max_created(fixture, "MAXONLY")
        subscribers = _MaxSubscribers(served={"MAXONLY"})
        service = fixture.make_service()
        service._plate_filter = UnwatchedMaxPlateFilter(subscriptions, subscribers)
        assert service.select_plates() == ["MAXONLY", "TG1"]
        real_select = service.select_plates

        def select_then_revoke():
            plates = real_select()
            subscribers.served.clear()  # тестировщика исключили из допуска уже после выбора
            return plates

        service.select_plates = select_then_revoke
        fixture.clock.now += timedelta(days=1)
        await service.tick()
        assert _plates_checked(fixture.provider) == ["TG1"]
        states = dict(fixture.repository._conn.execute(
            "SELECT car_number, state FROM georgia_daily_recheck_items").fetchall())
        assert states == {"MAXONLY": "skipped", "TG1": "ok"}
    finally:
        subscriptions.close()
        fixture.close()


def test_max_only_plate_is_not_taken_from_the_unverified_backlog(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=10, unverified_backlog=True)
    subscriptions = FineSubscriptionRepository(fixture.db_path)
    try:
        _as_max_created(fixture, "HIST1")
        service = fixture.make_service()
        service._plate_filter = UnwatchedMaxPlateFilter(subscriptions, _MaxSubscribers())
        plates = service.select_plates()
        assert "HIST1" not in plates and {"HIST2", "HIST3"} <= set(plates)
        service._plate_filter = UnwatchedMaxPlateFilter(subscriptions, _MaxSubscribers(served={"HIST1"}))
        assert "HIST1" in service.select_plates()
    finally:
        subscriptions.close()
        fixture.close()


def _make_unverified(fixture, car: str, *, missing_since: str | None = None) -> None:
    """Квитанции номера — ⏳, как после перехода на статусы: в последней
    проверке до него их уже не было, поэтому её снимок суммы — 0 (иначе
    номер был бы в долге по снимку)."""
    fixture.status_repository._conn.execute(
        "UPDATE georgia_fine_status SET presence = 'unverified', missing_since = ? WHERE car_number = ?",
        (missing_since, car),
    )
    fixture.status_repository._conn.commit()
    fixture.tasks._conn.execute(
        "UPDATE fine_monitoring_tasks SET last_successful_total_amount = 0 WHERE car_number = ?", (car,),
    )
    fixture.tasks._conn.commit()


def _backlog_fixture(tmp_path, **kwargs):
    fixture = _Fixture(tmp_path, scope="debt", **kwargs)
    fixture.car_with_fines("DEBT1", "D1", checked_at="2026-11-10 10:00:00")
    fixture.car_with_fines("DEBT2", "D2", checked_at="2026-11-11 10:00:00")
    for index, car in enumerate(["HIST1", "HIST2", "HIST3"]):
        fixture.car_with_fines(car, f"H{index}A", f"H{index}B", checked_at=f"2026-10-0{index + 1} 10:00:00")
        _make_unverified(fixture, car)
    fixture.car_with_fines("HISTOFF", "HOA", checked_at="2026-09-01 10:00:00", status="stopped")
    _make_unverified(fixture, "HISTOFF")
    fixture.car_with_fines("HISTSEEN", "HSA", checked_at="2026-09-02 10:00:00")
    _make_unverified(fixture, "HISTSEEN", missing_since="2026-11-17 10:00:00")
    return fixture


async def test_unverified_backlog_is_off_by_default(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=10)

    assert fixture.make_service().select_plates() == ["DEBT1", "DEBT2"]
    fixture.close()


async def test_unverified_backlog_uses_only_free_slots_after_the_debt_plates(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=3, unverified_backlog=True)

    plates = fixture.make_service().select_plates()

    # машины с долгом — как раньше и первыми; ⏳ — только на свободное место,
    # самый давний первым; без активного мониторинга и уже проверенные
    # после перехода на статусы (missing_since) — никогда
    assert plates == ["DEBT1", "DEBT2", "HIST1"]
    fixture.service_kwargs["max_plates"] = 10
    assert fixture.make_service().select_plates() == ["DEBT1", "DEBT2", "HIST1", "HIST2", "HIST3"]
    fixture.close()


async def test_unverified_backlog_never_displaces_debt_plates(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=2, unverified_backlog=True)

    assert fixture.make_service().select_plates() == ["DEBT1", "DEBT2"]
    fixture.close()


async def test_backlog_plate_is_checked_once_and_leaves_the_queue(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=3, unverified_backlog=True)
    fixture.provider.records["HIST1"] = [_record("HIST1", "H0A")]  # H0B больше нет в базе полиции

    run = await fixture.service.tick()

    assert run.status == RUN_COMPLETED and run.checked == 3
    statuses = fixture.tracker.statuses_by_protocol("HIST1")
    assert (statuses["H0A"].presence, statuses["H0A"].payment_status) == ("listed", "unpaid")
    assert (statuses["H0B"].presence, statuses["H0B"].payment_status) == (PRESENCE_GONE, "paid")
    assert fixture.fines.list_pending_notifications() == []  # известные штрафы не «новые»

    # из очереди ⏳ номер ушёл; найденный штраф — настоящий долг, и номер
    # теперь перепроверяется как машина с долгом
    assert "HIST1" not in fixture.tracker.unverified_backlog_car_numbers()
    fixture.clock.now += timedelta(days=1)
    assert fixture.make_service().select_plates() == ["DEBT1", "DEBT2", "HIST1"]
    fixture.close()


async def test_backlog_plate_without_its_receipts_is_closed_and_not_checked_again(tmp_path):
    fixture = _backlog_fixture(tmp_path, max_plates=3, unverified_backlog=True)
    fixture.provider.records["HIST1"] = []  # обеих квитанций больше нет

    await fixture.service.tick()

    assert {s.payment_status for s in fixture.tracker.statuses_by_protocol("HIST1").values()} == {"paid"}
    fixture.clock.now += timedelta(days=1)
    assert fixture.make_service().select_plates() == ["DEBT1", "DEBT2", "HIST2"]
    fixture.close()
