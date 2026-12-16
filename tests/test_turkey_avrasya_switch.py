"""
Выключатель автоматических проверок Avrasya (TURKEY_AVRASYA_CHECKS,
reader/turkey_bot/avrasya/switch.py). Решение владельца 16.12.2026: пока ATAŞ
письменно не согласует автоматизированный доступ, бот не отправляет на Avrasya
ни одного автоматического запроса, даже если географическое ограничение
снимут; включает только явное "on".

- Разбор значения: только "on" включает; пусто, off или переменная не задана —
  выключено; неизвестное значение — выключено и одно WARNING при старте.
- Выключено: фабрика Avrasya не вызывается ни в одном режиме (ручная
  проверка, плановый проход 21:00, его повтор, обновление менеджера) — ERROR
  "disabled", пауза после ошибок соединения не трогается, GİB и KGM как
  обычно. Включено — как раньше (пауза PR #97).
- main.py и тестовый клон передают разобранное значение.
- Тексты: своя строка «⏸ проверка временно приостановлена», не «сайт не
  отвечает» и не «задолженностей нет»; итог и последние известные данные —
  как у любой непроверенной службы.
- Мониторинг: без уведомлений, без повтора и без «погашено».

Без сети: фабрика Avrasya при выключенном выключателе падает при вызове,
включённая — httpx.MockTransport; GİB и KGM — фейки; SQLite — tmp_path.
"""

import logging
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402
from telethon.extensions import markdown  # noqa: E402
from telethon.helpers import add_surrogate, del_surrogate  # noqa: E402
from telethon.tl.types import MessageEntityBold  # noqa: E402

import reader.turkey_bot.avrasya.session as avrasya_session  # noqa: E402
import reader.turkey_bot.main as prod_main  # noqa: E402
import reader.turkey_bot_test.main as test_main  # noqa: E402
import reader.turkey_bot_test.unified.check_service as clone_check_service  # noqa: E402
from reader.turkey_bot import texts  # noqa: E402
from reader.turkey_bot.avrasya.availability import (  # noqa: E402
    FAILURE_THRESHOLD,
    PAUSE_SECONDS,
    AvrasyaAvailability,
)
from reader.turkey_bot.avrasya.session import AvrasyaTransportError  # noqa: E402
from reader.turkey_bot.avrasya.switch import (  # noqa: E402
    AVRASYA_CHECKS_ENV,
    avrasya_checks_enabled_from_env,
    resolve_avrasya_checks,
)
from reader.turkey_bot.conversation import ConversationController  # noqa: E402
from reader.turkey_bot.debt_refresh_service import TurkeyDebtRefreshService  # noqa: E402
from reader.turkey_bot.gib.daily_queue import GibCheckQueue, GibDailyBudget  # noqa: E402
from reader.turkey_bot.gib.models import CaptchaChallenge, GibSubmitOutcome  # noqa: E402
from reader.turkey_bot.kgm.models import KgmCaptchaChallenge, KgmSubmitOutcome  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.unified import check_service  # noqa: E402
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import (  # noqa: E402
    DebtItem,
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt  # noqa: E402
from reader.turkey_bot_test.avrasya.session import (  # noqa: E402
    AvrasyaTransportError as CloneAvrasyaTransportError,
)
from reader.turkey_bot_test.kgm.session import KgmTransportError as CloneKgmTransportError  # noqa: E402
from tests.test_turkey_avrasya_fast_fail import (  # noqa: E402
    _CAPTCHA_URL,
    _PAGE_URL,
    _QUERY_URL,
    _answering,
    _Avrasya,
    _connect_timeout,
)
from tests.test_turkey_gib_daily_queue import _Repos  # noqa: E402

_PLATE = "ZZ9999TST"
_OWNER = 1001      # своя проверка 07.12 (обновление менеджера): Avrasya/KGM ответили
_STRANGER = 1002   # добавил тот же номер, чужих проверок не видит
_MANAGER = 1009    # manager/trusted

# 07.12.2026 09:30 UTC = 12:30 по Стамбулу — последняя успешная проверка Avrasya.
_SEEN_AT = datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)
# 16.12.2026 10:00 UTC = 13:00 по Стамбулу — время проверок в этих тестах.
_NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
# 16.12.2026 18:00 UTC = 21:00 по Стамбулу — плановый проход.
_PASS_AT = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)

_SWITCH_LOGGER = "reader.turkey_bot.avrasya.switch"
_AVAILABILITY_LOGGER = "reader.turkey_bot.avrasya.availability"
_ENABLED_LOG = "✔ Turkey Avrasya: автоматические проверки включены (TURKEY_AVRASYA_CHECKS=on)"
_DISABLED_LOG = (
    "Turkey Avrasya: автоматические проверки ВЫКЛЮЧЕНЫ (TURKEY_AVRASYA_CHECKS=off) — "
    "бот не отправляет запросы на avrasyatuneli.com"
)
_MISCONFIGURED_LOG = (
    "Turkey Avrasya: TURKEY_AVRASYA_CHECKS — неизвестное значение (ожидается on или off), "
    "автоматические проверки ВЫКЛЮЧЕНЫ — бот не отправляет запросы на avrasyatuneli.com"
)

