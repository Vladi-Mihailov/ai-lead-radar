"""
Avrasya без 30-секундных ожиданий: таймаут соединения 5 с и пауза запросов
после повторяющихся ошибок соединения (reader/turkey_bot/avrasya/
availability.py, reader/turkey_bot/unified/check_service.py).
Недоступность Avrasya — ERROR "transport_error", никогда не "долга нет";
GİB и KGM проверяются как обычно. Реальная сеть не используется: Avrasya —
настоящие AvrasyaSession/AvrasyaProvider поверх httpx.MockTransport, GİB и
KGM — фейки, время паузы — фиктивные часы.
"""

import logging
import sys
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402

import reader.turkey_bot.avrasya.session as avrasya_session  # noqa: E402
from reader.turkey_bot.avrasya.availability import (  # noqa: E402
    FAILURE_THRESHOLD,
    PAUSE_SECONDS,
    AvrasyaAvailability,
    is_connection_failure,
    is_site_answer,
)
from reader.turkey_bot.avrasya.provider import AvrasyaProvider  # noqa: E402
from reader.turkey_bot.avrasya.session import (  # noqa: E402
    AvrasyaRateLimitedError,
    AvrasyaSession,
    AvrasyaTransportError,
)
from reader.turkey_bot.gib.models import CaptchaChallenge, GibSubmitOutcome  # noqa: E402
from reader.turkey_bot.gib.session import GibTransportError  # noqa: E402
from reader.turkey_bot.kgm.models import KgmCaptchaChallenge, KgmSubmitOutcome  # noqa: E402
from reader.turkey_bot.kgm.session import KgmTransportError  # noqa: E402
from reader.turkey_bot.unified import check_service  # noqa: E402
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import OverallStatus, ProviderStatus  # noqa: E402

