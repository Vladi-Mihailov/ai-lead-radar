"""Тесты TurkeyDebtRefreshService (@ProtocolTRbot, задача "manual Turkey
debt refresh") — реальные TurkeyUserCarsRepository/TurkeyCheckRunRepository/
TurkeyStatisticsService (SQLite/:memory:), UnifiedTurkeyCheckService — с
лёгкими fake GİB/Avrasya/KGM providers (тот же приём, что и в
tests/test_turkey_bot_unified_check_service.py), НИКАКИХ реальных HTTP-
запросов/OCR/CAPTCHA-решателей.
"""

import asyncio
import inspect
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.plate_display import format_plate_for_telegram
from reader.turkey_bot import texts
from reader.turkey_bot.avrasya.models import AvrasyaDebtItem, AvrasyaSubmitOutcome
from reader.turkey_bot.debt_refresh_service import (
    TurkeyDebtRefreshService,
    TurkeyRefreshAlreadyInProgressError,
)
from reader.turkey_bot.gib.models import GibFineRecord, GibSubmitOutcome
from reader.turkey_bot.gib.session import GibTransportError
from reader.turkey_bot.kgm.models import KgmSubmitOutcome
from reader.turkey_bot.known_users_repository import TurkeyBotKnownUsersRepository
from reader.turkey_bot.monitoring.subscription_repository import (
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.statistics_service import TurkeyProviderFreshness, TurkeyStatisticsService
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService
from reader.turkey_bot.unified.models import OverallStatus
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository

pytestmark = pytest.mark.asyncio

_TZ = ZoneInfo("UTC")


async def _instant_sleep(_seconds: float) -> None:
    """Тестовая замена реального asyncio.sleep (см. задачу "reduce Turkey
    OCR memory pressure" — inter-car delay инжектируется, а не
    хардкодится) — иначе тесты с несколькими машинами реально ждали бы по
    2 секунды на каждую."""


class _FakeCloseable:
    async def aclose(self) -> None:
        pass


class _FakeGibProvider:
    def __init__(self, *, start_exc=None, outcome=None):
        self._start_exc = start_exc
        self._outcome = outcome

    async def start(self):
        if self._start_exc:
            raise self._start_exc
        from reader.turkey_bot.gib.models import CaptchaChallenge
        return CaptchaChallenge(image_id="cid-1", image_png=b"GIB-PNG")

    async def submit(self, *, plate, image_id, captcha_code):
        return self._outcome


class _FakeAvrasyaProvider:
    def __init__(self, *, start_exc=None, outcome=None):
        self._start_exc = start_exc
        self._outcome = outcome

    async def start(self):
        if self._start_exc:
            raise self._start_exc
        from reader.turkey_bot.avrasya.models import AvrasyaCaptchaChallenge
        return AvrasyaCaptchaChallenge(image_png=b"AVRASYA-PNG")

    async def submit(self, *, plate, captcha_code):
        return self._outcome


class _FakeKgmProvider:
    def __init__(self, *, start_exc=None, outcome=None):
        self._start_exc = start_exc
        self._outcome = outcome

    async def start(self):
        if self._start_exc:
            raise self._start_exc
        from reader.turkey_bot.kgm.models import KgmCaptchaChallenge
        return KgmCaptchaChallenge(image_png=b"KGM-PNG")

    async def submit(self, *, plate, captcha_code):
        return self._outcome


class _FakeCaptchaResolver:
    async def resolve(self, *, provider, image_png):
        return "ABCDE"


def _gib_outcome(amount: Decimal) -> GibSubmitOutcome:
    if amount <= 0:
        return GibSubmitOutcome(kind="no_debt", messages=(), raw_data=None)
    return GibSubmitOutcome(
        kind="has_debt", messages=(), raw_data=None,
        fines=(GibFineRecord(
            protocol_no="P1", plate="X", amount=amount, description="d",
            violation_date=None, authority=None, late_fee=None, discount=None,
        ),),
    )


def _avrasya_outcome(amount: Decimal) -> AvrasyaSubmitOutcome:
    if amount <= 0:
        return AvrasyaSubmitOutcome(kind="no_debt", status_code=404, messages=(), raw_data=None)
    return AvrasyaSubmitOutcome(
        kind="has_debt", status_code=200, messages=(), raw_data=None,
        debt_items=(AvrasyaDebtItem(
            principal_amount=amount, total_amount=amount, service_file_type="toll",
        ),),
    )


def _kgm_outcome(amount: Decimal) -> KgmSubmitOutcome:
    if amount <= 0:
        return KgmSubmitOutcome(kind="no_debt", kgm_total=Decimal(0), yid_total=Decimal(0), grand_total=Decimal(0))
    return KgmSubmitOutcome(
        kind="has_debt", operators=(), kgm_total=amount, yid_total=Decimal(0), grand_total=amount,
    )


def _make_check_service(
    *, gib: Decimal = Decimal(0), avrasya: Decimal = Decimal(0), kgm: Decimal = Decimal(0),
    gib_error: bool = False, avrasya_error: bool = False, kgm_error: bool = False,
) -> UnifiedTurkeyCheckService:
    gib_provider = _FakeGibProvider(
        start_exc=GibTransportError("boom") if gib_error else None, outcome=_gib_outcome(gib),
    )
    avrasya_provider = _FakeAvrasyaProvider(
        start_exc=GibTransportError("boom") if avrasya_error else None, outcome=_avrasya_outcome(avrasya),
    )
    kgm_provider = _FakeKgmProvider(
        start_exc=GibTransportError("boom") if kgm_error else None, outcome=_kgm_outcome(kgm),
    )
    return UnifiedTurkeyCheckService(
        lambda: (_FakeCloseable(), gib_provider),
        lambda: (_FakeCloseable(), avrasya_provider),
        lambda: (_FakeCloseable(), kgm_provider),
        captcha_resolver=_FakeCaptchaResolver(),
    )


class _Fixture:
    def __init__(self, *, db_path=":memory:", check_service: UnifiedTurkeyCheckService | None = None):
        self.db_path = db_path
        self.garage = TurkeyUserCarsRepository(db_path)
        self.runs = TurkeyCheckRunRepository(db_path)
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(db_path)
        self.known_users = TurkeyBotKnownUsersRepository(db_path)
        self.statistics = TurkeyStatisticsService(self.known_users, self.runs, self.subscriptions)
        self.check_service = check_service or _make_check_service()
        self.debt_refresh = TurkeyDebtRefreshService(
            self.garage, self.runs, self.check_service, self.statistics,
            sleep=_instant_sleep,
        )

    def close(self) -> None:
        self.garage.close()
        self.runs.close()
        self.subscriptions.close()
        self.known_users.close()

    def reopen(self) -> "_Fixture":
        """Симулирует restart процесса (см. задачу п.6/п.9: "restart не
        теряет state... проверить тестом на persisted DB") — закрывает
        текущие соединения и открывает НОВЫЕ repository/service поверх
        ТОГО ЖЕ файла БД. Только для db_path != ':memory:' (см.
        test_next_refresh_candidates_survive_restart)."""
        self.close()
        return _Fixture(db_path=self.db_path)

    def add_car(self, *, telegram_user_id: int, car_number: str) -> None:
        self.garage.add_car(telegram_user_id=telegram_user_id, car_number=car_number)

    async def seed(self, *, telegram_user_id: int, plate: str, amount: Decimal, days_ago: int = 0) -> None:
        """Устанавливает начальное достоверное состояние ЧЕРЕЗ реальный
        UnifiedTurkeyCheckService.check() + save() + update_last_result() —
        РОВНО та же последовательность, что и ConversationController.
        _run_manual_check(), а не прямой INSERT."""
        await self.seed_providers(telegram_user_id=telegram_user_id, plate=plate, days_ago=days_ago, gib=amount)

    async def seed_providers(self, *, telegram_user_id: int, plate: str, days_ago: int = 0, **providers) -> None:
        """Как seed(), но с произвольными суммами/ошибками провайдеров
        (gib/avrasya/kgm, *_error — см. _make_check_service)."""
        seed_service = _make_check_service(**providers)
        result = await seed_service.check(plate)
        run_id = self.runs.save(
            result, telegram_user_id=telegram_user_id, telegram_chat_id=telegram_user_id, initiator="manual",
        )
        self.garage.update_last_result(
            telegram_user_id=telegram_user_id, car_number=plate,
            overall_status=result.overall_status.value, total_amount=result.total_amount,
        )
        if days_ago:
            finished_at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
            self.runs._conn.execute(
                "UPDATE turkey_check_runs SET finished_at = ? WHERE id = ?", (finished_at, run_id),
            )
            self.runs._conn.commit()


@pytest.fixture
def fx():
    return _Fixture()


# ---- селекция кандидатов (задача TESTS п.4-6) ----


async def test_only_debt_gt_zero_cars_are_checked(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="BB002BB")
    fx.add_car(telegram_user_id=3, car_number="CC003CC")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))  # debt > 0 -> candidate
    await fx.seed(telegram_user_id=2, plate="BB002BB", amount=Decimal(0))  # known 0 -> not checked
    # CC003CC never checked -> unknown -> not checked.

    candidates = fx.debt_refresh.list_candidates()

    assert [row.car_number for row in candidates] == ["AA001AA"]