_GIB = "🚔 GİB (Штрафы)"
_AVRASYA = "🚇 Avrasya (Тунели)"
_KGM = "🛣 KGM (Платные дороги, включая тунели)"
_PAUSED_LINE = f"{_AVRASYA} — ⏸ проверка временно приостановлена"
_SITE_DOWN_LINE = f"{_AVRASYA} — ⚠️ временно не удалось проверить: сайт не отвечает"
_AVRASYA_LAST_DEBT = "⚠️ Avrasya: последняя известная задолженность 120 ₺, проверка 07.12.2026"
_AVRASYA_DETAIL = "Проезд без оплаты\nК оплате: 120 ₺"
_NOTE_OFF_NONE = (
    "ℹ️ GİB в ручной проверке не запрашивается: он проверяется автоматически раз в день (21:00 по времени "
    "Турции) по очереди — только для автомобилей с включённым мониторингом. Мониторинг этого автомобиля "
    "выключен, поэтому сохранённых данных GİB нет. Включите мониторинг кнопкой ниже."
)

# Все режимы, в которых бот запрашивает Avrasya (production): ручная проверка
# и обновление менеджера — без GİB; плановый проход — со всеми или без GİB
# (номер вне очереди GİB); повтор через 5 минут — только упавшие провайдеры.
_MODES = [
    pytest.param("manual", ("avrasya", "kgm"), id="manual_without_gib"),
    pytest.param("manual", None, id="manual_all"),
    pytest.param("scheduled", None, id="scheduled_all"),
    pytest.param("scheduled", ("avrasya", "kgm"), id="scheduled_without_gib"),
    pytest.param("scheduled_retry", ("avrasya",), id="scheduled_retry_avrasya"),
    pytest.param("scheduled_retry", ("avrasya", "kgm"), id="scheduled_retry_both"),
]


@pytest.fixture(autouse=True)
def _fast_and_fixed_time(monkeypatch):
    # 1,5 с между запросами Avrasya и полный gc.collect() после проверки к
    # этим тестам не относятся; время проверки — фиксированное.
    monkeypatch.setattr(avrasya_session, "_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(check_service.gc, "collect", lambda: 0)
    monkeypatch.setattr(check_service, "_now", lambda: _NOW)


# ---- Фейки провайдеров ----

class _Closeable:
    async def aclose(self):
        pass


class _ForbiddenAvrasya:
    """Фабрика Avrasya, которую нельзя вызывать. Исключение внутри check()
    стало бы ERROR "internal_error", поэтому вызовы ещё и считаются."""

    def __init__(self):
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        raise AssertionError("TURKEY_AVRASYA_CHECKS выключен, а фабрика Avrasya вызвана")


class _Gib:
    def __init__(self):
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        return _Closeable(), self

    async def start(self):
        return CaptchaChallenge(image_id="cid", image_png=b"GIB")

    async def refresh_captcha(self):
        return await self.start()

    async def submit(self, *, plate, image_id, captcha_code):
        return GibSubmitOutcome(kind="no_debt", messages=(), raw_data=None)


class _Kgm:
    """KGM отвечает: долг amount (0 — задолженности нет)."""

    def __init__(self, amount=Decimal(0)):
        self._amount = amount
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        return _Closeable(), self

    async def start(self):
        return KgmCaptchaChallenge(image_png=b"KGM")

    async def refresh_captcha(self):
        return await self.start()

    async def submit(self, *, plate, captcha_code):
        kind = "has_debt" if self._amount else "no_debt"
        return KgmSubmitOutcome(kind=kind, kgm_total=self._amount, yid_total=Decimal(0), grand_total=self._amount)


class _Captcha:
    def __init__(self):
        self.providers: list[str] = []

    async def resolve(self, *, provider, image_png):
        self.providers.append(provider)
        return "ABCDE"


class _Bot:
    """Настоящий UnifiedTurkeyCheckService с фейковыми провайдерами."""

    def __init__(self, *, avrasya=None, kgm_amount=Decimal(0), availability=None, **switch):
        self.avrasya = avrasya if avrasya is not None else _ForbiddenAvrasya()
        self.gib = _Gib()
        self.kgm = _Kgm(kgm_amount)
        self.captcha = _Captcha()
        self.service = UnifiedTurkeyCheckService(
            self.gib.factory, self.avrasya.factory, self.kgm.factory,
            captcha_resolver=self.captcha, avrasya_availability=availability, **switch,
        )


def _disabled_bot(**kwargs):
    return _Bot(avrasya_enabled=False, **kwargs)


class _MonotonicClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _WatchedAvailability(AvrasyaAvailability):
    """Пауза Avrasya, которая запоминает каждое обращение к себе."""

    def __init__(self, clock):
        super().__init__(clock=clock)
        self.calls: list[str] = []

    def allows_attempt(self):
        self.calls.append("allows_attempt")
        return super().allows_attempt()

    def note_answered(self):
        self.calls.append("note_answered")
        super().note_answered()

    def note_error(self, exc):
        self.calls.append("note_error")
        super().note_error(exc)


def _connection_failure():
    """Как session.py: AvrasyaTransportError из httpx.ConnectTimeout."""
    error = AvrasyaTransportError("connect timeout")
    error.__cause__ = httpx.ConnectTimeout("timed out", request=httpx.Request("GET", _PAGE_URL))
    return error


# ---- Результаты провайдеров и история ----

def _ok(name, amount=Decimal(0), *, at=_NOW):
    status = ProviderStatus.HAS_DEBT if amount else ProviderStatus.NO_DEBT
    items = (DebtItem(reference=None, amount=amount, description=_AVRASYA_DETAIL),) if amount else ()
    return ProviderCheckResult(
        provider=name, status=status, debt_count=1 if amount else 0, principal_amount=amount,
        penalty_amount=Decimal(0), total_amount=amount, items=items, error_type=None, checked_at=at,
    )


def _failed(name, error_type, *, at=_NOW):
    return ProviderCheckResult(
        provider=name, status=ProviderStatus.ERROR, debt_count=0, principal_amount=None,
        penalty_amount=None, total_amount=Decimal(0), items=(), error_type=error_type, checked_at=at,
    )


def _unified(*providers, at=_NOW):
    return UnifiedCheckResult(
        plate=_PLATE, started_at=at, finished_at=at, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers), providers=providers,
    )


