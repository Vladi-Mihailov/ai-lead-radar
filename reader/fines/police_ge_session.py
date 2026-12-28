"""HTTP-механика police.ge: сессия (cookies через httpx.AsyncClient),
csrf_token и повторный GET при протухшей сессии. Ни парсинга доменной
модели, ни знания про SQLite/Scheduler/Telegram здесь нет — это только
транспорт. Основано на реальном исследовании сайта:
GET страницы даёт PHPSESSID (cookies самого httpx.AsyncClient) + csrf_token
в скрытом поле формы; POST на index.php?url=protocols/searchByAuto с этим
токеном возвращает JSON. Один и тот же csrf_token обычно годится на серию
POST подряд, но иногда сервер начинает отвечать success:false — тогда
помогает один повторный GET (новый токен) + повтор POST.
"""

import re
from datetime import date

import httpx

from reader.fines.parser import parse_source_updated_on
from reader.fines.police_ge_circuit_breaker import PoliceGeCircuitBreaker
from reader.fines.provider import FineProviderError, PoliceGeBlockedError, PoliceGeUnavailableError

_CSRF_RE = re.compile(r'name="csrf_token"\s+value="([^"]*)"')

# Ответы, которые означают отказ/ограничение со стороны police.ge, а не
# сетевой сбой — см. PoliceGeBlockedError (массовые проходы на них
# останавливаются сразу). Для circuit breaker они по-прежнему считаются
# transport-сбоем, как и раньше.
_BLOCKING_STATUS_CODES = frozenset({403, 429})

_SEARCH_URL_PATH = "index.php?url=protocols/searchByAuto"
# Публичный feed "Receipts of fines published" (см. задачу "Georgia fines
# incremental public-feed monitoring") — ТОТ ЖЕ скрипт/сессия/csrf, что и
# searchByAuto выше, другой query-route. Проверено вживую (см. audit
# report): без protocolAuto в теле — весь список, не по конкретному
# номеру; ответ — тот же конверт {success, data: {count, results}}.
_PUBLISHED_PROTOCOLS_URL_PATH = "index.php?url=protocols"