async def test_confirm_flow_checks_exactly_the_candidates(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="BB002BB")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))
    await fx.seed(telegram_user_id=2, plate="BB002BB", amount=Decimal(0))

    checked_plates: list[str] = []
    original_check = fx.check_service.check

    async def _spy_check(plate, **kwargs):
        checked_plates.append(plate)
        return await original_check(plate, **kwargs)

    fx.check_service.check = _spy_check

    outcome = await fx.debt_refresh.refresh()

    assert checked_plates == ["AA001AA"]
    assert outcome.checked == 1


# ---- СЕМАНТИКА: погашена/осталась/ERROR сохраняет прежнее (задача ----


async def test_reliable_zero_makes_car_disappear_from_debt_list(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(2740))
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(0))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.checked == 1
    assert outcome.failed == 0
    assert fx.debt_refresh.list_candidates() == []


async def test_reliable_lower_amount_updates_stored_total(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(2740))
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(1800))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.failed == 0
    rows = fx.debt_refresh.list_candidates()
    assert len(rows) == 1
    assert rows[0].total_amount == Decimal(1800)


async def test_reliable_higher_amount_updates_stored_total(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(1000))
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(3000))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.failed == 0
    rows = fx.debt_refresh.list_candidates()
    assert rows[0].total_amount == Decimal(3000)