def _seed_history(repos, user_id, *, avrasya=Decimal(0), kgm=Decimal(0), initiator="manager_refresh"):
    """Проверка 07.12.2026, в которой Avrasya и KGM ответили (без GİB)."""
    run_id = repos.runs.save(
        _unified(_ok("avrasya", avrasya, at=_SEEN_AT), _ok("kgm", kgm, at=_SEEN_AT), at=_SEEN_AT),
        telegram_user_id=user_id, telegram_chat_id=user_id, initiator=initiator,
    )
    return repos.runs.provider_result_ids_for_run(run_id)


def _seen(runs, user_id):
    return dict(runs._conn.execute(
        "SELECT provider, provider_result_id FROM turkey_seen_provider_results WHERE telegram_user_id = ? AND plate = ?",
        (user_id, _PLATE),
    ).fetchall())


def _controller(repos, service, *, trusted=()):
    return ConversationController(
        repos.states, repos.garage, repos.runs, repos.subscriptions, repos.statistics, service,
        trusted_operator_user_ids=frozenset(trusted), gib_scheduled_only=True,
    )


async def _check_now(controller, car, user_id):
    return await controller.handle_car_action("check", car.id, chat_id=user_id, telegram_user_id=user_id)


async def _search(controller, query):
    await controller.handle_text(texts.SEARCH_LABEL, chat_id=_MANAGER, telegram_user_id=_MANAGER)
    return await controller.handle_text(query, chat_id=_MANAGER, telegram_user_id=_MANAGER)


def _switch_logs(caplog):
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == _SWITCH_LOGGER]


# ---- Разбор значения ----

@pytest.mark.parametrize("env", [
    {}, {AVRASYA_CHECKS_ENV: ""}, {AVRASYA_CHECKS_ENV: "   "}, {AVRASYA_CHECKS_ENV: "off"},
    {AVRASYA_CHECKS_ENV: "OFF"}, {AVRASYA_CHECKS_ENV: " Off "},
], ids=["unset", "empty", "spaces", "off", "OFF", "spaced_Off"])
def test_unset_empty_and_off_keep_automated_checks_off(env):
    switch = resolve_avrasya_checks(env)
    assert switch.state == "off"
    assert switch.enabled is False


@pytest.mark.parametrize("value", ["on", " on ", "On", "ON", "\ton\n"])
def test_only_on_enables_automated_checks(value):
    switch = resolve_avrasya_checks({AVRASYA_CHECKS_ENV: value})
    assert switch.state == "on"
    assert switch.enabled is True


@pytest.mark.parametrize("value", [
    "1", "true", "yes", "enabled", "enable", "o n", "onn", "of", "on;", "оn",  # "оn" — кириллическая «о»
])
def test_unknown_values_never_enable_and_are_reported_as_misconfigured(value):
    switch = resolve_avrasya_checks({AVRASYA_CHECKS_ENV: value})
    assert switch.state == "misconfigured"
    assert switch.enabled is False


def test_only_the_switch_variable_itself_counts():
    env = {"TURKEY_KGM_ROUTE": "on", "TURKEY_AVRASYA_CHECK": "on", "AVRASYA_CHECKS": "on"}
    assert AVRASYA_CHECKS_ENV == "TURKEY_AVRASYA_CHECKS"
    assert resolve_avrasya_checks(env).enabled is False


