"""
Общий ограничитель GİB (reader/turkey_bot/gib/rate_limit.py): паузы между
попытками, Retry-After, пауза после HTTP 429 для всех источников проверок.
HTTP 429 — ERROR "rate_limited", не "долга нет"; сохранённые суммы не
меняются, уведомлений и массовых повторов нет; Avrasya и KGM проверяются
как обычно. Реальная сеть не используется, время — фиктивное.
"""

import base64
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402

from reader.turkey_bot.avrasya.models import AvrasyaCaptchaChallenge, AvrasyaSubmitOutcome  # noqa: E402
from reader.turkey_bot.gib.provider import GibProvider  # noqa: E402
from reader.turkey_bot.gib.rate_limit import (  # noqa: E402
    REASON_BURST,
    REASON_DAILY_QUOTA,
    REASON_REPEATED,
    REASON_RETRY_AFTER,
    GibRateLimiter,
    next_quota_reset,
)
from reader.turkey_bot.gib.session import GibRateLimitedError, GibSession  # noqa: E402
from reader.turkey_bot.kgm.models import KgmCaptchaChallenge, KgmSubmitOutcome  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import (  # noqa: E402
    TurkeyMonitoringSubscriptionRepository,
)
from reader.turkey_bot.texts import (  # noqa: E402
    CATEGORY_UNAVAILABLE_TEXT,
    RESULT_INCOMPLETE_WARNING,
    RESULT_STATUS_HAS_DEBT,
    format_unified_check_details,
    format_unified_check_result,
)
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import ProviderStatus  # noqa: E402
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository  # noqa: E402

# 28.11.2026 18:13:24 UTC — момент реального одиночного 429.
_T0 = datetime(2026, 11, 28, 18, 13, 24, tzinfo=timezone.utc)
_RESET = datetime(2026, 11, 28, 21, 1, tzinfo=timezone.utc)  # 00:00 Стамбула + 60 с запаса
_NO_DEBT_TEXT = "Girdiğiniz plakaya ait borç bulunamadı."


class _Clock:
    def __init__(self, start=_T0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)


def _limiter(clock):
    return GibRateLimiter(clock=clock, sleep=clock.sleep, monotonic=lambda: clock.now.timestamp())


# ---- Ограничитель ----

def test_default_interval_is_ten_seconds():
    """Решение владельца 17.12.2026: 10 с между попытками GİB (было 5 с)."""
    from reader.turkey_bot.gib.rate_limit import MIN_ATTEMPT_INTERVAL_SECONDS

    assert MIN_ATTEMPT_INTERVAL_SECONDS == 10.0
    assert GibRateLimiter()._min_interval == 10.0


async def test_attempts_are_spaced_by_ten_seconds():
    clock = _Clock()
    limiter = _limiter(clock)
    assert await limiter.before_attempt() and clock.sleeps == []
    clock.advance(1.5)
    assert await limiter.before_attempt()
    assert clock.sleeps == [pytest.approx(8.5)]
    clock.advance(12)
    assert await limiter.before_attempt()
    assert clock.sleeps == [pytest.approx(8.5)]


async def test_interval_counts_from_the_end_of_the_previous_attempt():
    """Попытка шла 4 с (страница, CAPTCHA, submit): следующая — через 10 с
    после её конца, а не через 10 с после начала."""
    clock = _Clock()
    limiter = _limiter(clock)
    assert await limiter.before_attempt()
    clock.advance(4)
    limiter.note_attempt_finished()
    clock.advance(3)
    assert await limiter.before_attempt()
    assert clock.sleeps == [pytest.approx(7.0)]
    assert clock.now == _T0 + timedelta(seconds=14)


async def test_retry_after_seconds_is_respected_exactly():
    clock = _Clock()
    limiter = _limiter(clock)
    until, reason = limiter.on_rate_limited("120")
    assert reason == REASON_RETRY_AFTER and until == _T0 + timedelta(seconds=120)
    clock.advance(119)
    assert await limiter.before_attempt() is False
    clock.advance(1)
    assert await limiter.before_attempt() is True


def test_retry_after_http_date_and_cap():
    clock = _Clock()
    until, reason = _limiter(clock).on_rate_limited("Sat, 28 Nov 2026 19:00:00 GMT")
    assert reason == REASON_RETRY_AFTER and until == datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc)
    until, _ = _limiter(clock).on_rate_limited("9999999")
    assert until == _T0 + timedelta(days=1)