async def test_error_after_previous_debt_preserves_previous_reliable_debt(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(2740))
    fx.debt_refresh._check_service = _make_check_service(gib_error=True, avrasya_error=True, kgm_error=True)

    outcome = await fx.debt_refresh.refresh()

    assert outcome.failed == 1
    assert outcome.failed_car_numbers == ("AA001AA",)
    rows = fx.debt_refresh.list_candidates()
    assert len(rows) == 1
    assert rows[0].total_amount == Decimal(2740)  # предыдущее достоверное состояние НЕ стёрто


async def test_partial_result_is_stored_and_marked_incomplete_in_summary(fx):
    """См. задачу "PARTIAL" — GİB упал (ERROR), Avrasya/KGM успешны с
    долгом -> overall PARTIAL; summary честно относит его к "не удалось
    проверить полностью", а не к "задолженность осталась". Раньше total
    этого run'а (900, без упавшего GİB) становился новой суммой машины; см.
    задачу "Turkey debt list: последний успешный результат отдельно по
    каждому провайдеру и госномеру" — теперь GİB остаётся с последней
    известной суммой (500), KGM — с новой (900)."""
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))
    fx.debt_refresh._check_service = _make_check_service(gib_error=True, kgm=Decimal(900))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.failed == 1
    rows = fx.debt_refresh.list_candidates()
    assert len(rows) == 1
    assert rows[0].is_partial is True
    assert rows[0].total_amount == Decimal(1400)
    states = {state.provider: state for state in rows[0].provider_states}
    assert states["gib"].freshness == TurkeyProviderFreshness.STALE
    assert states["gib"].amount == Decimal(500)
    assert states["kgm"].freshness == TurkeyProviderFreshness.CURRENT
    assert states["kgm"].amount == Decimal(900)