_PAGE_URL = "https://www.avrasyatuneli.com/ihlalli-gecis-odemesi/"
_CAPTCHA_URL = "https://www.avrasyatuneli.com/Captcha.ashx?uid=DebtQueryByPlate"
_QUERY_URL = "https://www.avrasyatuneli.com/api/debt/query"
_JPEG = bytes.fromhex("ffd8ffe000104a4649460001010100480048" + "00" * 20 + "ffd9")
_PLATE = "ZZ9999TST"
_AVRASYA_REQUEST_TIMEOUT = {"connect": 5.0, "read": 30.0, "write": 30.0, "pool": 30.0}
_AVAILABILITY_LOGGER = "reader.turkey_bot.avrasya.availability"
_PAUSE_OPENED_LOG = (
    f"Turkey Avrasya: ошибок соединения подряд — {FAILURE_THRESHOLD}, "
    "запросы к Avrasya приостановлены на 15 мин"
)
_PAUSE_REOPENED_LOG = (
    "Turkey Avrasya: пробная попытка после паузы — снова ошибка соединения, "
    "запросы к Avrasya приостановлены ещё на 15 мин"
)
_TRIAL_LOG = "Turkey Avrasya: пауза истекла — одна пробная попытка"
_PAUSE_LIFTED_LOG = "Turkey Avrasya: сайт снова отвечает, пауза запросов снята"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    # 1,5 с между запросами Avrasya и полный gc.collect() после каждой
    # проверки к этим тестам не относятся — только замедлили бы их.
    monkeypatch.setattr(avrasya_session, "_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(check_service.gc, "collect", lambda: 0)


# ---- avrasyatuneli.com: один шаг сценария на одну настоящую попытку ----

def _connect_timeout(request):
    raise httpx.ConnectTimeout("timed out", request=request)


def _connect_refused(request):
    raise httpx.ConnectError("[Errno 111] Connection refused", request=request)


def _read_timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _answering(*, page_status=200, captcha_type="image/jpeg", query_status=404):
    """Сайт отвечает: страница, картинка CAPTCHA, "нет записи" (404 с пустым
    телом = no_debt); любой ответ можно заменить."""

    def step(request):
        url = str(request.url)
        if url == _PAGE_URL:
            return httpx.Response(page_status, text="<html></html>")
        if url == _CAPTCHA_URL:
            return httpx.Response(200, content=_JPEG, headers={"content-type": captcha_type})
        if url == _QUERY_URL:
            return httpx.Response(query_status, text="")
        raise AssertionError(f"unexpected request to {url}")

    return step


class _Avrasya:
    """Фабрика Avrasya для сервиса: каждый вызов (настоящая попытка) берёт
    следующий шаг сценария; запросы считаются."""

    def __init__(self, *steps):
        self._steps = list(steps)
        self._step = None
        self.factory_calls = 0
        self.requests: list[str] = []

    def factory(self):
        self.factory_calls += 1
        self._step = self._steps.pop(0)
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        return client, AvrasyaProvider(AvrasyaSession(client))

    def _handle(self, request):
        self.requests.append(str(request.url))
        return self._step(request)


class _Closeable:
    async def aclose(self):
        pass


class _Gib:
    def __init__(self, *, down=False):
        self._down = down
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        return _Closeable(), self

    async def start(self):
        if self._down:
            raise GibTransportError("down")
        return CaptchaChallenge(image_id="cid", image_png=b"GIB")

    async def refresh_captcha(self):
        return await self.start()

    async def submit(self, *, plate, image_id, captcha_code):
        return GibSubmitOutcome(kind="no_debt", messages=(), raw_data=None)


class _Kgm:
    def __init__(self, *, down=False):
        self._down = down
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        return _Closeable(), self

    async def start(self):
        if self._down:
            raise KgmTransportError("down")
        return KgmCaptchaChallenge(image_png=b"KGM")

    async def refresh_captcha(self):
        return await self.start()

    async def submit(self, *, plate, captcha_code):
        return KgmSubmitOutcome(kind="no_debt", kgm_total=Decimal(0), yid_total=Decimal(0), grand_total=Decimal(0))


class _Captcha:
    def __init__(self):
        self.providers: list[str] = []

    async def resolve(self, *, provider, image_png):
        self.providers.append(provider)
        return "ABCDE"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _Bot:
    """Один сервис на тест — как в production (reader/turkey_bot/main.py)."""

    def __init__(self, avrasya, *, gib_down=False, kgm_down=False):
        self.clock = _Clock()
        self.avrasya = avrasya
        self.gib = _Gib(down=gib_down)
        self.kgm = _Kgm(down=kgm_down)
        self.captcha = _Captcha()
        self.service = UnifiedTurkeyCheckService(
            self.gib.factory, avrasya.factory, self.kgm.factory,
            captcha_resolver=self.captcha,
            avrasya_availability=AvrasyaAvailability(clock=self.clock),
        )

    async def check(self, *, mode="manual", providers=None):
        return await self.service.check(_PLATE, max_attempts=35, mode=mode, providers=providers)


async def _open_pause(bot):
    for _ in range(FAILURE_THRESHOLD):
        result = await bot.check()
        assert result.provider_result("avrasya").error_type == "transport_error"


# ---- Таймаут соединения 5 с ----

async def test_default_avrasya_factory_sends_the_5_second_connect_timeout_with_every_request(monkeypatch):
    seen: list[tuple[str, dict]] = []

    def handler(request):
        seen.append((str(request.url), request.extensions["timeout"]))
        return _answering()(request)

    real_async_client = httpx.AsyncClient

    def client_with_mock_transport(**kwargs):
        return real_async_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(check_service.httpx, "AsyncClient", client_with_mock_transport)

    client, provider = check_service.default_avrasya_check_factory()
    try:
        await provider.start()
        outcome = await provider.submit(plate=_PLATE, captcha_code="ABCDE")
    finally:
        await client.aclose()

    assert client.timeout == httpx.Timeout(30.0, connect=5.0)
    assert outcome.kind == "no_debt"
    assert [url for url, _ in seen] == [_PAGE_URL, _CAPTCHA_URL, _QUERY_URL]
    assert all(timeout == _AVRASYA_REQUEST_TIMEOUT for _, timeout in seen)


async def test_gib_and_kgm_clients_keep_the_30_second_timeout():
    for factory in (check_service.default_gib_check_factory, check_service.default_kgm_check_factory):
        client, _provider = factory()
        try:
            assert client.timeout == httpx.Timeout(30.0)
        finally:
            await client.aclose()


# ---- Пауза после ошибок соединения ----

@pytest.mark.parametrize("failure", [_connect_timeout, _connect_refused], ids=["connect_timeout", "connect_error"])
async def test_three_connection_failures_pause_avrasya_and_the_next_check_sends_nothing(failure):
    bot = _Bot(_Avrasya(*[failure] * FAILURE_THRESHOLD))

    for expected_calls in range(1, FAILURE_THRESHOLD + 1):
        result = await bot.check()
        avrasya = result.provider_result("avrasya")
        assert (avrasya.status, avrasya.error_type) == (ProviderStatus.ERROR, "transport_error")
        assert bot.avrasya.factory_calls == expected_calls
    assert bot.avrasya.requests == [_PAGE_URL] * FAILURE_THRESHOLD

    paused = await bot.check()

    avrasya = paused.provider_result("avrasya")
    assert (avrasya.status, avrasya.error_type) == (ProviderStatus.ERROR, "transport_error")
    assert avrasya.total_amount == 0 and avrasya.items == ()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD  # ни клиента, ни запроса
    assert len(bot.avrasya.requests) == FAILURE_THRESHOLD
    assert "avrasya" not in bot.captcha.providers
    # GİB и KGM этой же проверки — как обычно.
    assert bot.gib.factory_calls == bot.kgm.factory_calls == FAILURE_THRESHOLD + 1
    assert paused.provider_result("gib").status == ProviderStatus.NO_DEBT
    assert paused.provider_result("kgm").status == ProviderStatus.NO_DEBT
    assert paused.overall_status == OverallStatus.PARTIAL


async def test_the_pause_covers_every_mode_and_a_retry_of_avrasya_alone():
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD))
    await _open_pause(bot)

    for mode in ("manual", "scheduled", "scheduled_retry"):
        result = await bot.check(mode=mode)
        assert result.provider_result("avrasya").error_type == "transport_error"
    # Ручная проверка и обновление менеджера в production — без GİB.
    manual = await bot.check(providers=("avrasya", "kgm"))
    retry = await bot.check(mode="scheduled_retry", providers=("avrasya",))

    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD
    assert manual.overall_status == OverallStatus.PARTIAL
    assert retry.overall_status == OverallStatus.ERROR
    assert retry.total_amount == 0


