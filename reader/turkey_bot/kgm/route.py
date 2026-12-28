"""Маршрут KGM для Turkey-бота: прямой запрос к KGM (как раньше), через
relay на грузинском сервере (см. docs/kgm-relay.md) или через HTTP-прокси
на турецком сервере (см. docs/kgm-tr-egress.md). Читается ОДИН раз при
старте reader/turkey_bot/main.py, после load_dotenv():

  - TURKEY_KGM_ROUTE — direct (по умолчанию) | relay | proxy;
  - TURKEY_KGM_RELAY_URL — по умолчанию http://10.50.0.2:8767. Только
    http://<IP-адрес внутри TURKEY_KGM_RELAY_ALLOWED_NETWORK>:<порт>, без
    пути, query и учётных данных: имя хоста и https отклоняются;
  - TURKEY_KGM_RELAY_ALLOWED_NETWORK — сеть WireGuard, по умолчанию
    10.50.0.0/24 (только частная сеть);
  - TURKEY_KGM_RELAY_HMAC_SECRET — не короче 32 символов, тот же, что
    KGM_RELAY_HMAC_SECRET на грузинском сервере;
  - TURKEY_KGM_PROXY_URL — для proxy, обязателен: http://<IP внутри
    TURKEY_KGM_PROXY_ALLOWED_NETWORK>:<порт> (tinyproxy на турецком сервере,
    слушает только адрес WireGuard), те же правила, что у URL relay;
  - TURKEY_KGM_PROXY_ALLOWED_NETWORK — сеть WireGuard DE↔TR, по умолчанию
    10.60.0.0/24 (только частная сеть).

proxy: KgmSession (и OCR, и парсер) работают на production, как direct;
через прокси идёт только TCP-туннель (HTTP CONNECT) до
webihlaltakip.kgm.gov.tr:443. TLS — от production до KGM, сертификат и имя
проверяются здесь; имя KGM резолвит прокси (резолвером турецкого сервера).
Прокси не видит ни номера, ни CAPTCHA, ни cookies, на турецком сервере нет
ни кода бота, ни секретов, а kgm_code не нужно синхронизировать.

Ошибка конфигурации (неизвестный маршрут, плохой URL или сеть, нет или
короткий секрет) — одна ERROR-строка при старте, после чего каждая проверка
KGM получает KgmTransportError на start() (-> ERROR "transport_error"), а
GİB/Avrasya работают как обычно. Автоматического перехода на direct НЕТ — ни
при ошибке конфигурации, ни при недоступном relay: немецкий адрес KGM сейчас
не отвечает, а молчаливая смена маршрута только спрятала бы проблему.

Проверка связи production -> relay без обращения к KGM, с тем же разбором
окружения, что у бота (на production — через systemd-run, см. docs):

    python -m reader.turkey_bot.kgm.route

Печатает /health relay и сравнивает его kgm_code и версию протокола со
своими (relay_version.py); при расхождении — строка MISMATCH и код 1.
Для proxy — только TCP-соединение с прокси; с --through-proxy ещё CONNECT
до KGM:443 и TLS-рукопожатие с проверкой сертификата (HTTP-запроса к KGM
нет, номер и CAPTCHA не отправляются) и контроль, что прокси ОТКАЗЫВАЕТ
в соединении с посторонним адресом (example.com:443)."""

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import re
import ssl
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx
from dotenv import dotenv_values, load_dotenv

from reader.turkey_bot.kgm.models import KgmCaptchaChallenge
from reader.turkey_bot.kgm.provider import KgmProvider
from reader.turkey_bot.kgm.relay_auth import MIN_SECRET_LENGTH, is_private_network, secret_problem
from reader.turkey_bot.kgm.relay_client import RelayKgmSession
from reader.turkey_bot.kgm.relay_version import RELAY_PROTOCOL_VERSION, kgm_code_fingerprint
from reader.turkey_bot.kgm.session import KgmSession, KgmTransportError

logger = logging.getLogger(__name__)