# ---- Unique-plate outcome counters (задача "Turkey debt-refresh
# counter/UI fix") ----


async def test_outcome_counts_plate_once_even_with_multiple_owners(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))
    await fx.seed(telegram_user_id=2, plate="AA001AA", amount=Decimal(500))
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(500))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.total_plates == 1
    assert outcome.successful_plates == 1
    assert outcome.partial_plates == 0
    assert outcome.error_plates == 0
    assert outcome.checked == 2  # owner-row семантика (persistence) не меняется


async def test_outcome_partial_counts_one_unique_plate(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))
    fx.debt_refresh._check_service = _make_check_service(gib_error=True, kgm=Decimal(900))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.total_plates == 1
    assert outcome.partial_plates == 1
    assert outcome.partial_car_numbers == ("AA001AA",)
    assert outcome.successful_plates == 0
    assert outcome.error_plates == 0


async def test_outcome_error_counts_one_unique_plate(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(2740))
    fx.debt_refresh._check_service = _make_check_service(gib_error=True, avrasya_error=True, kgm_error=True)

    outcome = await fx.debt_refresh.refresh()

    assert outcome.total_plates == 1
    assert outcome.error_plates == 1
    assert outcome.error_car_numbers == ("AA001AA",)
    assert outcome.successful_plates == 0
    assert outcome.partial_plates == 0


async def test_outcome_partial_plate_with_three_owners_still_counts_once(fx):
    for uid in (1, 2, 3):
        fx.add_car(telegram_user_id=uid, car_number="AA001AA")
        await fx.seed(telegram_user_id=uid, plate="AA001AA", amount=Decimal(500))
    fx.debt_refresh._check_service = _make_check_service(gib_error=True, kgm=Decimal(900))

    outcome = await fx.debt_refresh.refresh()

    assert outcome.total_plates == 1
    assert outcome.partial_plates == 1
    assert outcome.error_plates == 0
    assert outcome.checked == 3  # owner-row семантика (persistence) не меняется


async def test_outcome_mixed_plates_classified_independently(fx):
    """Один plate успешен, один PARTIAL, один ERROR — каждый посчитан
    РОВНО один раз в своей категории, independently от числа owners."""
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="BB002BB")
    fx.add_car(telegram_user_id=3, car_number="CC003CC")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(100))
    await fx.seed(telegram_user_id=2, plate="BB002BB", amount=Decimal(200))
    await fx.seed(telegram_user_id=3, plate="CC003CC", amount=Decimal(300))

    _PER_PLATE_BEHAVIOR = {
        "AA001AA": {"gib": Decimal(50)},  # success
        "BB002BB": {"gib_error": True, "kgm": Decimal(900)},  # partial
        "CC003CC": {"gib_error": True, "avrasya_error": True, "kgm_error": True},  # error
    }

    class _SwitchingCheckService:
        async def check(self, plate, **kwargs):
            service = _make_check_service(**_PER_PLATE_BEHAVIOR[plate])
            return await service.check(plate, **kwargs)

    fx.debt_refresh._check_service = _SwitchingCheckService()

    outcome = await fx.debt_refresh.refresh()

    assert outcome.total_plates == 3
    assert outcome.successful_plates == 1
    assert outcome.partial_plates == 1
    assert outcome.error_plates == 1
    assert outcome.partial_car_numbers == ("BB002BB",)
    assert outcome.error_car_numbers == ("CC003CC",)


# ---- ошибка провайдера не стирает известный долг (см. задачу "Turkey
# debt list: последний успешный результат отдельно по каждому провайдеру
# и госномеру") ----


class _PerPlateBehaviorCheckService:
    """check() с разным поведением провайдеров для разных номеров (см.
    _make_check_service) — один и тот же refresh() проверяет несколько
    машин."""

    def __init__(self, behavior_by_plate: dict[str, dict]):
        self._behavior_by_plate = behavior_by_plate

    async def check(self, plate, **kwargs):
        return await _make_check_service(**self._behavior_by_plate[plate]).check(plate, **kwargs)