@pytest.mark.parametrize("env, enabled, logs", [
    pytest.param({AVRASYA_CHECKS_ENV: "on"}, True, [(logging.INFO, _ENABLED_LOG)], id="on"),
    pytest.param({AVRASYA_CHECKS_ENV: "off"}, False, [(logging.INFO, _DISABLED_LOG)], id="off"),
    pytest.param({}, False, [(logging.INFO, _DISABLED_LOG)], id="unset"),
    pytest.param({AVRASYA_CHECKS_ENV: "true"}, False, [(logging.WARNING, _MISCONFIGURED_LOG)], id="unknown"),
])
def test_one_startup_line_says_whether_the_bot_requests_avrasya(caplog, env, enabled, logs):
    caplog.set_level(logging.DEBUG, logger=_SWITCH_LOGGER)
    assert avrasya_checks_enabled_from_env(env) is enabled
    assert _switch_logs(caplog) == logs


def test_the_warning_never_echoes_the_unknown_value(caplog):
    caplog.set_level(logging.DEBUG, logger=_SWITCH_LOGGER)
    avrasya_checks_enabled_from_env({AVRASYA_CHECKS_ENV: "secret-looking-value"})
    assert "secret-looking-value" not in caplog.text


# ---- Выключено: ни одного запроса к Avrasya ----

@pytest.mark.parametrize("mode, providers", _MODES)
async def test_disabled_avrasya_is_never_requested_in_any_mode(mode, providers):
    bot = _disabled_bot()

    result = await bot.service.check(_PLATE, max_attempts=35, mode=mode, providers=providers)

    avrasya = result.provider_result("avrasya")
    assert (avrasya.status, avrasya.error_type) == (ProviderStatus.ERROR, "disabled")
    assert (avrasya.debt_count, avrasya.total_amount, avrasya.items) == (0, Decimal(0), ())
    assert bot.avrasya.factory_calls == 0
    assert "avrasya" not in bot.captcha.providers
    # GİB и KGM этой же проверки — как обычно.
    wanted = providers or ("gib", "avrasya", "kgm")
    assert bot.gib.factory_calls == int("gib" in wanted)
    assert bot.kgm.factory_calls == int("kgm" in wanted)
    for name in wanted:
        if name != "avrasya":
            assert result.provider_result(name).status == ProviderStatus.NO_DEBT
    # Не «долга нет»: без ответивших провайдеров — ERROR, с ними — PARTIAL.
    expected = OverallStatus.ERROR if wanted == ("avrasya",) else OverallStatus.PARTIAL
    assert result.overall_status == expected
    assert result.total_amount == 0


@pytest.mark.parametrize("value", [False, None, 0, 1, "on", "off"])
async def test_only_an_explicit_true_enables_requests_in_the_service(value):
    bot = _Bot(avrasya_enabled=value)

    result = await bot.service.check(_PLATE, max_attempts=1, mode="manual", providers=("avrasya",))

    assert result.provider_result("avrasya").error_type == "disabled"
    assert bot.avrasya.factory_calls == 0


async def test_disabled_checks_never_touch_the_connection_pause(caplog):
    clock = _MonotonicClock()
    availability = _WatchedAvailability(clock)
    for _ in range(FAILURE_THRESHOLD):  # пауза открыта ещё до выключения
        availability.note_error(_connection_failure())
    availability.calls.clear()
    remaining = availability.remaining_pause_seconds()
    assert remaining == PAUSE_SECONDS
    bot = _disabled_bot(availability=availability)
    caplog.set_level(logging.DEBUG)
    caplog.clear()  # строка об открытии паузы выше — не из этого теста

    for mode in ("manual", "scheduled", "scheduled_retry"):
        await bot.service.check(_PLATE, max_attempts=35, mode=mode)
    assert availability.calls == []
    assert availability.consecutive_failures == FAILURE_THRESHOLD
    assert availability.remaining_pause_seconds() == remaining

    clock.advance(PAUSE_SECONDS)  # пауза истекла — пробной попытки всё равно нет
    result = await bot.service.check(_PLATE, max_attempts=35, mode="manual")

    assert result.provider_result("avrasya").error_type == "disabled"
    assert availability.calls == []
    assert availability.consecutive_failures == FAILURE_THRESHOLD
    assert bot.avrasya.factory_calls == 0
    assert not [r for r in caplog.records if r.name == _AVAILABILITY_LOGGER]
    assert "result=paused" not in caplog.text


async def test_each_disabled_check_logs_one_info_line_without_the_plate(caplog):
    caplog.set_level(logging.DEBUG)
    bot = _disabled_bot()

    await bot.service.check(_PLATE, max_attempts=35, mode="manual", providers=("avrasya", "kgm"))
    await bot.service.check(_PLATE, max_attempts=25, mode="scheduled")
    await bot.service.check(_PLATE, max_attempts=25, mode="scheduled_retry", providers=("avrasya",))

    avrasya_records = [r for r in caplog.records if "avrasya" in r.getMessage().lower()]
    assert [(r.levelno, r.getMessage()) for r in avrasya_records] == [
        (
            logging.INFO,
            f"Turkey unified check attempt: provider=avrasya mode={mode} result=disabled (TURKEY_AVRASYA_CHECKS выключен)",
        )
        for mode in ("manual", "scheduled", "scheduled_retry")
    ]
    assert all(_PLATE not in r.getMessage() for r in avrasya_records)