ROUTE_ENV = "TURKEY_KGM_ROUTE"
RELAY_URL_ENV = "TURKEY_KGM_RELAY_URL"
RELAY_NETWORK_ENV = "TURKEY_KGM_RELAY_ALLOWED_NETWORK"
RELAY_SECRET_ENV = "TURKEY_KGM_RELAY_HMAC_SECRET"
DEFAULT_RELAY_URL = "http://10.50.0.2:8767"
DEFAULT_RELAY_NETWORK = "10.50.0.0/24"
PROXY_URL_ENV = "TURKEY_KGM_PROXY_URL"
PROXY_NETWORK_ENV = "TURKEY_KGM_PROXY_ALLOWED_NETWORK"
DEFAULT_PROXY_NETWORK = "10.60.0.0/24"

KGM_HOST = "webihlaltakip.kgm.gov.tr"
# Тот же клиент, что unified/check_service.py::_build_client (direct): паритет
# проверяется тестом test_proxy_kgm_client_matches_the_direct_route_client.
_PROXY_CLIENT_TIMEOUT_SECONDS = 30.0
_PROXY_CLIENT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
# Адрес, в соединении с которым прокси обязан отказать (allowlist только KGM).
_FOREIGN_CONNECT_TARGET = "example.com:443"

_KGM_CODE_RE = re.compile(r"[0-9a-f]{12}")
_VERSION_RE = re.compile(r"[0-9A-Za-z.]{1,16}")


class _AsyncCloseable(Protocol):
    async def aclose(self) -> None: ...


# Та же форма, что unified/check_service.py::KgmCheckFactory (не
# импортируется оттуда: check_service тянет OCR).
KgmCheckFactory = Callable[[], tuple[_AsyncCloseable, KgmProvider]]


@dataclass(frozen=True)
class KgmRoute:
    """name: "direct" | "relay" | "proxy" | "misconfigured"; problem — только
    для "misconfigured", без значений переменных (в них может оказаться секрет)."""

    name: str
    relay_url: str = ""
    relay_secret: str = field(default="", repr=False)
    proxy_url: str = ""
    problem: str = ""