async def test_after_the_pause_one_real_attempt_and_an_answer_lifts_the_pause():
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD, _answering(), _answering()))
    await _open_pause(bot)

    bot.clock.advance(PAUSE_SECONDS - 1)
    await bot.check()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD  # пауза ещё действует

    bot.clock.advance(1)
    trial = await bot.check()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 1  # ровно одна настоящая попытка
    assert trial.provider_result("avrasya").status == ProviderStatus.NO_DEBT
    assert trial.overall_status == OverallStatus.NO_DEBT

    after = await bot.check()  # пауза снята: обычная попытка
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 2
    assert after.provider_result("avrasya").status == ProviderStatus.NO_DEBT


async def test_a_failed_attempt_after_the_pause_reopens_it_at_once():
    bot = _Bot(_Avrasya(*[_connect_timeout] * (FAILURE_THRESHOLD + 1), _answering()))
    await _open_pause(bot)
    bot.clock.advance(PAUSE_SECONDS)

    trial = await bot.check()
    assert trial.provider_result("avrasya").error_type == "transport_error"
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 1
    assert len(bot.avrasya.requests) == FAILURE_THRESHOLD + 1  # одна попытка — один запрос

    await bot.check()  # новая пауза — без новых FAILURE_THRESHOLD ошибок
    bot.clock.advance(PAUSE_SECONDS - 1)
    await bot.check()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 1

    bot.clock.advance(1)
    recovered = await bot.check()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 2
    assert recovered.provider_result("avrasya").status == ProviderStatus.NO_DEBT


_SITE_ANSWERS = [
    pytest.param(_answering(page_status=503), "transport_error", id="page_503"),
    pytest.param(_answering(page_status=429), "transport_error", id="page_429"),
    pytest.param(_answering(captcha_type="text/html; charset=utf-8"), "transport_error", id="captcha_not_image"),
    pytest.param(_answering(query_status=429), "rate_limited", id="submit_429"),
    pytest.param(_answering(query_status=503), "unexpected", id="submit_503"),
]