class _PoisonCheckService:
    async def check(self, plate, **kwargs):
        raise AssertionError(f"UNEXPECTED provider request for {plate}")


async def test_refresh_with_kgm_errors_keeps_candidates_and_amounts(fx):
    """Production-сценарий 10.11: KGM отвечает ошибкой на ВСЕ проверки
    refresh — список кандидатов (= список менеджера) после refresh тот же:
    те же номера, те же суммы; KGM-часть — последняя известная."""
    fx.add_car(telegram_user_id=1, car_number="AA001AA")  # долг только KGM
    fx.add_car(telegram_user_id=2, car_number="BB002BB")  # GİB + KGM
    await fx.seed_providers(telegram_user_id=1, plate="AA001AA", days_ago=6, kgm=Decimal(3788))
    await fx.seed_providers(
        telegram_user_id=2, plate="BB002BB", days_ago=6, gib=Decimal(13336), kgm=Decimal("20192.50"),
    )
    before = [(row.car_number, row.total_amount) for row in fx.debt_refresh.list_candidates()]
    fx.debt_refresh._check_service = _PerPlateBehaviorCheckService({
        "AA001AA": {"kgm_error": True},
        "BB002BB": {"gib": Decimal(13336), "kgm_error": True},
    })

    outcome = await fx.debt_refresh.refresh()

    rows = fx.debt_refresh.list_candidates()
    assert [(row.car_number, row.total_amount) for row in rows] == before
    assert outcome.partial_plates == 2
    assert outcome.partial_failed_providers == (("kgm",), ("kgm",))
    by_plate = {row.car_number: row for row in rows}
    assert by_plate["AA001AA"].last_known_amount == Decimal(3788)
    assert by_plate["BB002BB"].confirmed_amount == Decimal(13336)
    assert by_plate["BB002BB"].last_known_amount == Decimal("20192.50")


async def test_car_hidden_by_earlier_partial_is_candidate_again(fx):
    """Форма production-данных: полная проверка нашла долг KGM, затем
    PARTIAL-run с ошибкой KGM и total_amount=0 — раньше он прятал машину и
    из списка, и из кандидатов refresh навсегда. Теперь машина — снова
    кандидат с последней известной суммой, без единого нового provider
    request."""
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed_providers(telegram_user_id=1, plate="AA001AA", days_ago=40, kgm=Decimal(3100))
    await fx.seed_providers(telegram_user_id=1, plate="AA001AA", days_ago=39, kgm_error=True)
    status, total, _finished = fx.runs.get_latest_reliable_for_owner(plate="AA001AA", telegram_user_id=1)
    assert (status, total) == (OverallStatus.PARTIAL, Decimal(0))  # прежний расчёт видел здесь 0
    fx.debt_refresh._check_service = _PoisonCheckService()

    rows = fx.debt_refresh.list_candidates()

    assert [(row.car_number, row.total_amount) for row in rows] == [("AA001AA", Decimal(3100))]
    assert rows[0].last_known_amount == Decimal(3100)


async def test_outcome_lists_failed_providers_and_summary_shows_them(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(500))
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(500), kgm_error=True)

    outcome = await fx.debt_refresh.refresh()

    last_success = fx.runs.get_latest_provider_results_for_plate("AA001AA", "kgm")[1]
    assert outcome.partial_car_numbers == ("AA001AA",)
    assert outcome.partial_failed_providers == (("kgm",),)
    assert outcome.partial_last_success_at == ((last_success.finished_at,),)
    assert (
        f"Частично: {format_plate_for_telegram('AA001AA')} "
        f"(KGM — последняя успешная проверка {texts._format_debt_date(last_success.finished_at)})"
    ) in texts.format_debt_refresh_summary(outcome)


async def test_outcome_marks_failed_provider_that_never_answered(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed_providers(telegram_user_id=1, plate="AA001AA", gib=Decimal(500), kgm_error=True)
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(500), kgm_error=True)

    outcome = await fx.debt_refresh.refresh()

    assert outcome.partial_failed_providers == (("kgm",),)
    assert outcome.partial_last_success_at == ((None,),)
    assert "(KGM — успешных проверок не было)" in texts.format_debt_refresh_summary(outcome)