@pytest.mark.parametrize("value", [None, "", "<invalid>", "soon"])
def test_missing_or_unreadable_retry_after_falls_back_to_a_short_pause(value):
    clock = _Clock()
    until, reason = _limiter(clock).on_rate_limited(value)
    assert reason == REASON_BURST and until == _T0 + timedelta(seconds=120)


async def test_repeated_429_escalates_120_s_then_15_min_then_istanbul_midnight():
    clock = _Clock()
    limiter = _limiter(clock)
    assert limiter.on_rate_limited(None) == (_T0 + timedelta(seconds=120), REASON_BURST)
    clock.advance(121)
    assert await limiter.before_attempt()
    limiter.note_submit()
    assert limiter.on_rate_limited(None) == (clock.now + timedelta(minutes=15), REASON_REPEATED)
    clock.advance(15 * 60 + 1)
    assert await limiter.before_attempt()
    limiter.note_submit()
    assert limiter.on_rate_limited(None) == (_RESET, REASON_DAILY_QUOTA)


def test_the_429_chain_and_counter_restart_with_the_new_istanbul_day():
    """Review: после суточной паузы первый случайный 429 нового дня — это
    снова короткая пауза, а не ещё одни сутки без GİB."""
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(200):
        limiter.note_submit()
    assert limiter.on_rate_limited(None) == (_RESET, REASON_DAILY_QUOTA)
    clock.now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    limiter.note_submit()
    assert limiter.on_rate_limited(None) == (clock.now + timedelta(seconds=120), REASON_BURST)


def test_small_retry_after_never_shortens_the_rule_pause():
    """Решение владельца 17.12.2026: маленький Retry-After (0, 30 с) не даёт
    немедленного повтора — и для первого 429 пауза не короче 120 с."""
    clock = _Clock()
    limiter = _limiter(clock)
    assert limiter.on_rate_limited("0") == (clock.now + timedelta(seconds=120), REASON_BURST)
    clock.advance(121)
    assert limiter.on_rate_limited("0") == (clock.now + timedelta(minutes=15), REASON_REPEATED)
    clock.advance(15 * 60 + 1)
    assert limiter.on_rate_limited("30") == (_RESET, REASON_DAILY_QUOTA)


def test_first_429_small_retry_after_waits_the_short_pause_and_longer_retry_after_wins():
    clock = _Clock()
    assert _limiter(clock).on_rate_limited("30") == (_T0 + timedelta(seconds=120), REASON_BURST)
    assert _limiter(clock).on_rate_limited("300") == (_T0 + timedelta(seconds=300), REASON_RETRY_AFTER)


def test_retry_after_after_the_quota_is_reached_waits_for_the_reset():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(200):
        limiter.note_submit()
    assert limiter.on_rate_limited("60") == (_RESET, REASON_DAILY_QUOTA)


def test_long_retry_after_wins_over_a_shorter_rule():
    clock = _Clock()
    limiter = _limiter(clock)
    limiter.on_rate_limited(None)
    clock.advance(121)
    assert limiter.on_rate_limited("3600") == (clock.now + timedelta(hours=1), REASON_RETRY_AFTER)


async def test_pacing_uses_a_monotonic_clock_not_the_wall_clock():
    wall = _Clock()
    mono = [1000.0]
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        mono[0] += seconds

    limiter = GibRateLimiter(clock=wall, sleep=sleep, monotonic=lambda: mono[0])
    assert await limiter.before_attempt()
    mono[0] += 11
    wall.advance(-600)  # системные часы перевели назад на 10 минут
    assert await limiter.before_attempt()
    assert sleeps == []


async def test_a_normal_response_resets_the_escalation():
    clock = _Clock()
    limiter = _limiter(clock)
    limiter.on_rate_limited(None)
    clock.advance(121)
    limiter.note_submit()
    limiter.note_not_rate_limited()
    clock.advance(10)
    assert limiter.on_rate_limited(None)[1] == REASON_BURST


def test_429_after_200_submits_today_pauses_until_istanbul_midnight():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(200):
        limiter.note_submit()
    assert limiter.on_rate_limited(None) == (_RESET, REASON_DAILY_QUOTA)