# ---- Включено: как раньше ----

@pytest.mark.parametrize("switch", [{}, {"avrasya_enabled": True}], ids=["default", "on"])
async def test_enabled_checks_are_unchanged_and_the_connection_pause_still_opens(caplog, switch):
    caplog.set_level(logging.INFO)
    avrasya = _Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD)
    bot = _Bot(avrasya=avrasya, availability=AvrasyaAvailability(clock=_MonotonicClock()), **switch)

    for expected_calls in range(1, FAILURE_THRESHOLD + 1):
        result = await bot.service.check(_PLATE, max_attempts=35, mode="manual")
        assert result.provider_result("avrasya").error_type == "transport_error"
        assert avrasya.factory_calls == expected_calls
    paused = await bot.service.check(_PLATE, max_attempts=35, mode="manual")

    assert paused.provider_result("avrasya").error_type == "transport_error"
    assert avrasya.factory_calls == FAILURE_THRESHOLD  # пауза PR #97: ни клиента, ни запроса
    assert avrasya.requests == [_PAGE_URL] * FAILURE_THRESHOLD
    assert "result=paused" in caplog.text
    assert "result=disabled" not in caplog.text


@pytest.mark.parametrize("switch", [{}, {"avrasya_enabled": True}], ids=["default", "on"])
async def test_enabled_avrasya_is_requested_and_answers_as_before(switch):
    avrasya = _Avrasya(_answering())
    bot = _Bot(avrasya=avrasya, **switch)

    result = await bot.service.check(_PLATE, max_attempts=35, mode="manual", providers=("avrasya", "kgm"))

    assert avrasya.factory_calls == 1
    assert avrasya.requests == [_PAGE_URL, _CAPTCHA_URL, _QUERY_URL]
    assert bot.captcha.providers.count("avrasya") == 1
    assert result.provider_result("avrasya").status == ProviderStatus.NO_DEBT
    assert result.overall_status == OverallStatus.NO_DEBT


# ---- Подключение в main.py и в тестовом клоне ----

class _StopStartup(Exception):
    """Создание TelegramClient — дальше старт для этих тестов не нужен."""


def _stop_before_telegram(*_args, **_kwargs):
    raise _StopStartup()


def _fake_settings(tmp_path):
    return SimpleNamespace(
        app=SimpleNamespace(log_level="INFO", users_db_file=tmp_path / "users.db"),
        ocr=SimpleNamespace(openai_api_key=None),
        fine_monitor=SimpleNamespace(translation_model="test-model", timezone="Europe/Istanbul", allowed_user_ids=[]),
        public_bot=SimpleNamespace(
            trusted_operator_user_ids=[], payment_help_contact_username="tplgee", support_chat_id=None,
        ),
    )