def _relay_url_problem(
    url: str, network: ipaddress.IPv4Network | ipaddress.IPv6Network, network_env: str = RELAY_NETWORK_ENV,
) -> str | None:
    """relay и прокси слушают обычный HTTP внутри WireGuard: имя хоста
    потребовало бы DNS и могло бы увести запросы наружу, https там не настроен."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "invalid URL"
    if parsed.scheme != "http":
        return "only plain http inside WireGuard is allowed"
    try:
        address = ipaddress.ip_address(parsed.host)
    except ValueError:
        return "host must be an IP address, not a name"
    if address not in network:
        return f"host is outside {network_env}"
    if parsed.port is None or not 0 < parsed.port < 65536:
        return "an explicit port 1..65535 is required"
    if parsed.userinfo or parsed.query or parsed.fragment or parsed.path != "/":
        return "path, query, fragment and credentials are not allowed"
    return None


def _resolve_proxy_route(env: Mapping[str, str]) -> KgmRoute:
    try:
        network = ipaddress.ip_network((env.get(PROXY_NETWORK_ENV) or DEFAULT_PROXY_NETWORK).strip())
    except ValueError:
        return KgmRoute(name="misconfigured", problem=f"{PROXY_NETWORK_ENV}: invalid network")
    if not is_private_network(network):
        return KgmRoute(name="misconfigured", problem=f"{PROXY_NETWORK_ENV}: only a private (WireGuard) network")
    url = (env.get(PROXY_URL_ENV) or "").strip()
    if not url:
        return KgmRoute(name="misconfigured", problem=f"{PROXY_URL_ENV}: not set")
    url_problem = _relay_url_problem(url, network, PROXY_NETWORK_ENV)
    if url_problem is not None:
        return KgmRoute(name="misconfigured", problem=f"{PROXY_URL_ENV}: {url_problem}")
    return KgmRoute(name="proxy", proxy_url=url)


def resolve_kgm_route(env: Mapping[str, str]) -> KgmRoute:
    route = (env.get(ROUTE_ENV) or "direct").strip().lower()
    if route == "direct":
        return KgmRoute(name="direct")
    if route == "proxy":
        return _resolve_proxy_route(env)
    if route != "relay":
        return KgmRoute(name="misconfigured", problem=f"{ROUTE_ENV}: unknown value (expected direct, relay or proxy)")
    try:
        network = ipaddress.ip_network((env.get(RELAY_NETWORK_ENV) or DEFAULT_RELAY_NETWORK).strip())
    except ValueError:
        return KgmRoute(name="misconfigured", problem=f"{RELAY_NETWORK_ENV}: invalid network")
    if not is_private_network(network):
        return KgmRoute(name="misconfigured", problem=f"{RELAY_NETWORK_ENV}: only a private (WireGuard) network")
    url = (env.get(RELAY_URL_ENV) or DEFAULT_RELAY_URL).strip()
    url_problem = _relay_url_problem(url, network)
    if url_problem is not None:
        return KgmRoute(name="misconfigured", problem=f"{RELAY_URL_ENV}: {url_problem}")
    secret = env.get(RELAY_SECRET_ENV)
    problem = secret_problem(secret)
    if problem is not None:
        return KgmRoute(
            name="misconfigured",
            problem=f"{RELAY_SECRET_ENV}: {problem} (at least {MIN_SECRET_LENGTH} characters required)",
        )
    return KgmRoute(name="relay", relay_url=url, relay_secret=secret)


def _display_url(url: str) -> str:
    parsed = httpx.URL(url)
    return f"{parsed.scheme}://{parsed.netloc.decode('ascii')}"


class _MisconfiguredKgmSession:
    """Заглушка на случай неверной конфигурации relay или proxy: любая операция
    с KGM — KgmTransportError, как недоступный сайт; закрывать нечего."""

    last_submit_seconds: float | None = None

    async def start(self) -> KgmCaptchaChallenge:
        raise KgmTransportError("KGM route (relay/proxy) is misconfigured (see the startup log)")

    async def refresh_captcha(self) -> KgmCaptchaChallenge:
        raise KgmTransportError("KGM route (relay/proxy) is misconfigured (see the startup log)")

    async def submit(self, *, plate: str, captcha_code: str) -> str:
        raise KgmTransportError("KGM route (relay/proxy) is misconfigured (see the startup log)")

    async def aclose(self) -> None:
        return None


def _misconfigured_factory() -> tuple[_MisconfiguredKgmSession, KgmProvider]:
    session = _MisconfiguredKgmSession()
    return session, KgmProvider(session)


def build_proxy_client(proxy_url: str) -> httpx.AsyncClient:
    """Клиент KGM для маршрута proxy: как direct, но весь трафик — через
    HTTP-прокси (CONNECT). trust_env=False: переменные HTTP(S)_PROXY/NO_PROXY
    окружения не могут ни подменить прокси, ни увести KGM мимо него."""
    return httpx.AsyncClient(
        timeout=_PROXY_CLIENT_TIMEOUT_SECONDS,
        headers={"User-Agent": _PROXY_CLIENT_USER_AGENT},
        proxy=proxy_url,
        trust_env=False,
    )


def _configured_route_label(env: Mapping[str, str]) -> str:
    """Имя маршрута для лога ошибки конфигурации: только известные значения,
    сырое значение переменной в лог не попадает."""
    raw = (env.get(ROUTE_ENV) or "").strip().lower()
    return raw if raw in ("relay", "proxy") else "unknown"


def kgm_check_factory_from_env(env: Mapping[str, str], *, direct_factory: KgmCheckFactory) -> KgmCheckFactory:
    """direct_factory — unified/check_service.py::default_kgm_check_factory
    (передаёт main.py): для direct возвращается именно он, без обёрток."""
    route = resolve_kgm_route(env)
    if route.name == "direct":
        logger.info("KGM: маршрут direct (прямой запрос к KGM)")
        return direct_factory
    if route.name == "misconfigured":
        logger.error(
            "KGM: маршрут %s не настроен — %s. Проверки KGM будут завершаться transport_error, "
            "автоматического перехода на direct нет.",
            _configured_route_label(env),
            route.problem,
        )
        return _misconfigured_factory
    if route.name == "proxy":
        logger.info("KGM: маршрут proxy через %s (TLS до KGM — с этого сервера)", _display_url(route.proxy_url))
        proxy_url = route.proxy_url

        def proxy_factory() -> tuple[httpx.AsyncClient, KgmProvider]:
            client = build_proxy_client(proxy_url)
            return client, KgmProvider(KgmSession(client))

        return proxy_factory

    logger.info("KGM: маршрут relay через %s", _display_url(route.relay_url))
    relay_url, relay_secret = route.relay_url, route.relay_secret

    def relay_factory() -> tuple[RelayKgmSession, KgmProvider]:
        session = RelayKgmSession(relay_url, relay_secret)
        return session, KgmProvider(session)

    return relay_factory


def _printable(value: object, pattern: re.Pattern) -> str:
    """Значение из ответа relay — в терминал только в ожидаемом виде."""
    return value if isinstance(value, str) and pattern.fullmatch(value) else "invalid"


async def _open(host: str, port: int, timeout: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.wait_for(asyncio.open_connection(host, port), timeout)


_CLOSE_TIMEOUT_SECONDS = 5.0


async def _close(writer: asyncio.StreamWriter, timeout: float | None = None) -> None:
    """Закрыть соединение CLI-проверки, не зависая.

    После отменённого по тайм-ауту start_tls asyncio закрывает сокет, но
    протокол потока не получает connection_lost, и wait_closed() не
    возвращается никогда (Python 3.14). Поэтому ожидание ограничено, а затем
    транспорт обрывается."""
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), _CLOSE_TIMEOUT_SECONDS if timeout is None else timeout)
    except (OSError, ssl.SSLError, TimeoutError):
        writer.transport.abort()


async def _connect_via_proxy(
    host: str, port: int, target: str, timeout: float,
) -> tuple[int | None, asyncio.StreamReader | None, asyncio.StreamWriter | None]:
    """CONNECT target через прокси: (HTTP-код ответа прокси, reader, writer).
    При коде 200 соединение остаётся открытым (туннель) — закрывает вызывающий."""
    reader, writer = await _open(host, port, timeout)
    try:
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        await _close(writer)
        return None, None, None
    except OSError:
        await _close(writer)
        raise
    match = re.match(rb"HTTP/1\.[01] (\d{3})", head)
    status = int(match.group(1)) if match else None
    if status != 200:
        await _close(writer)
        return status, None, None
    return status, reader, writer


async def _tls_handshake(writer: asyncio.StreamWriter, server_hostname: str, timeout: float) -> str:
    """TLS поверх уже открытого туннеля, с проверкой сертификата и имени;
    возвращает версию TLS. HTTP-запрос не отправляется. Контекст — тот же,
    что строит httpx для клиента маршрута proxy (certifi, trust_env=False):
    CLI и бот проверяют сертификат KGM одним и тем же набором корневых CA."""
    context = httpx.create_ssl_context(trust_env=False)
    await asyncio.wait_for(writer.start_tls(context, server_hostname=server_hostname), timeout)
    tls = writer.get_extra_info("ssl_object")
    return tls.version() if tls is not None else "?"


async def _check_proxy(route: KgmRoute, *, through: bool, timeout: float = 15.0, tls_handshake=_tls_handshake) -> int:
    parsed = httpx.URL(route.proxy_url)
    host, port = parsed.host, parsed.port
    print(f"KGM route: proxy via {_display_url(route.proxy_url)}")
    try:
        _, writer = await _open(host, port, timeout)
    except (OSError, TimeoutError) as exc:
        print(f"FAIL: proxy {host}:{port} is not reachable ({type(exc).__name__})")
        return 1
    await _close(writer)
    print(f"proxy TCP {host}:{port}: OK")
    if not through:
        print("OK (use --through-proxy to also check CONNECT + TLS to KGM)")
        return 0

    try:
        status, _, tunnel = await _connect_via_proxy(host, port, f"{KGM_HOST}:443", timeout)
    except (OSError, TimeoutError) as exc:
        print(f"FAIL: CONNECT to KGM failed ({type(exc).__name__})")
        return 1
    if status != 200 or tunnel is None:
        print(f"FAIL: the proxy refused CONNECT to {KGM_HOST}:443 (HTTP {status})")
        return 1
    try:
        version = await tls_handshake(tunnel, KGM_HOST, timeout)
    except (OSError, ssl.SSLError, TimeoutError) as exc:
        print(f"FAIL: TLS to {KGM_HOST} through the proxy failed ({type(exc).__name__})")
        return 1
    finally:
        await _close(tunnel)
    print(f"CONNECT {KGM_HOST}:443: OK, TLS {version}, certificate verified (no HTTP request sent)")

    try:
        foreign_status, _, foreign = await _connect_via_proxy(host, port, _FOREIGN_CONNECT_TARGET, timeout)
    except (OSError, TimeoutError) as exc:
        print(f"FAIL: could not test the allowlist ({type(exc).__name__})")
        return 1
    if foreign is not None:
        await _close(foreign)
        print(f"FAIL: the proxy ALLOWED CONNECT to {_FOREIGN_CONNECT_TARGET}: its allowlist must contain only KGM")
        return 1
    print(f"allowlist: CONNECT {_FOREIGN_CONNECT_TARGET} refused (HTTP {foreign_status}): OK")
    print("OK")
    return 0


async def _check_relay(env: Mapping[str, str], *, through_proxy: bool = False) -> int:
    route = resolve_kgm_route(env)
    if route.name == "direct":
        print("KGM route: direct — relay is not used")
        return 0
    if route.name == "misconfigured":
        print(f"KGM route: misconfigured — {route.problem}")
        return 1
    if route.name == "proxy":
        return await _check_proxy(route, through=through_proxy)
    print(f"KGM route: relay via {_display_url(route.relay_url)}")
    session = RelayKgmSession(route.relay_url, route.relay_secret)
    try:
        health = await session.health()
    except KgmTransportError:
        print("FAIL: relay is not reachable or rejected the request (see the warning above)")
        return 1
    finally:
        await session.aclose()

    print("relay health: " + json.dumps(health, sort_keys=True))
    relay_code = _printable(health.get("kgm_code"), _KGM_CODE_RE)
    relay_version = _printable(health.get("version"), _VERSION_RE)
    local_code = kgm_code_fingerprint()
    print(f"kgm_code: relay={relay_code} local={local_code}")
    print(f"protocol version: relay={relay_version} local={RELAY_PROTOCOL_VERSION}")
    if relay_code != local_code or relay_version != RELAY_PROTOCOL_VERSION:
        print(
            "MISMATCH: the relay runs different KGM code or protocol than this checkout — "
            'install the same commit on both servers (docs/kgm-relay.md, "Update the relay")'
        )
        return 1
    print("OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m reader.turkey_bot.kgm.route",
        description=(
            "Show the KGM route the Turkey bot would use and check the relay /health "
            "and kgm_code, or the TCP connection to the proxy (KGM is not contacted)."
        ),
    )
    parser.add_argument(
        "--through-proxy",
        action="store_true",
        help="proxy route only: also CONNECT to KGM:443 and do a verified TLS handshake (no HTTP request, "
        "no plate), then check that the proxy refuses a foreign destination",
    )
    parser.add_argument(
        "--env-file",
        help="local debugging only: KEY=value file laid over the environment "
        "(production runs the check through systemd-run, see docs/kgm-relay.md)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.env_file:
        env = dict(os.environ)
        env.update({key: value for key, value in dotenv_values(args.env_file).items() if value is not None})
    else:
        # Ровно как бот (reader/turkey_bot/main.py): load_dotenv() без override,
        # затем os.environ — значения от systemd (EnvironmentFile) главнее .env.
        load_dotenv()
        env = dict(os.environ)
    return asyncio.run(_check_relay(env, through_proxy=args.through_proxy))


if __name__ == "__main__":
    sys.exit(main())