@pytest.mark.parametrize(("answer", "error_type"), _SITE_ANSWERS)
async def test_site_errors_never_pause_avrasya(answer, error_type):
    checks = FAILURE_THRESHOLD + 2
    bot = _Bot(_Avrasya(*[answer] * checks))

    for _ in range(checks):
        result = await bot.check()
        avrasya = result.provider_result("avrasya")
        assert (avrasya.status, avrasya.error_type) == (ProviderStatus.ERROR, error_type)

    assert bot.avrasya.factory_calls == checks


@pytest.mark.parametrize(("answer", "error_type"), _SITE_ANSWERS)
async def test_a_site_answer_resets_the_count_of_connection_failures(answer, error_type):
    almost = [_connect_timeout] * (FAILURE_THRESHOLD - 1)
    bot = _Bot(_Avrasya(*almost, answer, *almost, _connect_timeout))

    results = [await bot.check() for _ in range(2 * FAILURE_THRESHOLD - 1)]
    assert results[FAILURE_THRESHOLD - 1].provider_result("avrasya").error_type == error_type
    assert bot.avrasya.factory_calls == 2 * FAILURE_THRESHOLD - 1  # паузы нет

    await bot.check()  # третья ошибка соединения подряд после ответа сайта
    await bot.check()
    assert bot.avrasya.factory_calls == 2 * FAILURE_THRESHOLD


@pytest.mark.parametrize(("answer", "error_type"), _SITE_ANSWERS)
async def test_any_site_answer_after_the_pause_lifts_it(answer, error_type):
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD, answer, *[_connect_timeout] * FAILURE_THRESHOLD))
    await _open_pause(bot)
    bot.clock.advance(PAUSE_SECONDS)

    trial = await bot.check()
    assert trial.provider_result("avrasya").error_type == error_type  # ошибка, но сайт ответил

    for _ in range(FAILURE_THRESHOLD):  # до новой паузы — снова FAILURE_THRESHOLD ошибок подряд
        await bot.check()
    await bot.check()
    assert bot.avrasya.factory_calls == 2 * FAILURE_THRESHOLD + 1


async def test_read_timeouts_are_not_connection_failures():
    checks = FAILURE_THRESHOLD + 2
    bot = _Bot(_Avrasya(*[_read_timeout] * checks))

    for _ in range(checks):
        result = await bot.check()
        assert result.provider_result("avrasya").error_type == "transport_error"

    assert bot.avrasya.factory_calls == checks


async def test_a_read_timeout_breaks_the_series_of_connection_failures():
    almost = [_connect_timeout] * (FAILURE_THRESHOLD - 1)
    bot = _Bot(_Avrasya(*almost, _read_timeout, *almost, _connect_timeout))

    for _ in range(2 * FAILURE_THRESHOLD - 1):
        await bot.check()
    assert bot.avrasya.factory_calls == 2 * FAILURE_THRESHOLD - 1  # паузы нет

    await bot.check()
    await bot.check()
    assert bot.avrasya.factory_calls == 2 * FAILURE_THRESHOLD


async def test_a_read_timeout_after_the_pause_neither_lifts_nor_extends_it():
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD, _read_timeout, _connect_timeout))
    await _open_pause(bot)
    bot.clock.advance(PAUSE_SECONDS)

    await bot.check()  # пробная: таймаут чтения — пауза не снята и не продлена
    await bot.check()  # снова пробная: ошибка соединения — сразу новая пауза
    await bot.check()
    assert bot.avrasya.factory_calls == FAILURE_THRESHOLD + 2


async def test_each_service_has_its_own_pause_by_default():
    failing = _Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD)
    service = UnifiedTurkeyCheckService(_Gib().factory, failing.factory, _Kgm().factory, captcha_resolver=_Captcha())
    for _ in range(FAILURE_THRESHOLD + 1):
        await service.check(_PLATE, max_attempts=35, mode="manual")
    assert failing.factory_calls == FAILURE_THRESHOLD

    answering = _Avrasya(_answering())
    other = UnifiedTurkeyCheckService(_Gib().factory, answering.factory, _Kgm().factory, captcha_resolver=_Captcha())
    result = await other.check(_PLATE, max_attempts=35, mode="manual")

    assert answering.factory_calls == 1
    assert result.provider_result("avrasya").status == ProviderStatus.NO_DEBT