@pytest.fixture
def startup(monkeypatch, tmp_path):
    """Окружение старта бота без config.yaml, .env, Telegram и сети."""
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    for name in (
        AVRASYA_CHECKS_ENV, "TURKEY_KGM_ROUTE", "TURKEY_KGM_RELAY_URL", "TURKEY_KGM_RELAY_ALLOWED_NETWORK",
        "TURKEY_KGM_RELAY_HMAC_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    for module in (prod_main, test_main):
        monkeypatch.setattr(module, "load_settings", lambda _path: _fake_settings(tmp_path))
        monkeypatch.setattr(module, "setup_logging", lambda _level: None)
        monkeypatch.setattr(module, "read_bot_token", lambda: "test-token")
        monkeypatch.setattr(module, "TelegramClient", _stop_before_telegram)
    monkeypatch.setattr(prod_main, "_SESSION_PATH", tmp_path / "sessions" / "turkeybot")
    monkeypatch.setattr(test_main, "_SESSION_PATH", tmp_path / "sessions" / "turkey_bot_test")
    monkeypatch.setattr(test_main, "_DB_PATH", tmp_path / "turkey_bot_test.db")
    return monkeypatch


def _record_services(monkeypatch, module):
    built = []
    real = module.UnifiedTurkeyCheckService

    def recording(*args, **kwargs):
        service = real(*args, **kwargs)
        built.append((args, kwargs, service))
        return service

    monkeypatch.setattr(module, "UnifiedTurkeyCheckService", recording)
    return built


_STARTUP_CASES = [
    pytest.param("on", True, [(logging.INFO, _ENABLED_LOG)], id="on"),
    pytest.param("off", False, [(logging.INFO, _DISABLED_LOG)], id="off"),
    pytest.param(None, False, [(logging.INFO, _DISABLED_LOG)], id="unset"),
    pytest.param("yes", False, [(logging.WARNING, _MISCONFIGURED_LOG)], id="unknown"),
]


@pytest.mark.parametrize("value, enabled, logs", _STARTUP_CASES)
async def test_production_main_passes_the_switch_to_the_one_check_service(startup, caplog, value, enabled, logs):
    if value is not None:
        startup.setenv(AVRASYA_CHECKS_ENV, value)
    avrasya = _ForbiddenAvrasya()
    startup.setattr(prod_main, "default_avrasya_check_factory", avrasya.factory)
    built = _record_services(startup, prod_main)
    caplog.set_level(logging.DEBUG, logger=_SWITCH_LOGGER)

    with pytest.raises(_StopStartup):
        await prod_main.run()

    [(args, kwargs, service)] = built
    assert kwargs["avrasya_enabled"] is enabled
    assert args[1] == avrasya.factory  # фабрика та же — запрет только в сервисе
    assert _switch_logs(caplog) == logs

    result = await service.check(_PLATE, max_attempts=1, mode="manual", providers=("avrasya",))
    if enabled:
        assert avrasya.factory_calls == 1
    else:
        assert result.provider_result("avrasya").error_type == "disabled"
        assert avrasya.factory_calls == 0


@pytest.mark.parametrize("value, enabled, logs", _STARTUP_CASES)
async def test_the_test_clone_gets_the_same_switch(startup, caplog, value, enabled, logs):
    if value is not None:
        startup.setenv(AVRASYA_CHECKS_ENV, value)
    avrasya = _ForbiddenAvrasya()
    startup.setattr(test_main, "default_avrasya_check_factory", avrasya.factory)
    built = _record_services(startup, test_main)
    caplog.set_level(logging.DEBUG, logger=_SWITCH_LOGGER)

    with pytest.raises(_StopStartup):
        await test_main.run()

    [(args, _kwargs, _service)] = built
    clone_factory = args[1]
    assert _switch_logs(caplog) == logs
    if enabled:
        assert clone_factory == avrasya.factory  # настоящая фабрика клона без изменений
        return

    # Выключено: фабрика без сети, каждая попытка — ошибка связи.
    assert clone_factory != avrasya.factory
    client, provider = clone_factory()
    assert not isinstance(client, httpx.AsyncClient)
    for attempt in (provider.start(), provider.refresh_captcha(), provider.submit(plate=_PLATE, captcha_code="X")):
        with pytest.raises(CloneAvrasyaTransportError):
            await attempt
    await client.aclose()

    # Собственный check_service клона: Avrasya — ERROR, не «долга нет».
    class _CloneKgmDown:
        async def start(self):
            raise CloneKgmTransportError("down")

    clone_service = clone_check_service.UnifiedTurkeyCheckService(
        clone_check_service.default_gib_check_factory, clone_factory, lambda: (_Closeable(), _CloneKgmDown()),
        captcha_resolver=_Captcha(),
    )
    result = await clone_service.check(_PLATE)
    assert (result.provider_result("avrasya").status, result.provider_result("avrasya").error_type) == (
        ProviderStatus.ERROR, "transport_error",
    )
    assert avrasya.factory_calls == 0


# ---- Тексты ----

def test_disabled_avrasya_has_its_own_line_with_the_existing_display_name():
    assert texts.AVRASYA_DISABLED_LINE == "⏸ проверка временно приостановлена"
    assert texts._UNIFIED_PROVIDER_DISPLAY["avrasya"] == _AVRASYA

    text = texts.format_unified_check_result(_unified(_ok("gib"), _failed("avrasya", "disabled"), _ok("kgm")))

    avrasya_lines = [line for line in text.split("\n") if line.startswith(_AVRASYA)]
    assert avrasya_lines == [_PAUSED_LINE]
    for wording in ("сайт не отвечает", "задолженност", "не удалось проверить"):
        assert wording not in avrasya_lines[0]
    assert "disabled" not in text


def test_disabled_is_avrasya_only_wording():
    """Код "disabled" бывает только у Avrasya; у другого провайдера он
    остался бы обычной строкой без причины — и тоже без кода."""
    text = texts.format_unified_check_result(_unified(_failed("gib", "disabled"), _ok("avrasya"), _ok("kgm")))
    assert f"{_GIB} — ⚠️ временно не удалось проверить" in text.split("\n")
    assert "приостановлена" not in text and "disabled" not in text


_LAST_KNOWN_AVRASYA = ProviderResultAt(result=_ok("avrasya", Decimal("120.00"), at=_SEEN_AT), finished_at=_SEEN_AT)
_SAVED_GIB = ProviderResultAt(result=_ok("gib", Decimal("500.00"), at=_SEEN_AT), finished_at=_SEEN_AT)


@pytest.mark.parametrize("others, kwargs", [
    pytest.param((_ok("gib"), _ok("kgm")), {}, id="gib_and_kgm_answer"),
    pytest.param((_ok("gib"), _ok("kgm", Decimal("386.00"))), {}, id="kgm_debt"),
    pytest.param((_failed("gib", "daily_quota"), _failed("kgm", "transport_error")), {}, id="nobody_answers"),
    pytest.param((_ok("kgm", Decimal("386.00")),), {"gib_not_requested": True}, id="manual_without_gib"),
    pytest.param(
        (_ok("kgm", Decimal("386.00")),), {"gib_not_requested": True, "saved_gib": _SAVED_GIB},
        id="manual_with_saved_gib",
    ),
    pytest.param(
        (_ok("kgm"),), {"gib_not_requested": True, "last_known": {"avrasya": _LAST_KNOWN_AVRASYA}},
        id="owner_with_last_known",
    ),
])
def test_everything_but_the_avrasya_line_is_the_same_as_for_any_other_avrasya_error(others, kwargs):
    """Итог, «не означает, что задолженности нет», последние известные данные
    и подвал — ровно как у сегодняшней ошибки Avrasya."""
    def render(avrasya):
        providers = tuple(sorted((*others, avrasya), key=lambda p: ("gib", "avrasya", "kgm").index(p.provider)))
        return texts.format_unified_check_result(_unified(*providers), **kwargs)

    disabled = render(_failed("avrasya", "disabled"))
    site_down = render(_failed("avrasya", "transport_error"))

    assert disabled.replace(_PAUSED_LINE, _SITE_DOWN_LINE) == site_down
    lines = disabled.split("\n")
    assert lines.count(_PAUSED_LINE) == 1
    assert lines.count(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == 1
    assert lines[2] in ("Итоговая сумма не определена", "Итоговая сумма может быть неполной")
    assert not any(line.startswith("Итого:") for line in lines)
    avrasya_lines = [line for line in lines if line.startswith(_AVRASYA)]
    assert _PAUSED_LINE in avrasya_lines
    assert not any("сайт не отвечает" in line or "задолженностей нет" in line for line in avrasya_lines)
    assert "disabled" not in disabled


def test_the_paused_line_adds_no_telethon_markup_only_the_plate_is_bold():
    text = texts.format_unified_check_result(
        _unified(_failed("avrasya", "disabled"), _ok("kgm")), gib_not_requested=True,
        last_known={"avrasya": _LAST_KNOWN_AVRASYA},
    )

    plain, entities = markdown.parse(text)

    assert all(isinstance(entity, MessageEntityBold) for entity in entities)
    surrogated = add_surrogate(plain)
    assert [del_surrogate(surrogated[e.offset:e.offset + e.length]) for e in entities] == ["ZZ", "TST"]
    assert _PAUSED_LINE in plain.split("\n")
    assert "**" not in plain and "__" not in plain


async def test_owner_sees_the_paused_line_and_the_last_known_avrasya_debt_never_in_the_total(tmp_path):
    repos = _Repos(tmp_path)
    ids = _seed_history(repos, _OWNER, avrasya=Decimal("120.00"), kgm=Decimal("386.00"))
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    bot = _disabled_bot(kgm_amount=Decimal("386.00"))

    reply = await _check_now(_controller(repos, bot.service), car, _OWNER)

    assert reply.text == "\n".join([
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        "Итоговая сумма может быть неполной",
        f"{_GIB} — ❔ сохранённых данных нет",
        _PAUSED_LINE,
        _AVRASYA_LAST_DEBT,
        f"{_KGM} — 386 ₺",
        texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        texts.LAST_KNOWN_NOTE_LINE,
        _NOTE_OFF_NONE,
        "",
        "Детализация:",
        "",
        f"{_AVRASYA} — последняя известная проверка 07.12.2026, сейчас не подтверждено",
        _AVRASYA_DETAIL,
        "",
        "Проверено: 16.12.2026 13:00",
    ])
    assert bot.avrasya.factory_calls == 0 and bot.gib.factory_calls == 0 and bot.kgm.factory_calls == 1
    # Показанные последние данные — виденные (PR #99): первая плановая
    # проверка не пришлёт тот же долг как новый.
    assert _seen(repos.runs, _OWNER) == {"avrasya": ids["avrasya"]}
    saved = repos.runs.get_latest_for_owner(plate=_PLATE, telegram_user_id=_OWNER)
    assert saved.provider_result("avrasya").error_type == "disabled"
    assert saved.overall_status == OverallStatus.PARTIAL


async def test_a_stranger_gets_the_paused_line_but_no_foreign_last_known_data(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, avrasya=Decimal("120.00"), kgm=Decimal("386.00"))
    car = repos.garage.add_car(telegram_user_id=_STRANGER, car_number=_PLATE)
    bot = _disabled_bot(kgm_amount=Decimal("386.00"))

    reply = await _check_now(_controller(repos, bot.service), car, _STRANGER)

    assert reply.text == "\n".join([
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        "Итоговая сумма может быть неполной",
        f"{_GIB} — ❔ сохранённых данных нет",
        _PAUSED_LINE,
        f"{_KGM} — 386 ₺",
        texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        _NOTE_OFF_NONE,
        "",
        "Проверено: 16.12.2026 13:00",
    ])
    assert "120" not in reply.text and "07.12" not in reply.text
    assert _seen(repos.runs, _STRANGER) == {}
    assert bot.avrasya.factory_calls == 0


async def test_search_shows_the_paused_line_and_the_plate_wide_last_known_data(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, avrasya=Decimal("120.00"))
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    bot = _disabled_bot()
    controller = _controller(repos, bot.service, trusted={_MANAGER})
    await _check_now(controller, car, _OWNER)  # последняя проверка владельца — Avrasya выключена

    reply = await _search(controller, _PLATE)

    lines = reply.text.split("\n")
    paused = lines.index(_PAUSED_LINE)
    assert lines[paused + 1:paused + 5] == [
        _AVRASYA_LAST_DEBT, f"{_KGM} — задолженностей нет", texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        texts.LAST_KNOWN_NOTE_LINE,
    ]
    assert "Итоговая сумма может быть неполной" in lines
    assert "сайт не отвечает" not in reply.text and "disabled" not in reply.text
    assert _seen(repos.runs, _MANAGER) == {}  # Поиск отметок «виденный» не ставит
    assert bot.avrasya.factory_calls == 0


def test_history_never_turns_a_paused_avrasya_into_no_debt():
    run = _unified(_failed("avrasya", "disabled"), _ok("kgm"))
    [message] = texts.format_history_messages(_PLATE, [run])
    assert message.split("\n")[-1] == (
        "16.12 13:00 — без GİB (не запрашивался): частично проверено (0 ₺, не все службы ответили)"
    )
    assert "задолженностей не найдено" not in message and "disabled" not in message


async def test_the_manager_refresh_never_requests_avrasya_and_names_it_in_the_summary(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, kgm=Decimal("386.00"))  # долг KGM — машина в списке задолженности
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    bot = _disabled_bot(kgm_amount=Decimal("386.00"))
    refresh = TurkeyDebtRefreshService(
        repos.garage, repos.runs, bot.service, repos.statistics, inter_car_delay_seconds=0, gib_scheduled_only=True,
    )

    outcome = await refresh.refresh()

    assert (bot.avrasya.factory_calls, bot.gib.factory_calls, bot.kgm.factory_calls) == (0, 0, 1)
    assert outcome.partial_car_numbers == (_PLATE,)
    assert outcome.partial_failed_providers == (("avrasya",),)
    summary = texts.format_debt_refresh_summary(outcome)
    assert (
        f"Частично: {texts.format_plate_for_telegram(_PLATE)} (Avrasya — последняя успешная проверка 07.12.2026)"
        in summary.split("\n")
    )
    assert "сайт не отвечает" not in summary and "disabled" not in summary


# ---- Мониторинг ----

class _Notifier:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


class _FixedCheck:
    def __init__(self, result):
        self._result = result

    async def check(self, plate, **kwargs):
        return self._result


async def test_a_disabled_scheduled_pass_sends_nothing_retries_nothing_and_keeps_the_seen_avrasya_debt(tmp_path):
    repos = _Repos(tmp_path)
    # Подписчику уже пришёл долг Avrasya 120 ₺ (его плановая проверка 07.12).
    _seed_history(repos, _OWNER, avrasya=Decimal("120.00"), initiator="monitoring_21:00")
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.subscriptions.enable(telegram_user_id=_OWNER, telegram_chat_id=_OWNER, plate=_PLATE)
    budget = GibDailyBudget(repos.db, clock=lambda: _PASS_AT)
    queue = GibCheckQueue(repos.db)
    try:
        bot = _disabled_bot()
        notifier = _Notifier()
        monitoring = TurkeyMonitoringService(
            bot.service, repos.runs, repos.subscriptions, notifier,
            gib_queue=queue, gib_budget=budget, clock=lambda: _PASS_AT,
        )

        await monitoring.run_scheduled_batch("21:00")

        assert (bot.avrasya.factory_calls, bot.gib.factory_calls, bot.kgm.factory_calls) == (0, 1, 1)
        assert notifier.sent == []  # ни «новый долг», ни «погашено», ни «изменение»
        later = _PASS_AT + timedelta(hours=1)
        assert not monitoring.has_due_retries(later)  # повтор — только после CAPTCHA
        await monitoring.run_due_retries(later)
        assert (bot.avrasya.factory_calls, bot.kgm.factory_calls) == (0, 1)
        saved = repos.runs.get_latest_for_owner(plate=_PLATE, telegram_user_id=_OWNER)
        assert saved.provider_result("avrasya").error_type == "disabled"
        # База сравнения подписчика — по-прежнему долг 120 ₺: ошибка его не «погасила».
        baseline = repos.runs.get_last_successful_provider_result_for_subscriber(
            _PLATE, "avrasya", telegram_user_id=_OWNER,
        )
        assert (baseline.status, baseline.total_amount) == (ProviderStatus.HAS_DEBT, Decimal("120.00"))

        # Через сутки проверки включены и Avrasya отвечает тем же долгом: ни
        # «новой задолженности», ни «погашено».
        next_pass = _PASS_AT + timedelta(days=1)
        same = _unified(
            _ok("gib", at=next_pass), _ok("avrasya", Decimal("120.00"), at=next_pass), _ok("kgm", at=next_pass),
            at=next_pass,
        )
        await TurkeyMonitoringService(
            _FixedCheck(same), repos.runs, repos.subscriptions, notifier, clock=lambda: next_pass,
        ).run_scheduled_batch("21:00")
        assert notifier.sent == []
    finally:
        budget.close()
        queue.close()