def test_submit_counter_resets_at_istanbul_midnight():
    clock = _Clock(datetime(2026, 11, 28, 20, 59, tzinfo=timezone.utc))
    limiter = _limiter(clock)
    for _ in range(150):
        limiter.note_submit()
    assert limiter.submits_today == 150
    clock.advance(90)  # 21:00:30 UTC = 00:00:30 Стамбула
    assert limiter.submits_today == 0


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 11, 28, 20, 59, 59, tzinfo=timezone.utc), datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)),
    (datetime(2026, 11, 28, 21, 0, 1, tzinfo=timezone.utc), datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)),
    (datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc), datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)),
])
def test_next_quota_reset_is_istanbul_midnight(now, expected):
    assert next_quota_reset(now) == expected


# ---- Сессия: 429 на любом запросе GİB — сигнал ограничения ----

def _captcha_json():
    return {"captchaImgBase64": base64.b64encode(b"PNG-BYTES").decode(), "cid": "cid-1", "messages": None}


@pytest.mark.parametrize("where", ["page", "captcha", "submit"])
async def test_http_429_on_any_gib_request_raises_rate_limited(where):
    def handler(request):
        url = str(request.url)
        is_submit = request.method == "POST"
        is_captcha = url.endswith("/captcha/getnewcaptcha")
        current = "submit" if is_submit else "captcha" if is_captcha else "page"
        if current == where:
            return httpx.Response(429, json={"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]},
                                  headers={"Retry-After": "60"})
        return httpx.Response(200, json=_captcha_json()) if is_captcha else httpx.Response(200, text="<html></html>")

    provider = GibProvider(GibSession(httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    with pytest.raises(GibRateLimitedError) as raised:
        challenge = await provider.start()
        # Тело 429 с текстом "долг не найден" — всё равно ограничение, не "долга нет".
        await provider.submit(plate="ZZ9999TST", image_id=challenge.image_id, captcha_code="abcde")
    assert raised.value.retry_after == "60"


# ---- Полная проверка: GİB, Avrasya и KGM ----

class _Closeable:
    async def aclose(self):
        pass


class _CountingProvider:
    def __init__(self, challenge, outcome):
        self.challenge, self.outcome, self.submits = challenge, outcome, 0

    async def start(self):
        return self.challenge

    async def refresh_captcha(self):
        return self.challenge

    async def submit(self, *, plate, captcha_code):
        self.submits += 1
        return self.outcome


class _FixedCaptcha:
    async def resolve(self, *, provider, image_png):
        return "ABCDE"


def _borclar(amount):
    return {"BORCLAR": [{"KK_BORC": amount, "KK_GECIKMEZAMMI": "0.00", "KK_INDIRIM_MIKTARI": "0.00",
                         "KK_TUTANAKNO": "XX00000001"}], "messages": None}


class _Gib:
    """Сценарий ответов GİB на submit по номеру; страница и CAPTCHA — 200."""

    def __init__(self, answers):
        self.answers = answers  # plate -> list of httpx.Response (по очереди)
        self.submits: list[str] = []
        self.requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if str(request.url).endswith("/captcha/getnewcaptcha"):
            return httpx.Response(200, json=_captcha_json())
        if request.method == "POST":
            plate = json.loads(request.content)["data"]["plaka"]
            self.submits.append(plate)
            return self.answers[plate].pop(0)
        return httpx.Response(200, text="<html></html>")

    def factory(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return client, GibProvider(GibSession(client))


def _service(gib, clock, *, kgm_amount=Decimal(0)):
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
        captcha_resolver=_FixedCaptcha(), gib_rate_limiter=_limiter(clock),
    )
    return service, avrasya, kgm


def _ok(payload):
    return httpx.Response(200, json=payload)


def _too_many(retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return httpx.Response(429, json={"messages": [{"type": "ERROR", "text": "Çok fazla istek."}]}, headers=headers)


_PLATE = "ZZ9999TST"


async def test_manual_check_with_429_shows_the_limit_and_still_checks_avrasya_and_kgm():
    clock = _Clock()
    gib = _Gib({_PLATE: [_too_many()]})
    service, avrasya, kgm = _service(gib, clock, kgm_amount=Decimal("150.00"))

    result = await service.check(_PLATE, max_attempts=35, mode="manual")

    gib_result = result.provider_result("gib")
    assert gib_result.status == ProviderStatus.ERROR and gib_result.error_type == "rate_limited"
    assert result.provider_result("avrasya").status == ProviderStatus.NO_DEBT
    assert result.provider_result("kgm").status == ProviderStatus.HAS_DEBT
    assert gib.submits == [_PLATE]  # без повторов CAPTCHA и без второй попытки
    # Главный экран: штрафы — «не удалось проверить» (не 0 ₺), KGM — как
    # обычно, итог — нижняя граница; причина (ограничение сайта) — в «📋 Подробнее».
    lines = format_unified_check_result(result).split("\n")
    [fines_line] = [line for line in lines if line.startswith("👮 Штрафы ГИБДД Турции")]
    assert fines_line == f"👮 Штрафы ГИБДД Турции — {CATEGORY_UNAVAILABLE_TEXT}"
    assert lines[2] == RESULT_STATUS_HAS_DEBT
    assert "🛣 Платные дороги и мосты — 150 ₺" in lines
    assert "💰 Итого к оплате — не менее 150 ₺" in lines and RESULT_INCOMPLETE_WARNING in lines
    details = format_unified_check_details(result).split("\n")
    fines = details.index(fines_line)
    assert details[fines + 1] == "Причина: сайт временно ограничил число проверок."
    assert "rate_limited" not in "\n".join(details) and "0 ₺" not in fines_line


async def test_during_the_pause_gib_is_not_contacted_and_resumes_with_one_request_after_it():
    clock = _Clock()
    gib = _Gib({_PLATE: [_too_many(), _ok({"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]})]})
    service, avrasya, kgm = _service(gib, clock)
    await service.check(_PLATE, max_attempts=35, mode="manual")
    requests_after_429 = gib.requests

    clock.advance(60)
    paused = await service.check(_PLATE, max_attempts=35, mode="manual")
    assert paused.provider_result("gib").error_type == "rate_limited"
    assert gib.requests == requests_after_429  # ни страницы, ни CAPTCHA, ни submit
    assert avrasya.submits == 2 and kgm.submits == 2

    clock.advance(61)  # короткая пауза 120 с закончилась
    resumed = await service.check(_PLATE, max_attempts=35, mode="manual")
    assert resumed.provider_result("gib").status == ProviderStatus.NO_DEBT
    assert gib.submits == [_PLATE, _PLATE]


async def test_retry_after_from_gib_is_respected_by_the_next_checks():
    clock = _Clock()
    gib = _Gib({_PLATE: [_too_many("600"), _ok(_borclar("3000.00"))]})
    service, _, _ = _service(gib, clock)
    await service.check(_PLATE, max_attempts=35, mode="scheduled")

    clock.advance(599)
    assert (await service.check(_PLATE, max_attempts=35, mode="scheduled")).provider_result("gib").error_type \
        == "rate_limited"
    assert gib.submits == [_PLATE]
    clock.advance(1)
    assert (await service.check(_PLATE, max_attempts=35, mode="scheduled")).provider_result("gib").status \
        == ProviderStatus.HAS_DEBT


async def test_retry_after_zero_does_not_allow_an_immediate_retry():
    clock = _Clock()
    no_debt = _ok({"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]})
    gib = _Gib({_PLATE: [_too_many("0"), no_debt]})
    service, _, _ = _service(gib, clock)
    first = await service.check(_PLATE, max_attempts=35, mode="scheduled")
    assert first.provider_result("gib").error_type == "rate_limited"
    requests_after_429 = gib.requests

    clock.advance(30)
    paused = await service.check(_PLATE, max_attempts=35, mode="scheduled")
    assert paused.provider_result("gib").error_type == "rate_limited"
    assert paused.provider_result("gib").status == ProviderStatus.ERROR  # не "долга нет"
    assert gib.requests == requests_after_429

    clock.advance(91)  # 121 с после 429 — короткая пауза закончилась
    resumed = await service.check(_PLATE, max_attempts=35, mode="scheduled")
    assert resumed.provider_result("gib").status == ProviderStatus.NO_DEBT
    assert gib.submits == [_PLATE, _PLATE]


async def test_gib_attempts_are_paced_across_checks_and_captcha_retries():
    clock = _Clock()
    rejected = {"messages": [{"type": "ERROR",
                              "text": "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."}]}
    gib = _Gib({_PLATE: [_ok(rejected), _ok(_borclar("3000.00")), _ok(_borclar("3000.00"))]})
    service, _, _ = _service(gib, clock)

    await service.check(_PLATE, max_attempts=25, mode="scheduled")  # 2 попытки: отказ CAPTCHA, затем долг
    await service.check(_PLATE, max_attempts=25, mode="scheduled")

    assert gib.submits == [_PLATE] * 3
    assert clock.sleeps == [pytest.approx(10.0), pytest.approx(10.0)]


async def test_every_gib_request_comes_at_least_ten_seconds_after_the_previous_attempt_ended():
    """Запросы GİB идут не мгновенно (здесь каждый — 1 с): между последним
    запросом одной попытки и первым запросом следующей — не меньше 10 с,
    и при повторе после отказа CAPTCHA, и между машинами."""
    clock = _Clock()
    rejected = {"messages": [{"type": "ERROR",
                              "text": "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."}]}
    gib = _Gib({_PLATE: [_ok(rejected), _ok(_borclar("3000.00")), _ok(_borclar("3000.00"))]})
    stamps: list[tuple[str, datetime]] = []
    inner = gib.handler

    def slow_handler(request):
        clock.advance(1)
        kind = "submit" if request.method == "POST" else (
            "captcha" if str(request.url).endswith("/captcha/getnewcaptcha") else "page")
        stamps.append((kind, clock.now))
        return inner(request)

    gib.handler = slow_handler
    service, _, _ = _service(gib, clock)

    await service.check(_PLATE, max_attempts=25, mode="scheduled")  # отказ CAPTCHA, затем долг
    await service.check(_PLATE, max_attempts=25, mode="scheduled")

    assert gib.submits == [_PLATE] * 3
    submit_indexes = [i for i, (kind, _) in enumerate(stamps) if kind == "submit"]
    assert len(submit_indexes) == 3
    for index in submit_indexes[:-1]:
        gap = (stamps[index + 1][1] - stamps[index][1]).total_seconds()
        assert gap >= 10, stamps
    assert stamps[-1][0] == "submit"


class _ScriptedCaptcha:
    def __init__(self, codes):
        self.codes = list(codes)

    async def resolve(self, *, provider, image_png):
        return self.codes.pop(0) if self.codes else "ABCDE"


@pytest.mark.parametrize("scenario", ["transport_error", "captcha_unavailable", "captcha_rejected"])
async def test_next_gib_attempt_starts_ten_seconds_after_the_previous_attempt_ended(scenario):
    """Review: запрос занимает время (страница и CAPTCHA — 1 с, submit и
    оборвавшееся соединение — 4 с). Новая попытка (следующая машина или
    повтор) начинается не раньше чем через 10 с после КОНЦА последнего
    запроса предыдущей — при ошибке соединения, нераспознанной и отклонённой
    CAPTCHA."""
    clock = _Clock()
    rejected = {"messages": [{"type": "ERROR",
                              "text": "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."}]}
    first_car, second_car = "AA1111TST", "BB2222TST"
    answers = {first_car: [_ok(_borclar("3000.00"))], second_car: [_ok(_borclar("3000.00"))]}
    if scenario == "captcha_rejected":
        answers[first_car] = [_ok(rejected), _ok(_borclar("3000.00"))]
    gib = _Gib(answers)
    inner = gib.handler
    requests: list[tuple[str, datetime, datetime]] = []  # (kind, start, end)
    fail_first_page = [scenario == "transport_error"]

    def timed_handler(request):
        url = str(request.url)
        kind = "submit" if request.method == "POST" else (
            "captcha" if url.endswith("/captcha/getnewcaptcha") else "page")
        start = clock.now
        if kind == "page" and fail_first_page[0]:
            fail_first_page[0] = False
            clock.advance(4)
            requests.append((kind, start, clock.now))
            raise httpx.ConnectError("connection reset", request=request)
        clock.advance(4 if kind == "submit" else 1)
        requests.append((kind, start, clock.now))
        return inner(request)

    gib.handler = timed_handler
    avrasya = _CountingProvider(
        AvrasyaCaptchaChallenge(image_png=b"A"),
        AvrasyaSubmitOutcome(kind="no_debt", status_code=404, messages=(), raw_data=None),
    )
    kgm = _CountingProvider(
        KgmCaptchaChallenge(image_png=b"K"),
        KgmSubmitOutcome(kind="no_debt", kgm_total=Decimal(0), yid_total=Decimal(0), grand_total=Decimal(0)),
    )
    service = UnifiedTurkeyCheckService(
        gib.factory, lambda: (_Closeable(), avrasya), lambda: (_Closeable(), kgm),
        captcha_resolver=_ScriptedCaptcha([""] if scenario == "captcha_unavailable" else []),
        gib_rate_limiter=_limiter(clock),
    )

    first = await service.check(first_car, max_attempts=5, mode="scheduled")
    second = await service.check(second_car, max_attempts=5, mode="scheduled")

    expected_first = ProviderStatus.ERROR if scenario == "transport_error" else ProviderStatus.HAS_DEBT
    assert first.provider_result("gib").status == expected_first
    assert second.provider_result("gib").status == ProviderStatus.HAS_DEBT
    # Начало новой попытки: страница (новая машина) или CAPTCHA не сразу после страницы (повтор).
    attempt_starts = [
        i for i, (kind, _, _) in enumerate(requests)
        if i > 0 and (kind == "page" or (kind == "captcha" and requests[i - 1][0] != "page"))
    ]
    # Ошибка соединения — без повтора (только следующая машина); CAPTCHA — повтор и следующая машина.
    assert len(attempt_starts) == (1 if scenario == "transport_error" else 2), requests
    for i in attempt_starts:
        gap = (requests[i][1] - requests[i - 1][2]).total_seconds()
        assert gap >= 10, (scenario, i, gap)


# ---- Плановый проход на настоящих репозиториях ----

@pytest.fixture
def repos(tmp_path):
    db = tmp_path / "users.db"
    runs = TurkeyCheckRunRepository(db)
    subscriptions = TurkeyMonitoringSubscriptionRepository(db)
    yield runs, subscriptions
    runs.close()
    subscriptions.close()


class _Notifier:
    def __init__(self):
        self.sent = []

    async def send(self, *, telegram_chat_id, text):
        self.sent.append((telegram_chat_id, text))


async def test_429_during_the_batch_keeps_debts_sends_nothing_and_skips_gib_for_the_rest(repos):
    runs, subscriptions = repos
    clock = _Clock()
    plates = ["AA1111TST", "BB2222TST", "CC3333TST"]
    # Ответ "долг не найден" для C был бы ложным "оплачено", если бы его запросили.
    gib = _Gib({
        plates[0]: [_ok(_borclar("3000.00")), _ok(_borclar("3000.00"))],
        plates[1]: [_ok(_borclar("3000.00")), _too_many()],
        plates[2]: [_ok(_borclar("3000.00")), _ok({"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]})],
    })
    service, avrasya, kgm = _service(gib, clock)
    notifier = _Notifier()
    monitoring = TurkeyMonitoringService(service, runs, subscriptions, notifier)
    for index, plate in enumerate(plates):
        subscriptions.enable(telegram_user_id=100 + index, telegram_chat_id=1000 + index, plate=plate)

    await monitoring.run_scheduled_batch("21:00")  # первый проход: долг 3000 у всех
    assert len(notifier.sent) == 3
    notifier.sent.clear()
    for subscription in [subscriptions.get(telegram_user_id=100 + i, plate=p) for i, p in enumerate(plates)]:
        subscriptions.mark_checked(subscription.id, checked_at=_T0, next_check_at=_T0)
    clock.advance(3600)

    await monitoring.run_scheduled_batch("21:00")

    assert gib.submits[3:] == [plates[0], plates[1]]  # после 429 у B GİB больше не запрашивался
    assert notifier.sent == []
    assert avrasya.submits == 6 and kgm.submits == 6  # Avrasya и KGM проверены у всех
    assert not monitoring.has_due_retries(_T0 + timedelta(days=365))
    for index, plate in enumerate(plates):
        last_attempt, last_success = runs.get_latest_provider_results_for_plate(plate, "gib")
        assert last_success.result.status == ProviderStatus.HAS_DEBT
        assert last_success.result.total_amount == Decimal("3000.00")
        baseline = runs.get_last_successful_provider_result_for_subscriber(plate, "gib", telegram_user_id=100 + index)
        assert baseline.total_amount == Decimal("3000.00")
        assert last_attempt.result.error_type == (None if plate == plates[0] else "rate_limited")


async def test_service_counts_submits_for_the_daily_quota():
    clock = _Clock()
    gib = _Gib({_PLATE: [_too_many()]})
    service, _, _ = _service(gib, clock)
    limiter = service._gib_rate_limiter
    for _ in range(199):
        limiter.note_submit()

    await service.check(_PLATE, max_attempts=35, mode="scheduled")  # 200-й запрос получает 429

    assert limiter.submits_today == 200
    assert limiter.paused_until() == _RESET


async def test_service_resets_the_escalation_after_a_normal_gib_answer():
    clock = _Clock()
    no_debt = _ok({"messages": [{"type": "ERROR", "text": _NO_DEBT_TEXT}]})
    gib = _Gib({_PLATE: [_too_many(), no_debt, _too_many()]})
    service, _, _ = _service(gib, clock)
    limiter = service._gib_rate_limiter

    await service.check(_PLATE, max_attempts=35, mode="scheduled")  # всплеск: 120 с
    clock.advance(121)
    await service.check(_PLATE, max_attempts=35, mode="scheduled")  # нормальный ответ
    clock.advance(10)
    await service.check(_PLATE, max_attempts=35, mode="scheduled")  # снова 429 — снова короткая пауза

    assert limiter.paused_until() == clock.now + timedelta(seconds=120)



# ---- Привязанный клиент: результат GİB "rate_limited" ничего не отправляет ----

from reader.turkey_bot.unified.models import (  # noqa: E402
    ProviderCheckResult,
    UnifiedCheckResult,
    derive_overall_status,
    total_amount_for,
)
from tests.test_turkey_client_linking import _CLIENT, _MANAGER, _Fixture  # noqa: E402
from tests.test_turkey_client_linking import _PLATE as _LINK_PLATE  # noqa: E402
from tests.test_turkey_client_linking import _T0 as _LINK_T0  # noqa: E402


def _linked_result(gib_status, gib_total, at, *, error_type=None):
    providers = (
        ProviderCheckResult(
            provider="gib", status=gib_status, debt_count=1 if gib_status == ProviderStatus.HAS_DEBT else 0,
            principal_amount=gib_total, penalty_amount=Decimal(0), total_amount=gib_total,
            items=(), error_type=error_type, checked_at=at,
        ),
        *(
            ProviderCheckResult(
                provider=name, status=ProviderStatus.NO_DEBT, debt_count=0, principal_amount=Decimal(0),
                penalty_amount=Decimal(0), total_amount=Decimal(0), items=(), error_type=None, checked_at=at,
            )
            for name in ("avrasya", "kgm")
        ),
    )
    return UnifiedCheckResult(
        plate=_LINK_PLATE, started_at=at, finished_at=at, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers), providers=providers,
    )


@pytest.fixture
def fx(tmp_path):
    fixture = _Fixture(tmp_path)
    yield fixture
    fixture.close()


async def test_linked_client_and_manager_get_nothing_from_a_rate_limited_gib_result(fx):
    car, _ = await fx.manager_car()
    fx.runs.save(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3000.00"), _LINK_T0 - timedelta(hours=12)),
                 telegram_user_id=_MANAGER, telegram_chat_id=_MANAGER, initiator="monitoring_21:00")
    await fx.link_client(car)
    fx.notifier.sent.clear()

    fx.check.results.append(_linked_result(ProviderStatus.ERROR, Decimal(0), _LINK_T0 + timedelta(hours=1),
                                           error_type="rate_limited"))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert fx.check.results == []
    assert fx.notifier.sent == []
    _, last_success = fx.runs.get_latest_provider_results_for_plate(_LINK_PLATE, "gib")
    assert last_success.result.total_amount == Decimal("3000.00")

    subscription = fx.subscriptions.get(telegram_user_id=_MANAGER, plate=_LINK_PLATE)
    fx.subscriptions.mark_checked(subscription.id, checked_at=_LINK_T0, next_check_at=_LINK_T0)
    fx.check.results.append(_linked_result(ProviderStatus.HAS_DEBT, Decimal("3800.00"), _LINK_T0 + timedelta(days=1)))
    await fx.monitoring.run_scheduled_batch("21:00")
    assert sorted(chat for chat, _ in fx.notifier.sent) == [_CLIENT, _MANAGER]