# ---- Недоступность — не "долга нет" ----

async def test_paused_avrasya_with_other_errors_stays_error():
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD), gib_down=True, kgm_down=True)
    await _open_pause(bot)

    paused = await bot.check()

    assert [p.status for p in paused.providers] == [ProviderStatus.ERROR] * 3
    assert paused.overall_status == OverallStatus.ERROR
    assert paused.total_amount == 0


async def test_paused_avrasya_with_kgm_answering_is_partial():
    bot = _Bot(_Avrasya(*[_connect_timeout] * FAILURE_THRESHOLD), gib_down=True)
    await _open_pause(bot)

    paused = await bot.check()

    assert paused.provider_result("avrasya").status == ProviderStatus.ERROR
    assert paused.provider_result("kgm").status == ProviderStatus.NO_DEBT
    assert paused.overall_status == OverallStatus.PARTIAL


# ---- Логи ----

async def test_pause_is_logged_once_per_opening_and_never_with_the_plate(caplog):
    caplog.set_level(logging.DEBUG)
    bot = _Bot(_Avrasya(*[_connect_timeout] * (FAILURE_THRESHOLD + 1), _answering()))

    await _open_pause(bot)
    first_skipped = len(caplog.records)
    for _ in range(3):
        await bot.check()
    skipped_window = caplog.records[first_skipped:]
    bot.clock.advance(PAUSE_SECONDS)
    await bot.check()  # пробная не удалась
    bot.clock.advance(PAUSE_SECONDS)
    await bot.check()  # пробная удалась

    availability = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == _AVAILABILITY_LOGGER]
    assert availability == [
        (logging.WARNING, _PAUSE_OPENED_LOG),
        (logging.INFO, _TRIAL_LOG),
        (logging.WARNING, _PAUSE_REOPENED_LOG),
        (logging.INFO, _TRIAL_LOG),
        (logging.INFO, _PAUSE_LIFTED_LOG),
    ]
    skipped = [r for r in caplog.records if "result=paused" in r.getMessage()]
    assert len(skipped) == 3
    assert all(r.levelno == logging.INFO and "provider=avrasya mode=manual" in r.getMessage() for r in skipped)
    avrasya_while_paused = [r for r in skipped_window if "avrasya" in r.getMessage().lower()]
    assert avrasya_while_paused
    for message in [m for _, m in availability] + [r.getMessage() for r in avrasya_while_paused]:
        assert _PLATE not in message


# ---- Что считается ошибкой соединения и что — ответом сайта ----

def _wrapped(error_cls, cause=None):
    """Как session.py: raise AvrasyaTransportError(...) from исключение httpx."""
    error = error_cls("wrapped")
    error.__cause__ = cause
    return error


def test_connection_failures_and_site_answers_are_told_apart():
    request = httpx.Request("GET", _PAGE_URL)
    connect_timeout = httpx.ConnectTimeout("timed out", request=request)
    connect_error = httpx.ConnectError("refused", request=request)
    read_timeout = httpx.ReadTimeout("timed out", request=request)
    status_503 = httpx.HTTPStatusError("503", request=request, response=httpx.Response(503, request=request))

    assert is_connection_failure(_wrapped(AvrasyaTransportError, connect_timeout))
    assert is_connection_failure(_wrapped(AvrasyaTransportError, connect_error))
    assert not is_connection_failure(_wrapped(AvrasyaRateLimitedError, connect_error))
    assert not is_connection_failure(_wrapped(AvrasyaTransportError, read_timeout))
    assert not is_connection_failure(_wrapped(AvrasyaTransportError, status_503))
    assert not is_connection_failure(connect_timeout)

    assert is_site_answer(AvrasyaRateLimitedError("429"))
    assert is_site_answer(_wrapped(AvrasyaTransportError, status_503))
    assert is_site_answer(AvrasyaTransportError("unexpected content-type"))
    assert not is_site_answer(_wrapped(AvrasyaTransportError, read_timeout))
    assert not is_site_answer(_wrapped(AvrasyaTransportError, connect_timeout))