# ---- Avrasya/KGM double-counting (задача TESTS п.11-12) ----


async def test_authoritative_total_reused_avrasya_not_double_counted(fx):
    """GİB 80 + Avrasya 2580 + KGM 2660 -> authoritative total 2740 (см.
    задачу "Пример" — Avrasya уже включена в KGM, total_amount_for()
    исключает Avrasya из суммы), НЕ 5320 от наивного сложения всех трёх."""
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(1))
    fx.debt_refresh._check_service = _make_check_service(
        gib=Decimal(80), avrasya=Decimal(2580), kgm=Decimal(2660),
    )

    await fx.debt_refresh.refresh()

    rows = fx.debt_refresh.list_candidates()
    assert rows[0].total_amount == Decimal(2740)


# ---- Duplicate plates / multiple owners (задача TESTS п.13) ----


async def test_duplicate_plate_multiple_owners_one_check_two_saved_runs(fx):
    """Один и тот же plate у ДВУХ разных владельцев — ОДИН provider-check
    (см. модуль docstring про переиспользование), но ОТДЕЛЬНАЯ
    turkey_check_runs-строка/классификация для КАЖДОГО owner."""
    fx.add_car(telegram_user_id=1, car_number="M295YB196")
    fx.add_car(telegram_user_id=2, car_number="M295YB196")
    await fx.seed(telegram_user_id=1, plate="M295YB196", amount=Decimal(500))
    await fx.seed(telegram_user_id=2, plate="M295YB196", amount=Decimal(700))

    checked_plates: list[str] = []
    original_check = fx.check_service.check

    async def _spy_check(plate, **kwargs):
        checked_plates.append(plate)
        return await original_check(plate, **kwargs)

    fx.check_service.check = _spy_check

    outcome = await fx.debt_refresh.refresh()

    assert checked_plates == ["M295YB196"]  # ОДИН внешний запрос на уникальный plate
    assert outcome.checked == 2  # но ДВА owner/car кандидата классифицированы
    reliable_1 = fx.runs.get_latest_reliable_for_owner(plate="M295YB196", telegram_user_id=1)
    reliable_2 = fx.runs.get_latest_reliable_for_owner(plate="M295YB196", telegram_user_id=2)
    assert reliable_1 is not None and reliable_2 is not None
    # Оба владельца получили ОДИНАКОВЫЙ (общий) новый результат.
    assert reliable_1[1] == reliable_2[1]


# ---- Нет уведомлений владельцам (задача TESTS п.14) ----


def test_debt_refresh_service_has_no_notification_dependency():
    """inter_car_delay_seconds/sleep (см. задачу "reduce Turkey OCR
    memory pressure") — технический throttle между машинами, не
    notification-механизм; gib_scheduled_only — GİB только плановой
    очередью (см. reader/turkey_bot/gib/daily_queue.py), тоже не уведомления."""
    params = list(inspect.signature(TurkeyDebtRefreshService.__init__).parameters)
    assert params == [
        "self", "garage_repository", "run_repository", "check_service", "statistics_service",
        "inter_car_delay_seconds", "sleep", "gib_scheduled_only",
    ]

    import reader.turkey_bot.debt_refresh_service as module
    assert not hasattr(module, "TurkeyMonitoringService")
    assert not hasattr(module, "_TelethonNotifier")


# ---- Concurrency (задача TESTS п.15) ----


async def test_concurrent_refresh_is_rejected(fx):
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(5))

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowGibProvider(_FakeGibProvider):
        async def start(self):
            started.set()
            await release.wait()
            return await super().start()

    slow_service = _make_check_service(gib=Decimal(0))
    slow_service._gib_check_factory = lambda: (_FakeCloseable(), _SlowGibProvider(outcome=_gib_outcome(Decimal(0))))
    fx.debt_refresh._check_service = slow_service

    first = asyncio.ensure_future(fx.debt_refresh.refresh())
    await started.wait()

    with pytest.raises(TurkeyRefreshAlreadyInProgressError):
        await fx.debt_refresh.refresh()

    assert fx.debt_refresh.is_in_progress() is True
    release.set()
    await first
    assert fx.debt_refresh.is_in_progress() is False