class PoliceGeSession:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        page_url: str,
        request_timeout: float,
        circuit_breaker: PoliceGeCircuitBreaker | None = None,
    ):
        self._client = client
        self._page_url = page_url
        self._timeout = request_timeout
        self._csrf_token: str | None = None
        # None — опционально (см. задачу "back off when police.ge is
        # unavailable"): существующие вызывающие коды/тесты, не
        # передающие circuit_breaker, продолжают работать без изменений
        # (is_available()/allow_request() просто не проверяются вовсе).
        self._circuit_breaker = circuit_breaker
        # "Date of update of information" со страницы, загруженной при
        # последнем обновлении csrf_token (см. parse_source_updated_on) —
        # None, пока страница ни разу не загружалась или блока на ней нет.
        self.source_updated_on: date | None = None

    def is_available(self) -> bool:
        """См. FineProvider.is_available() — используется scheduled-
        джобами ЗАРАНЕЕ, чтобы пропустить задачу целиком без единого
        обращения сюда, когда circuit breaker уже OPEN."""
        if self._circuit_breaker is None:
            return True
        # would_allow(), а НЕ allow_request(): проверка доступности не должна
        # забирать пробный half-open билет у самого запроса (инцидент
        # 2026-12-23 — см. докстрок PoliceGeCircuitBreaker).
        return self._circuit_breaker.would_allow()

    def with_timeout(self, request_timeout: float) -> "PoliceGeSession":
        """Новая PoliceGeSession с тем же client/page_url/circuit_breaker,
        но другим per-request timeout — для вызывающего кода, которому
        нужен более быстрый отказ, чем общий request_timeout (см. задачу
        "fix Georgia Check Now local timeout", reader/public_bot/main.py::
        build_check_now_provider). ТОТ ЖЕ breaker — разные timeout'ы не
        означают разные "источники истины" о доступности police.ge, сбой
        через короткий timeout точно так же считается сбоем, что и через
        обычный. _csrf_token НЕ переносится (новый экземпляр начинает с
        None) — это не ошибка: search_by_plate() сам делает GET заново при
        отсутствии/протухшем токене, максимум один лишний GET при первом
        вызове новой сессии."""
        return PoliceGeSession(
            self._client, page_url=self._page_url, request_timeout=request_timeout,
            circuit_breaker=self._circuit_breaker,
        )

    async def search_by_plate(self, plate: str) -> dict:
        """Вернуть уже распарсенный JSON-ответ searchByAuto для номера.

        Один GET на всю HTTP-сессию (переиспользуется между вызовами этого
        метода — вызывающий код может делать серию POST на разные номера в
        рамках одного прохода scheduler'а), плюс один повторный GET+POST,
        если очередной запрос не удался (success:false или невалидный JSON).

        Circuit breaker (см. задачу "back off when police.ge is
        unavailable", production incident 2026-10-21) — ПЕРВАЯ проверка в
        методе, ДО единого обращения к police.ge: если источник уже
        признан недоступным по предыдущим transport-сбоям, бросает
        PoliceGeUnavailableError СРАЗУ, без ожидания request_timeout."""
        if self._circuit_breaker is not None and not self._circuit_breaker.allow_request():
            raise PoliceGeUnavailableError(
                "police.ge временно недоступен (circuit breaker открыт после повторных сбоев соединения)"
            )

        if self._csrf_token is None:
            await self._refresh_csrf_token()

        result = await self._try_search(plate)
        if result is not None:
            return result

        await self._refresh_csrf_token()
        result = await self._try_search(plate)
        if result is not None:
            return result

        raise FineProviderError(
            f"police.ge вернул некорректный ответ для номера {plate} "
            f"даже после обновления сессии (csrf_token)"
        )

    async def fetch_published_protocols(self, *, first_result: int) -> dict:
        """Одна страница публичного feed'а (см. _PUBLISHED_PROTOCOLS_URL_PATH
        докстрок) — используется GeorgiaPublicFineFeedJob вместо серии
        search_by_plate() на каждый отслеживаемый номер (см. задачу: "Do
        NOT continuously search every plate individually"). ТА ЖЕ сессия/
        csrf_token/circuit breaker, что и search_by_plate() — переключение
        между feed-страницами и обычным поиском внутри одного прохода
        scheduler'а безопасно (общий csrf_token просто переиспользуется).

        Каждый results[i] уже содержит ВСЕ поля, нужные _parse_entry() (см.
        reader/fines/parser.py) — ни одного отдельного detail-запроса не
        требуется (см. audit report: "blue detail arrow" на сайте — чисто
        client-side DOM toggle, не HTTP-запрос)."""
        if self._circuit_breaker is not None and not self._circuit_breaker.allow_request():
            raise PoliceGeUnavailableError(
                "police.ge временно недоступен (circuit breaker открыт после повторных сбоев соединения)"
            )

        if self._csrf_token is None:
            await self._refresh_csrf_token()

        result = await self._try_request(_PUBLISHED_PROTOCOLS_URL_PATH, {"firstResult": first_result})
        if result is not None:
            return result

        await self._refresh_csrf_token()
        result = await self._try_request(_PUBLISHED_PROTOCOLS_URL_PATH, {"firstResult": first_result})
        if result is not None:
            return result

        raise FineProviderError(
            f"police.ge вернул некорректный ответ для публичного feed "
            f"(firstResult={first_result}) даже после обновления сессии (csrf_token)"
        )

    async def refresh_page(self) -> None:
        """Принудительно загрузить страницу police.ge заново — ОДИН GET:
        новый csrf_token и свежая source_updated_on. Нужен вечерней
        перепроверке ровно один раз за проход (см. check_now_server.py,
        refresh_page): сам по себе токен живёт долго, и без этого дата
        обновления базы оставалась бы той, что была при старте процесса.
        Circuit breaker — та же первая проверка, что и в search_by_plate()."""
        if self._circuit_breaker is not None and not self._circuit_breaker.allow_request():
            raise PoliceGeUnavailableError(
                "police.ge временно недоступен (circuit breaker открыт после повторных сбоев соединения)"
            )
        await self._refresh_csrf_token()

    async def _refresh_csrf_token(self) -> None:
        # Production bug (O127PX62, 2026-10-21): необёрнутый httpx.ConnectTimeout
        # (police.ge временно недоступен) проходил мимо check_task()'s
        # except FineProviderError и падал unhandled до самого Telethon-
        # диспетчера — пользователь не получал вообще никакого ответа. ТОТ
        # ЖЕ приём, что и у Turkey-провайдеров (см. reader/turkey_bot/gib/
        # session.py и соседние — except httpx.HTTPError, оборачивают в
        # provider-specific error) — здесь единый FineProviderError, как и
        # требует докстрок FineProvider.search_by_plate ("Бросает
        # FineProviderError при сбое запроса к источнику" — сеть ИЛИ
        # формат, см. police_ge_provider.py докстрок).
        try:
            response = await self._client.get(self._page_url, timeout=self._timeout)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if self._circuit_breaker is not None:
                self._circuit_breaker.record_transport_failure()
            _raise_for_blocking_status(exc, "Не удалось загрузить страницу police.ge")
            raise FineProviderError(f"Не удалось загрузить страницу police.ge: {exc}") from exc
        except httpx.HTTPError as exc:
            # Именно TRANSPORT-сбой (см. задачу п.2: "Only network/
            # connectivity failures should affect circuit state") —
            # csrf_token-не-найден ниже НЕ считается (страница ведь
            # реально загрузилась) — это parser/business-ошибка.
            if self._circuit_breaker is not None:
                self._circuit_breaker.record_transport_failure()
            raise FineProviderError(f"Не удалось загрузить страницу police.ge: {exc}") from exc

        if self._circuit_breaker is not None:
            self._circuit_breaker.record_success()

        updated_on = parse_source_updated_on(response.text)
        if updated_on is not None:
            self.source_updated_on = updated_on

        match = _CSRF_RE.search(response.text)
        if match is None:
            raise FineProviderError("Не удалось найти csrf_token на странице police.ge")

        self._csrf_token = match.group(1)

    async def _try_search(self, plate: str) -> dict | None:
        return await self._try_request(
            _SEARCH_URL_PATH, {"firstResult": 0, "protocolAuto": plate},
        )

    async def _try_request(self, url_path: str, extra_data: dict) -> dict | None:
        """Общая механика POST+csrf+circuit breaker для ЛЮБОГО route на
        этом же PHP-скрипте (searchByAuto ИЛИ публичный feed, см.
        fetch_published_protocols) — единственное различие между ними —
        url_path/extra_data, вся обработка транспортных ошибок/протухшей
        сессии идентична."""
        try:
            response = await self._client.post(
                url_path,
                data={**extra_data, "csrf_token": self._csrf_token},
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": self._page_url,
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if self._circuit_breaker is not None:
                self._circuit_breaker.record_transport_failure()
            _raise_for_blocking_status(exc, "police.ge отклонил запрос")
            raise FineProviderError(f"Не удалось выполнить запрос к police.ge: {exc}") from exc
        except httpx.HTTPError as exc:
            if self._circuit_breaker is not None:
                self._circuit_breaker.record_transport_failure()
            raise FineProviderError(f"Не удалось выполнить запрос к police.ge: {exc}") from exc

        if self._circuit_breaker is not None:
            self._circuit_breaker.record_success()

        try:
            data = response.json()
        except ValueError:
            # Протухшая сессия/csrf — сервер вместо JSON молча отдаёт всю
            # HTML-страницу формы (проверено вживую при разработке интеграции).
            return None

        if not isinstance(data, dict) or data.get("success") is not True:
            return None

        return data


def _raise_for_blocking_status(exc: httpx.HTTPStatusError, prefix: str) -> None:
    """HTTP 403/429 -> PoliceGeBlockedError (см. _BLOCKING_STATUS_CODES);
    на любом другом коде просто возвращает управление — вызывающий код
    бросает обычную FineProviderError."""
    status_code = exc.response.status_code
    if status_code in _BLOCKING_STATUS_CODES:
        raise PoliceGeBlockedError(f"{prefix}: HTTP {status_code}", status_code=status_code) from exc
