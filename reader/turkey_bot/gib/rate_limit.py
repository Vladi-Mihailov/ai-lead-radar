"""Общий ограничитель обращений к GİB (dijital.gib.gov.tr) в процессе бота.

Что показали логи (журнал turkeybot с 15.09.2026, только чтение):
  - суточный лимит: после 200 запросов проверки (submit) с 00:00 по
    Стамбулу (21:00 UTC) GİB отвечает HTTP 429 на ВСЕ запросы до сброса —
    26 из 29 эпизодов ровно на 200-м запросе (октябрь — два плановых
    прохода в день; 27.11 — дневные ручные проверки + проход);
  - кратковременный всплеск: 28.11 одиночный 429 после 133 запросов, на
    пике 16 запросов в минуту; следующий запрос через 6 с прошёл.

Поведение (одно на все источники — плановый проход, его повтор, ручная
проверка, "🔄 Проверить авто с задолженностью": все идут через ОДИН
UnifiedTurkeyCheckService процесса):
  - между попытками GİB не меньше MIN_ATTEMPT_INTERVAL_SECONDS (10 с;
    до 17.12.2026 — 5 с). Интервал считается от КОНЦА предыдущей попытки
    (note_attempt_finished), поэтому между последним запросом одной
    попытки (submit) и первым запросом следующей — в том числе повтора
    после ошибки CAPTCHA — не меньше 10 с. 16.12.2026 плановый проход
    после ускорения Avrasya (PR #97) шёл со скоростью около 12 попыток в
    минуту и получил 429 после 51 запроса (без Retry-After), 21 машина
    ушла на следующий день; решение владельца 17.12 — 10 с, суточный
    бюджет 100 и очередь без изменений;
  - HTTP 429 без Retry-After: если за сегодняшние стамбульские сутки уже
    отправлено DAILY_SUBMIT_QUOTA запросов — пауза до ближайшей полуночи
    по Стамбулу; иначе ступенями по 429 подряд: первый (похоже на
    всплеск) — SHORT_PAUSE_SECONDS, второй — MEDIUM_PAUSE_SECONDS, третий —
    до полуночи по Стамбулу. Ответ на запрос проверки (submit) с любым
    статусом, кроме 429, и смена суток обнуляют цепочку;
  - HTTP 429 с Retry-After — пауза не короче указанного (не больше
    суток) и не короче, чем по правилу выше (с 17.12.2026 — и для первого
    429: маленький Retry-After не даёт немедленного повтора), иначе
    каждая машина слала бы запрос в жёсткую блокировку;
  - во время паузы GİB не запрашивается вовсе: проверка GİB сразу
    возвращает ERROR "rate_limited" (не "долга нет"), Avrasya и KGM
    проверяются как обычно; пропущенные машины НЕ перепроверяются массово
    после паузы — следующая обычная проверка просто снова идёт по одной.

Состояние — в памяти процесса: после перезапуска счётчик начинается с
нуля, тогда суточный лимит распознаётся по третьему 429 подряд (не больше
трёх лишних запросов за сутки). Интервал между попытками считается по
монотонным часам (перевод системных часов не растягивает паузу). Никакой
смены IP, прокси или аккаунтов.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DAILY_SUBMIT_QUOTA = 200
MIN_ATTEMPT_INTERVAL_SECONDS = 10.0
SHORT_PAUSE_SECONDS = 120
MEDIUM_PAUSE_SECONDS = 15 * 60
MAX_PAUSE_SECONDS = 24 * 3600
# Небольшой запас после полуночи: часы GİB и наши могут расходиться.
QUOTA_RESET_MARGIN_SECONDS = 60
QUOTA_TZ = ZoneInfo("Europe/Istanbul")

REASON_RETRY_AFTER = "retry_after"
REASON_DAILY_QUOTA = "daily_quota"
REASON_BURST = "burst"
REASON_REPEATED = "repeated"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def next_quota_reset(now: datetime) -> datetime:
    """Ближайшая полночь по Стамбулу (в UTC) строго после now."""
    local = now.astimezone(QUOTA_TZ)
    midnight = datetime(local.year, local.month, local.day, tzinfo=QUOTA_TZ) + timedelta(days=1)
    return midnight.astimezone(timezone.utc)


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Секунды из Retry-After (число секунд или HTTP-дата); None — нет
    заголовка или он нечитаем ("<invalid>" из безопасной диагностики)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - now).total_seconds())


class GibRateLimiter:
    """Один экземпляр на процесс (см. reader/turkey_bot/main.py)."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        min_interval_seconds: float = MIN_ATTEMPT_INTERVAL_SECONDS,
        short_pause_seconds: float = SHORT_PAUSE_SECONDS,
        medium_pause_seconds: float = MEDIUM_PAUSE_SECONDS,
        daily_quota: int = DAILY_SUBMIT_QUOTA,
    ):
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._min_interval = min_interval_seconds
        self._short_pause = short_pause_seconds
        self._medium_pause = medium_pause_seconds
        self._daily_quota = daily_quota
        self._lock = asyncio.Lock()
        self._last_attempt_at: float | None = None
        self._paused_until: datetime | None = None
        self._consecutive_429 = 0
        self._quota_day = None
        self._submits_today = 0

    def paused_until(self) -> datetime | None:
        if self._paused_until is not None and self._clock() < self._paused_until:
            return self._paused_until
        return None

    @property
    def submits_today(self) -> int:
        self._roll_day(self._clock())
        return self._submits_today

    async def before_attempt(self) -> bool:
        """Перед каждой попыткой GİB (страница + CAPTCHA + submit). False —
        действует пауза, обращаться к GİB нельзя. Иначе выдерживает
        минимальный интервал после предыдущей попытки и возвращает True."""
        async with self._lock:
            if self.paused_until() is not None:
                return False
            # После сна пауза не перепроверяется: UnifiedTurkeyCheckService.
            # check() выполняет не больше одной проверки одновременно, так
            # что новая пауза за время сна появиться не может.
            if self._last_attempt_at is not None:
                wait = self._min_interval - (self._monotonic() - self._last_attempt_at)
                if wait > 0:
                    await self._sleep(wait)
            self._last_attempt_at = self._monotonic()
            return True

    def note_attempt_finished(self) -> None:
        """Попытка, разрешённая before_attempt, закончилась (ответ submit,
        ошибка или неудачная CAPTCHA): следующий интервал отсчитывается от
        этого момента, а не от начала попытки."""
        self._last_attempt_at = self._monotonic()

    def note_submit(self) -> None:
        """Отправляется запрос проверки (submit) — именно их считает GİB."""
        self._roll_day(self._clock())
        self._submits_today += 1

    def note_not_rate_limited(self) -> None:
        """Ответ submit пришёл и это не 429 — цепочка 429 прервана."""
        self._consecutive_429 = 0

    def on_rate_limited(self, retry_after: str | None) -> tuple[datetime, str]:
        now = self._clock()
        self._roll_day(now)
        self._consecutive_429 += 1
        quota_reached = self._submits_today >= self._daily_quota
        if quota_reached or self._consecutive_429 >= 3:
            rule = next_quota_reset(now) + timedelta(seconds=QUOTA_RESET_MARGIN_SECONDS), REASON_DAILY_QUOTA
        elif self._consecutive_429 == 2:
            rule = now + timedelta(seconds=self._medium_pause), REASON_REPEATED
        else:
            rule = now + timedelta(seconds=self._short_pause), REASON_BURST
        seconds = parse_retry_after(retry_after, now)
        until, reason = rule
        if seconds is not None:
            # Retry-After соблюдается, но пауза никогда не короче правила:
            # маленький Retry-After (например, 0) не даёт немедленного повтора.
            retry_until = now + timedelta(seconds=min(seconds, MAX_PAUSE_SECONDS))
            if retry_until >= until:
                until, reason = retry_until, REASON_RETRY_AFTER
        if self._paused_until is None or until > self._paused_until:
            self._paused_until = until
        logger.warning(
            "GIB rate limit: HTTP 429, GİB paused until %s UTC (reason=%s retry_after=%s submits_today=%d)",
            self._paused_until.strftime("%Y-%m-%d %H:%M:%S"), reason, retry_after or "-", self._submits_today,
        )
        return self._paused_until, reason

    def _roll_day(self, now: datetime) -> None:
        day = now.astimezone(QUOTA_TZ).date()
        if day != self._quota_day:
            # Новые стамбульские сутки — новый лимит GİB: и счётчик запросов,
            # и цепочка 429 начинаются заново (иначе первый случайный 429
            # нового дня считался бы повтором и отключал GİB на сутки).
            self._quota_day = day
            self._submits_today = 0
            self._consecutive_429 = 0
