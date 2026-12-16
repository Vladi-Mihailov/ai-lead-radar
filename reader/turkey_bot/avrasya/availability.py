"""Пауза запросов к Avrasya Tüneli после повторяющихся ошибок соединения
(circuit breaker) — только Avrasya, только в памяти процесса.

Что показал production (16.12.2026): с 11.12 ~18:10 UTC avrasyatuneli.com
принимает TCP-соединения только с турецких адресов, с сервера бота
соединение не устанавливается вовсе. Каждая попытка Avrasya ждала полный
таймаут httpx (30 с) и заканчивалась transport_error, а все проверки
процесса идут через один UnifiedTurkeyCheckService с общим asyncio.Lock
(см. reader/turkey_bot/unified/check_service.py): каждая ручная проверка
ждала ~30 с, плановый проход растягивался почти на час, остальные проверки
стояли в очереди за ним.

Поведение (одно на ручную проверку, плановый проход, его повтор и
обновление менеджера — все идут через _check_avrasya того же сервиса):
  - ошибка соединения — AvrasyaTransportError (кроме AvrasyaRateLimitedError),
    которую session.py подняла из httpx.ConnectError или
    httpx.ConnectTimeout: соединение не установлено (таймаут TCP, отказ,
    ошибка DNS, сбой TLS-рукопожатия);
  - после FAILURE_THRESHOLD таких ошибок подряд Avrasya не запрашивается
    PAUSE_SECONDS: проверка сразу возвращает ERROR "transport_error" (как и
    настоящая неудачная попытка, НЕ "долга нет") — без клиента, запросов и
    распознавания CAPTCHA; GİB и KGM этой же проверки идут как обычно;
  - после паузы следующая проверка делает одну настоящую попытку: ответ
    сайта снимает паузу, новая ошибка соединения сразу продлевает её ещё на
    PAUSE_SECONDS (без новых FAILURE_THRESHOLD ошибок);
  - любой ответ сайта — HTTP-ответ с любым статусом (включая 4xx/5xx и
    429), картинка CAPTCHA, ответ на запрос проверки — обнуляет счётчик и
    снимает паузу;
  - прочие сбои (таймаут чтения и т. п.: соединение было, ответа нет)
    ошибкой соединения не считаются и паузу не открывают, только прерывают
    серию "подряд"; действующую паузу они не снимают — следующая проверка
    после неё снова пробная.

Состояние — в памяти процесса: после перезапуска счёт начинается с нуля.
Время — монотонные часы (перевод системных часов паузу не меняет). Никакой
смены IP, прокси или обхода ограничений сайта: пауза только убирает
заведомо бесполезные запросы.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import httpx

from reader.turkey_bot.avrasya.session import AvrasyaRateLimitedError, AvrasyaTransportError

logger = logging.getLogger(__name__)

FAILURE_THRESHOLD = 3
PAUSE_SECONDS = 15 * 60

# httpx.ConnectError — отказ в соединении, ошибка DNS, сбой TLS-рукопожатия;
# httpx.ConnectTimeout — соединение (TCP или TLS) не установлено за
# connect-таймаут. В обоих случаях запрос до сайта не дошёл.
_CONNECTION_FAILURE_CAUSES = (httpx.ConnectError, httpx.ConnectTimeout)


def is_connection_failure(exc: BaseException) -> bool:
    """Соединение с сайтом не установлено (см. докстрок модуля): session.py
    поднимает AvrasyaTransportError "from" исходного исключения httpx."""
    if isinstance(exc, AvrasyaRateLimitedError) or not isinstance(exc, AvrasyaTransportError):
        return False
    return isinstance(exc.__cause__, _CONNECTION_FAILURE_CAUSES)


def is_site_answer(exc: BaseException) -> bool:
    """Проверка не удалась, но сайт ответил: HTTP 429
    (AvrasyaRateLimitedError), статус ошибки страницы или CAPTCHA
    (raise_for_status -> httpx.HTTPStatusError) или ответ не того типа (не
    картинка вместо CAPTCHA: session.py поднимает AvrasyaTransportError без
    исходного исключения уже после полученного ответа)."""
    if isinstance(exc, AvrasyaRateLimitedError):
        return True
    if not isinstance(exc, AvrasyaTransportError):
        return False
    if exc.__cause__ is None:
        return exc.__context__ is None
    return isinstance(exc.__cause__, httpx.HTTPStatusError)


class AvrasyaAvailability:
    """Один экземпляр на UnifiedTurkeyCheckService — в production один на
    процесс (см. reader/turkey_bot/main.py). Вызывается только из
    UnifiedTurkeyCheckService._check_avrasya, а check() целиком сериализован
    asyncio.Lock: собственная блокировка не нужна, и пробная попытка после
    паузы всегда ровно одна — следующая проверка начинается, когда исход
    пробной уже учтён."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._consecutive_failures = 0
        # None — паузы нет. Иначе момент (по clock) её окончания: до него
        # Avrasya не запрашивается, после — следующая попытка пробная, и
        # снимает паузу только ответ сайта.
        self._paused_until: float | None = None

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def remaining_pause_seconds(self) -> float:
        """Сколько ещё длится пауза; 0 — Avrasya можно запрашивать."""
        if self._paused_until is None:
            return 0.0
        return max(0.0, self._paused_until - self._clock())

    def allows_attempt(self) -> bool:
        """Перед каждой проверкой Avrasya. False — действует пауза: ни
        клиента, ни запросов."""
        if self._paused_until is None:
            return True
        if self._clock() < self._paused_until:
            return False
        logger.info("Turkey Avrasya: пауза истекла — одна пробная попытка")
        return True

    def note_answered(self) -> None:
        """Сайт ответил: картинка CAPTCHA или ответ на запрос проверки."""
        self._consecutive_failures = 0
        if self._paused_until is not None:
            self._paused_until = None
            logger.info("Turkey Avrasya: сайт снова отвечает, пауза запросов снята")

    def note_error(self, exc: BaseException) -> None:
        """Попытка закончилась AvrasyaTransportError (в том числе 429)."""
        if is_connection_failure(exc):
            self._note_connection_failure()
        elif is_site_answer(exc):
            self.note_answered()
        else:
            # Соединение было, ответа нет: серия ошибок соединения прервана,
            # действующая пауза остаётся.
            self._consecutive_failures = 0

    def _note_connection_failure(self) -> None:
        self._consecutive_failures += 1
        if self._paused_until is not None:
            # Пробная попытка после паузы не удалась — сразу новая пауза.
            self._paused_until = self._clock() + PAUSE_SECONDS
            logger.warning(
                "Turkey Avrasya: пробная попытка после паузы — снова ошибка соединения, "
                "запросы к Avrasya приостановлены ещё на %d мин",
                PAUSE_SECONDS // 60,
            )
            return
        if self._consecutive_failures >= FAILURE_THRESHOLD:
            self._paused_until = self._clock() + PAUSE_SECONDS
            logger.warning(
                "Turkey Avrasya: ошибок соединения подряд — %d, запросы к Avrasya приостановлены на %d мин",
                self._consecutive_failures, PAUSE_SECONDS // 60,
            )