# ---- next-refresh candidates используют НОВОЕ состояние (задача п.5/п.9) ----


class _PerPlateGibProvider:
    """GİB provider, чей ответ зависит от ПРОВЕРЯЕМОГО plate — нужен,
    чтобы честно смоделировать "разные машины дают разные новые суммы на
    одном и том же refresh()" (обычный _make_check_service() отвечает
    ОДИНАКОВО для любого plate)."""

    def __init__(self, amounts_by_plate: dict[str, Decimal]):
        self._amounts_by_plate = amounts_by_plate

    async def start(self):
        from reader.turkey_bot.gib.models import CaptchaChallenge
        return CaptchaChallenge(image_id="cid-1", image_png=b"GIB-PNG")

    async def submit(self, *, plate, image_id, captcha_code):
        return _gib_outcome(self._amounts_by_plate.get(plate, Decimal(0)))


def _make_per_plate_check_service(amounts_by_plate: dict[str, Decimal]) -> UnifiedTurkeyCheckService:
    gib_provider = _PerPlateGibProvider(amounts_by_plate)
    no_debt_avrasya = _FakeAvrasyaProvider(outcome=_avrasya_outcome(Decimal(0)))
    no_debt_kgm = _FakeKgmProvider(outcome=_kgm_outcome(Decimal(0)))
    return UnifiedTurkeyCheckService(
        lambda: (_FakeCloseable(), gib_provider),
        lambda: (_FakeCloseable(), no_debt_avrasya),
        lambda: (_FakeCloseable(), no_debt_kgm),
        captcha_resolver=_FakeCaptchaResolver(),
    )


async def test_next_refresh_candidates_exclude_car_that_became_zero(fx):
    """Регрессионный тест по примеру задачи (п.5/п.9): initial A=800,
    B=450 -> refresh #1: A=500, B=0 -> refresh #2 candidates ДОЛЖНЫ быть
    только A, НЕ B."""
    fx.add_car(telegram_user_id=1, car_number="A1111AA")
    fx.add_car(telegram_user_id=2, car_number="B2222BB")
    await fx.seed(telegram_user_id=1, plate="A1111AA", amount=Decimal(800))
    await fx.seed(telegram_user_id=2, plate="B2222BB", amount=Decimal(450))

    fx.debt_refresh._check_service = _make_per_plate_check_service({
        "A1111AA": Decimal(500), "B2222BB": Decimal(0),
    })
    outcome1 = await fx.debt_refresh.refresh()
    assert outcome1.checked == 2

    rows_after_1 = fx.debt_refresh.list_candidates()
    assert {row.car_number for row in rows_after_1} == {"A1111AA"}

    checked_plates: list[str] = []
    original_check = fx.debt_refresh._check_service.check

    async def _spy(plate, **kwargs):
        checked_plates.append(plate)
        return await original_check(plate, **kwargs)

    fx.debt_refresh._check_service.check = _spy

    outcome2 = await fx.debt_refresh.refresh()

    assert outcome2.checked == 1
    assert checked_plates == ["A1111AA"]
    assert "B2222BB" not in checked_plates


async def test_next_refresh_candidates_survive_restart(tmp_path):
    """Тот же сценарий, но на РЕАЛЬНОМ файле БД (не :memory:), с явным
    закрытием и переоткрытием repository/service МЕЖДУ refresh #1 и
    refresh #2 (см. задачу п.6/п.9: "restart не теряет state... проверить
    тестом на persisted DB, а не только mocks/in-memory")."""
    fx = _Fixture(db_path=tmp_path / "users.db")
    fx.add_car(telegram_user_id=1, car_number="A3333AA")
    fx.add_car(telegram_user_id=2, car_number="B4444BB")
    await fx.seed(telegram_user_id=1, plate="A3333AA", amount=Decimal(800))
    await fx.seed(telegram_user_id=2, plate="B4444BB", amount=Decimal(450))

    fx.debt_refresh._check_service = _make_per_plate_check_service({
        "A3333AA": Decimal(500), "B4444BB": Decimal(0),
    })
    await fx.debt_refresh.refresh()

    # --- "restart" ---
    fx = fx.reopen()
    try:
        rows = fx.debt_refresh.list_candidates()
        assert [row.car_number for row in rows] == ["A3333AA"]

        checked_plates: list[str] = []
        real_check_service = _make_per_plate_check_service({"A3333AA": Decimal(700)})
        original_check = real_check_service.check

        async def _spy(plate, **kwargs):
            checked_plates.append(plate)
            return await original_check(plate, **kwargs)

        real_check_service.check = _spy
        fx.debt_refresh._check_service = real_check_service

        outcome = await fx.debt_refresh.refresh()

        assert outcome.checked == 1
        assert checked_plates == ["A3333AA"]
    finally:
        fx.close()


# ---- FIX 3: inter-car delay (задача "reduce Turkey OCR memory
# pressure" TESTS п.10-12) ----


class _SleepLog:
    """Записывает КАЖДЫЙ await sleep(...) — не ждёт реально ни секунды."""

    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


async def test_debt_refresh_has_2_second_delay_between_different_cars():
    fx = _Fixture()
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="BB002BB")
    fx.add_car(telegram_user_id=3, car_number="CC003CC")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(100))
    await fx.seed(telegram_user_id=2, plate="BB002BB", amount=Decimal(200))
    await fx.seed(telegram_user_id=3, plate="CC003CC", amount=Decimal(300))

    sleep_log = _SleepLog()
    fx.debt_refresh = TurkeyDebtRefreshService(
        fx.garage, fx.runs, fx.check_service, fx.statistics, sleep=sleep_log,
    )

    outcome = await fx.debt_refresh.refresh()

    assert outcome.checked == 3
    # Ровно 2 паузы по 2.0 сек — между car1-car2 и car2-car3.
    assert sleep_log.calls == [2.0, 2.0]


async def test_debt_refresh_no_trailing_delay_after_last_car():
    fx = _Fixture()
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(100))

    sleep_log = _SleepLog()
    fx.debt_refresh = TurkeyDebtRefreshService(
        fx.garage, fx.runs, fx.check_service, fx.statistics, sleep=sleep_log,
    )

    await fx.debt_refresh.refresh()

    assert sleep_log.calls == []  # единственная машина — вообще без паузы


async def test_one_failed_car_does_not_permanently_hold_lock_or_break_refresh():
    """Один ERROR-автомобиль не должен ни остановить refresh для
    остальных, ни оставить что-либо (lock/delay-состояние) сломанным для
    следующего вызова refresh()."""
    fx = _Fixture()
    fx.add_car(telegram_user_id=1, car_number="AA001AA")
    fx.add_car(telegram_user_id=2, car_number="BB002BB")
    await fx.seed(telegram_user_id=1, plate="AA001AA", amount=Decimal(100))
    await fx.seed(telegram_user_id=2, plate="BB002BB", amount=Decimal(200))

    # Все ТРИ провайдера падают transport_error -> overall_status=ERROR
    # (не PARTIAL) -> предыдущее достоверное состояние (100/200) остаётся
    # НЕТРОНУТЫМ (см. модульный докстрок) -> обе машины остаются
    # candidates для follow-up refresh ниже.
    fx.debt_refresh._check_service = _make_check_service(
        gib_error=True, avrasya_error=True, kgm_error=True,
    )
    sleep_log = _SleepLog()
    fx.debt_refresh = TurkeyDebtRefreshService(
        fx.garage, fx.runs, fx.debt_refresh._check_service, fx.statistics, sleep=sleep_log,
    )

    outcome = await fx.debt_refresh.refresh()

    assert outcome.checked == 2
    assert outcome.failed == 2  # обе машины делят один и тот же (сломанный) check_service
    assert sleep_log.calls == [2.0]  # пауза между двумя машинами всё равно произошла

    # Follow-up refresh на том же instance не виснет и не блокируется.
    assert fx.debt_refresh.is_in_progress() is False
    fx.debt_refresh._check_service = _make_check_service(gib=Decimal(50))
    outcome2 = await fx.debt_refresh.refresh()
    assert outcome2.checked == 2
