"""Тесты reader/turkey_bot/kgm/route.py — выбор маршрута KGM: direct по
умолчанию, relay по TURKEY_KGM_ROUTE=relay (только http://<IP в сети
WireGuard>:<порт>), а неверная конфигурация relay — одна ERROR-строка при
старте и transport_error на каждой проверке KGM, БЕЗ перехода на direct.
Плюс CLI проверки связи (python -m reader.turkey_bot.kgm.route) и паритет
HTTP-клиента KGM на relay с прямым маршрутом."""

import asyncio
import logging
import socket

import pytest
from aiohttp.test_utils import TestServer

from reader.turkey_bot.kgm import route
from reader.turkey_bot.kgm.provider import KgmProvider
from reader.turkey_bot.kgm.relay_client import RelayKgmSession
from reader.turkey_bot.kgm.relay_server import build_kgm_relay_app, default_session_factory
from reader.turkey_bot.kgm.relay_version import kgm_code_fingerprint
from reader.turkey_bot.kgm.route import _check_relay, kgm_check_factory_from_env, main, resolve_kgm_route
from reader.turkey_bot.kgm.session import KgmSession, KgmTransportError
from reader.turkey_bot.unified import check_service
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService, default_kgm_check_factory
from reader.turkey_bot.unified.models import OverallStatus, ProviderStatus

from _kgm_relay_fakes import (
    ACCEPTED_CODE,
    LOOPBACK,
    SECRET,
    TEST_PLATE,
    FakeAvrasyaProvider,
    FakeCloseable,
    FakeGibProvider,
    FakeKgm,
    FixedCaptchaResolver,
    gib_has_debt_outcome,
)

_LOGGER = "reader.turkey_bot.kgm.route"


class _DirectFactorySpy:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise AssertionError("the direct KGM route must not be used")


class _LoadDotenvSpy:
    def __init__(self):
        self.calls: list[tuple[tuple, dict]] = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return False


@pytest.fixture
def _restore_httpx_log_level():
    logger = logging.getLogger("httpx")
    level = logger.level
    yield
    logger.setLevel(level)


def _relay_env(**overrides) -> dict[str, str]:
    return {"TURKEY_KGM_ROUTE": "relay", "TURKEY_KGM_RELAY_HMAC_SECRET": SECRET} | overrides


def _loopback_env(url: str) -> dict[str, str]:
    return _relay_env(TURKEY_KGM_RELAY_URL=url, TURKEY_KGM_RELAY_ALLOWED_NETWORK="127.0.0.0/8")


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER and r.levelno == logging.ERROR]


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_default_route_is_direct_and_returns_the_given_factory_unchanged():
    assert kgm_check_factory_from_env({}, direct_factory=default_kgm_check_factory) is default_kgm_check_factory


@pytest.mark.parametrize("value", ["direct", " DIRECT ", ""])
def test_explicit_direct_route(value):
    spy = _DirectFactorySpy()

    assert kgm_check_factory_from_env({"TURKEY_KGM_ROUTE": value}, direct_factory=spy) is spy
    assert spy.calls == 0


def test_relay_settings_are_ignored_on_the_direct_route():
    env = {"TURKEY_KGM_RELAY_HMAC_SECRET": "x", "TURKEY_KGM_RELAY_URL": "garbage"}

    assert kgm_check_factory_from_env(env, direct_factory=default_kgm_check_factory) is default_kgm_check_factory


async def test_relay_route_builds_a_relay_session_and_provider_per_check(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    spy = _DirectFactorySpy()
    factory = kgm_check_factory_from_env(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2:8767"), direct_factory=spy)

    first, provider = factory()
    second, _ = factory()
    try:
        assert isinstance(first, RelayKgmSession)
        assert isinstance(provider, KgmProvider)
        assert provider._session is first
        assert first is not second
        assert str(first._client.base_url).rstrip("/") == "http://10.50.0.2:8767"
    finally:
        await first.aclose()
        await second.aclose()
    assert spy.calls == 0
    assert "KGM: маршрут relay через http://10.50.0.2:8767" in caplog.text
    assert SECRET not in caplog.text


def test_relay_url_and_network_default_to_wireguard():
    route_config = resolve_kgm_route(_relay_env())

    assert route_config.name == "relay"
    assert route_config.relay_url == "http://10.50.0.2:8767"
    assert SECRET not in repr(route_config)


@pytest.mark.parametrize("url", ["http://10.50.0.2:8767/", "http://10.50.0.77:9000", " http://10.50.0.2:8767 "])
def test_ip_literal_urls_inside_the_network_are_accepted(url):
    assert resolve_kgm_route(_relay_env(TURKEY_KGM_RELAY_URL=url)).name == "relay"


@pytest.mark.parametrize("network", ["fd00::/64", "fd00::/8"])
def test_ipv6_url_inside_a_custom_network_is_accepted(network):
    env = _relay_env(TURKEY_KGM_RELAY_URL="http://[fd00::2]:8767", TURKEY_KGM_RELAY_ALLOWED_NETWORK=network)

    assert resolve_kgm_route(env).name == "relay"


_MISCONFIGURED = [
    pytest.param({"TURKEY_KGM_ROUTE": "relay"}, "TURKEY_KGM_RELAY_HMAC_SECRET: missing", id="no-secret"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_HMAC_SECRET="s" * 31), "TURKEY_KGM_RELAY_HMAC_SECRET: too_short", id="short"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="https://10.50.0.2:8767"), "TURKEY_KGM_RELAY_URL", id="https"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="ftp://10.50.0.2:8767"), "TURKEY_KGM_RELAY_URL", id="ftp"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://relay.internal:8767"), "TURKEY_KGM_RELAY_URL", id="hostname"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://localhost:8767"), "TURKEY_KGM_RELAY_URL", id="localhost"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.51.0.2:8767"), "TURKEY_KGM_RELAY_URL", id="outside-net"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://127.0.0.1:8767"), "TURKEY_KGM_RELAY_URL", id="loopback"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2"), "TURKEY_KGM_RELAY_URL", id="no-port"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2:8767/x"), "TURKEY_KGM_RELAY_URL", id="path"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://u:pw@10.50.0.2:8767"), "TURKEY_KGM_RELAY_URL", id="userinfo"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2:8767?a=1"), "TURKEY_KGM_RELAY_URL", id="query"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2:abc"), "TURKEY_KGM_RELAY_URL", id="bad-port"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://10.50.0.2:70000"), "TURKEY_KGM_RELAY_URL", id="port-range"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="10.50.0.2:8767"), "TURKEY_KGM_RELAY_URL", id="no-scheme"),
    pytest.param(_relay_env(TURKEY_KGM_RELAY_URL="http://"), "TURKEY_KGM_RELAY_URL", id="no-host"),
    pytest.param(
        _relay_env(TURKEY_KGM_RELAY_ALLOWED_NETWORK="10.50.0.0/33"), "TURKEY_KGM_RELAY_ALLOWED_NETWORK", id="bad-net",
    ),
    pytest.param(
        _relay_env(TURKEY_KGM_RELAY_ALLOWED_NETWORK="0.0.0.0/0"), "TURKEY_KGM_RELAY_ALLOWED_NETWORK", id="public-net",
    ),
    pytest.param(
        _relay_env(TURKEY_KGM_RELAY_ALLOWED_NETWORK="0.0.0.0/1"), "TURKEY_KGM_RELAY_ALLOWED_NETWORK", id="half-net",
    ),
    pytest.param(
        _relay_env(TURKEY_KGM_RELAY_ALLOWED_NETWORK="10.0.0.0/7"), "TURKEY_KGM_RELAY_ALLOWED_NETWORK", id="wide-net",
    ),
    pytest.param({"TURKEY_KGM_ROUTE": "vpn"}, "TURKEY_KGM_ROUTE: unknown value", id="unknown-route"),
    pytest.param({"TURKEY_KGM_ROUTE": "proxy"}, "TURKEY_KGM_PROXY_URL: not set", id="proxy-no-url"),
]


@pytest.mark.parametrize("env, problem", _MISCONFIGURED)
async def test_misconfigured_relay_fails_closed_without_direct_fallback(env, problem, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    spy = _DirectFactorySpy()

    factory = kgm_check_factory_from_env(env, direct_factory=spy)

    errors = _errors(caplog)
    assert len(errors) == 1
    assert problem in errors[0]
    for _ in range(3):
        closeable, provider = factory()
        with pytest.raises(KgmTransportError):
            await provider.start()
        with pytest.raises(KgmTransportError):
            await provider.refresh_captcha()
        with pytest.raises(KgmTransportError):
            await provider.submit(plate=TEST_PLATE, captcha_code=ACCEPTED_CODE)
        await closeable.aclose()
    assert spy.calls == 0
    assert len(_errors(caplog)) == 1  # ERROR только при старте, не на каждой проверке
    for value in env.values():
        if value not in ("relay", "proxy"):
            assert value not in caplog.text


async def test_misconfigured_relay_makes_only_kgm_an_error():
    factory = kgm_check_factory_from_env({"TURKEY_KGM_ROUTE": "relay"}, direct_factory=_DirectFactorySpy())
    gib = FakeGibProvider(gib_has_debt_outcome())
    avrasya = FakeAvrasyaProvider()
    service = UnifiedTurkeyCheckService(
        lambda: (FakeCloseable(), gib), lambda: (FakeCloseable(), avrasya), factory,
        captcha_resolver=FixedCaptchaResolver(),
    )

    result = await service.check(TEST_PLATE, max_attempts=3)

    kgm = result.provider_result("kgm")
    assert kgm.status == ProviderStatus.ERROR
    assert kgm.error_type == "transport_error"
    assert result.provider_result("gib").status == ProviderStatus.HAS_DEBT
    assert result.provider_result("avrasya").status == ProviderStatus.NO_DEBT
    assert result.overall_status == OverallStatus.PARTIAL


async def test_relay_kgm_client_matches_the_direct_route_client():
    direct_client = check_service._build_client()
    relay_client, relay_session = default_session_factory()
    try:
        assert relay_client.headers["User-Agent"] == direct_client.headers["User-Agent"]
        assert relay_client.timeout == direct_client.timeout
        assert relay_client.follow_redirects == direct_client.follow_redirects
        assert relay_client._trust_env == direct_client._trust_env
        assert relay_session._timeout == KgmSession(direct_client)._timeout
    finally:
        await relay_client.aclose()
        await direct_client.aclose()


# ---- python -m reader.turkey_bot.kgm.route (проверка связи без KGM) ----

def test_cli_loads_dotenv_like_the_bot_and_reports_the_direct_route(monkeypatch, capsys, _restore_httpx_log_level):
    monkeypatch.delenv("TURKEY_KGM_ROUTE", raising=False)
    spy = _LoadDotenvSpy()
    monkeypatch.setattr(route, "load_dotenv", spy)

    assert main([]) == 0
    assert spy.calls == [((), {})]  # без override: значения от systemd главнее .env
    assert "KGM route: direct" in capsys.readouterr().out


def test_cli_env_file_mode_reports_misconfiguration_without_values(
    tmp_path, monkeypatch, capsys, _restore_httpx_log_level,
):
    monkeypatch.delenv("TURKEY_KGM_ROUTE", raising=False)
    spy = _LoadDotenvSpy()
    monkeypatch.setattr(route, "load_dotenv", spy)
    env_file = tmp_path / "turkeybot-kgm-relay.env"
    env_file.write_text("TURKEY_KGM_ROUTE=relay\nTURKEY_KGM_RELAY_HMAC_SECRET=short-secret-value\n", encoding="utf-8")

    assert main(["--env-file", str(env_file)]) == 1
    out = capsys.readouterr().out
    assert "TURKEY_KGM_RELAY_HMAC_SECRET: too_short" in out
    assert "short-secret-value" not in out
    assert spy.calls == []


async def test_cli_check_reports_relay_health_and_matching_kgm_code_without_contacting_kgm(capsys):
    fake = FakeKgm()
    app = build_kgm_relay_app(hmac_secret=SECRET, allowed_networks=LOOPBACK, session_factory=fake.session_factory)
    async with TestServer(app) as server:
        url = f"http://{server.host}:{server.port}"
        code = await _check_relay(_loopback_env(url))

    out = capsys.readouterr().out
    local = kgm_code_fingerprint()
    assert code == 0
    assert f"KGM route: relay via {url}" in out
    assert f'"kgm_code": "{local}"' in out
    assert f"kgm_code: relay={local} local={local}" in out
    assert "protocol version: relay=1 local=1" in out
    assert out.rstrip().endswith("OK")
    assert "MISMATCH" not in out
    assert SECRET not in out
    assert fake.requests == []


async def test_cli_check_reports_mismatch_when_the_relay_runs_other_kgm_code(monkeypatch, capsys):
    monkeypatch.setattr(route, "kgm_code_fingerprint", lambda: "000000000000")
    app = build_kgm_relay_app(hmac_secret=SECRET, allowed_networks=LOOPBACK, session_factory=FakeKgm().session_factory)
    async with TestServer(app) as server:
        code = await _check_relay(_loopback_env(f"http://{server.host}:{server.port}"))

    out = capsys.readouterr().out
    assert code == 1
    assert f"kgm_code: relay={kgm_code_fingerprint()} local=000000000000" in out
    assert "MISMATCH:" in out


async def test_cli_check_reports_mismatch_on_another_protocol_version(monkeypatch, capsys):
    monkeypatch.setattr(route, "RELAY_PROTOCOL_VERSION", "2")
    app = build_kgm_relay_app(hmac_secret=SECRET, allowed_networks=LOOPBACK, session_factory=FakeKgm().session_factory)
    async with TestServer(app) as server:
        code = await _check_relay(_loopback_env(f"http://{server.host}:{server.port}"))

    out = capsys.readouterr().out
    assert code == 1
    assert "protocol version: relay=1 local=2" in out
    assert "MISMATCH:" in out


async def test_cli_check_fails_when_the_relay_is_down(capsys):
    code = await _check_relay(_loopback_env(f"http://127.0.0.1:{_closed_port()}"))

    assert code == 1
    assert "FAIL" in capsys.readouterr().out


# ---- маршрут proxy: KGM через HTTP CONNECT-прокси на турецком сервере ----

_PROXY_URL = "http://10.60.0.2:3128"


class _FakeConnectProxy:
    """Минимальный HTTP CONNECT-прокси на loopback: записывает цели CONNECT и
    отвечает 200 только целям из allow (туннель никуда не ведёт — сокет
    просто держится открытым), остальным — 403."""

    def __init__(self, allow=()):
        self.allow = set(allow)
        self.targets: list[str] = []
        self._server = None

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except Exception:  # noqa: BLE001
            writer.close()
            return
        target = head.split(b"\r\n", 1)[0].decode("ascii").split(" ")[1]
        self.targets.append(target)
        if target in self.allow:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            try:
                await reader.read()  # держим туннель, пока клиент не закроет
            except Exception:  # noqa: BLE001
                pass
        else:
            writer.write(b"HTTP/1.1 403 Filtered\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        writer.close()

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    @property
    def env(self) -> dict[str, str]:
        return {
            "TURKEY_KGM_ROUTE": "proxy",
            "TURKEY_KGM_PROXY_URL": f"http://127.0.0.1:{self.port}",
            "TURKEY_KGM_PROXY_ALLOWED_NETWORK": "127.0.0.0/8",
        }


def test_proxy_route_with_a_wireguard_url_is_accepted():
    resolved = resolve_kgm_route({"TURKEY_KGM_ROUTE": "proxy", "TURKEY_KGM_PROXY_URL": _PROXY_URL})
    assert resolved.name == "proxy"
    assert resolved.proxy_url == _PROXY_URL
    assert resolved.relay_secret == ""


def test_proxy_route_requires_an_explicit_url():
    resolved = resolve_kgm_route({"TURKEY_KGM_ROUTE": "proxy"})
    assert resolved.name == "misconfigured"
    assert resolved.problem == "TURKEY_KGM_PROXY_URL: not set"


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("http://tr-fines-vps:3128", "host must be an IP address, not a name"),
        ("https://10.60.0.2:3128", "only plain http inside WireGuard is allowed"),
        ("http://10.60.0.2", "an explicit port 1..65535 is required"),
        ("http://8.8.8.8:3128", "host is outside TURKEY_KGM_PROXY_ALLOWED_NETWORK"),
        ("http://10.50.0.2:3128", "host is outside TURKEY_KGM_PROXY_ALLOWED_NETWORK"),
        ("http://10.60.0.2:3128/kgm", "path, query, fragment and credentials are not allowed"),
        ("http://user:pass@10.60.0.2:3128", "path, query, fragment and credentials are not allowed"),
    ],
)
def test_bad_proxy_urls_are_rejected(url, problem):
    resolved = resolve_kgm_route({"TURKEY_KGM_ROUTE": "proxy", "TURKEY_KGM_PROXY_URL": url})
    assert resolved.name == "misconfigured"
    assert resolved.problem == f"TURKEY_KGM_PROXY_URL: {problem}"


@pytest.mark.parametrize(
    ("network", "problem"),
    [
        ("8.8.8.0/24", "TURKEY_KGM_PROXY_ALLOWED_NETWORK: only a private (WireGuard) network"),
        ("not-a-network", "TURKEY_KGM_PROXY_ALLOWED_NETWORK: invalid network"),
    ],
)
def test_bad_proxy_networks_are_rejected(network, problem):
    resolved = resolve_kgm_route(
        {"TURKEY_KGM_ROUTE": "proxy", "TURKEY_KGM_PROXY_URL": _PROXY_URL, "TURKEY_KGM_PROXY_ALLOWED_NETWORK": network}
    )
    assert resolved.name == "misconfigured"
    assert resolved.problem == problem


def test_unknown_route_lists_proxy_among_expected_values():
    resolved = resolve_kgm_route({"TURKEY_KGM_ROUTE": "vpn"})
    assert resolved.problem == "TURKEY_KGM_ROUTE: unknown value (expected direct, relay or proxy)"


async def test_proxy_route_builds_a_local_kgm_session_through_the_proxy_per_check(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    factory = kgm_check_factory_from_env(
        {"TURKEY_KGM_ROUTE": "proxy", "TURKEY_KGM_PROXY_URL": _PROXY_URL}, direct_factory=_DirectFactorySpy(),
    )
    client_a, provider_a = factory()
    client_b, provider_b = factory()
    try:
        assert client_a is not client_b and provider_a is not provider_b
        assert isinstance(provider_a, KgmProvider)
        assert isinstance(provider_a._session, KgmSession)
        assert client_a._trust_env is False
    finally:
        await client_a.aclose()
        await client_b.aclose()
    assert "KGM: маршрут proxy через http://10.60.0.2:3128 (TLS до KGM — с этого сервера)" in caplog.text


async def test_proxy_route_tunnels_to_the_kgm_hostname_and_a_refusal_is_a_transport_error():
    async with _FakeConnectProxy() as proxy:
        factory = kgm_check_factory_from_env(proxy.env, direct_factory=_DirectFactorySpy())
        client, provider = factory()
        try:
            with pytest.raises(KgmTransportError):
                await provider._session.start()
        finally:
            await client.aclose()
    # имя KGM резолвит прокси: production отправляет CONNECT с именем, а не с IP
    assert proxy.targets == ["webihlaltakip.kgm.gov.tr:443"]


async def test_proxy_route_ignores_proxy_variables_of_the_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "kgm.gov.tr,webihlaltakip.kgm.gov.tr")
    async with _FakeConnectProxy() as proxy:
        client, provider = kgm_check_factory_from_env(proxy.env, direct_factory=_DirectFactorySpy())()
        try:
            with pytest.raises(KgmTransportError):
                await provider._session.start()
        finally:
            await client.aclose()
    assert proxy.targets == ["webihlaltakip.kgm.gov.tr:443"]


async def test_misconfigured_proxy_makes_only_kgm_an_error(caplog):
    factory = kgm_check_factory_from_env({"TURKEY_KGM_ROUTE": "proxy"}, direct_factory=_DirectFactorySpy())
    gib = FakeGibProvider(gib_has_debt_outcome())
    service = UnifiedTurkeyCheckService(
        lambda: (FakeCloseable(), gib), lambda: (FakeCloseable(), FakeAvrasyaProvider()), factory,
        captcha_resolver=FixedCaptchaResolver(),
    )
    result = await service.check(TEST_PLATE, max_attempts=3)
    assert result.provider_result("kgm").error_type == "transport_error"
    assert result.provider_result("gib").status == ProviderStatus.HAS_DEBT
    assert "KGM: маршрут proxy не настроен — TURKEY_KGM_PROXY_URL: not set" in caplog.text


async def test_proxy_kgm_client_matches_the_direct_route_client():
    direct_client = check_service._build_client()
    proxy_client = route.build_proxy_client(_PROXY_URL)
    try:
        assert proxy_client.headers["User-Agent"] == direct_client.headers["User-Agent"]
        assert proxy_client.timeout == direct_client.timeout
        assert proxy_client.follow_redirects == direct_client.follow_redirects
        assert proxy_client._trust_env is False  # deliberately unlike direct: env cannot bypass the proxy
    finally:
        await proxy_client.aclose()
        await direct_client.aclose()


async def test_cli_proxy_tcp_check_without_contacting_kgm(capsys):
    async with _FakeConnectProxy() as proxy:
        code = await _check_relay(proxy.env)
    out = capsys.readouterr().out
    assert code == 0
    assert f"proxy TCP 127.0.0.1:{proxy.port}: OK" in out
    assert proxy.targets == []  # без --through-proxy — ни одного CONNECT


async def test_cli_proxy_down_fails():
    env = {"TURKEY_KGM_ROUTE": "proxy", "TURKEY_KGM_PROXY_URL": f"http://127.0.0.1:{_closed_port()}",
           "TURKEY_KGM_PROXY_ALLOWED_NETWORK": "127.0.0.0/8"}
    assert await _check_relay(env) == 1


async def test_cli_through_proxy_checks_tls_to_kgm_and_the_allowlist(monkeypatch, capsys):
    handshakes = []

    async def fake_tls(writer, server_hostname, timeout):
        handshakes.append(server_hostname)
        return "TLSv1.3"

    monkeypatch.setattr(route, "_tls_handshake", fake_tls)
    async with _FakeConnectProxy(allow={"webihlaltakip.kgm.gov.tr:443"}) as proxy:
        code = await route._check_proxy(route.resolve_kgm_route(proxy.env), through=True, tls_handshake=fake_tls)
    out = capsys.readouterr().out
    assert code == 0, out
    assert proxy.targets == ["webihlaltakip.kgm.gov.tr:443", "example.com:443"]
    assert handshakes == ["webihlaltakip.kgm.gov.tr"]
    assert "certificate verified (no HTTP request sent)" in out
    assert "allowlist: CONNECT example.com:443 refused (HTTP 403): OK" in out


async def test_cli_through_proxy_fails_when_the_proxy_is_an_open_relay(capsys):
    async def fake_tls(writer, server_hostname, timeout):
        return "TLSv1.3"

    allow = {"webihlaltakip.kgm.gov.tr:443", "example.com:443"}
    async with _FakeConnectProxy(allow=allow) as proxy:
        code = await route._check_proxy(route.resolve_kgm_route(proxy.env), through=True, tls_handshake=fake_tls)
    assert code == 1
    assert "the proxy ALLOWED CONNECT to example.com:443" in capsys.readouterr().out


async def test_cli_through_proxy_fails_when_kgm_is_not_allowed(capsys):
    async with _FakeConnectProxy() as proxy:
        code = await route._check_proxy(route.resolve_kgm_route(proxy.env), through=True)
    assert code == 1
    assert "the proxy refused CONNECT to webihlaltakip.kgm.gov.tr:443 (HTTP 403)" in capsys.readouterr().out


async def test_cli_through_proxy_returns_when_kgm_is_silent_during_tls(monkeypatch, capsys):
    """CONNECT allowed, but nothing answers the ClientHello (KGM drops the Turkish IP):
    the check must FAIL in bounded time, not hang in wait_closed() after the cancelled start_tls."""
    monkeypatch.setattr(route, "_CLOSE_TIMEOUT_SECONDS", 1.0)
    async with _FakeConnectProxy(allow={"webihlaltakip.kgm.gov.tr:443"}) as proxy:
        code = await asyncio.wait_for(
            route._check_proxy(route.resolve_kgm_route(proxy.env), through=True, timeout=0.5), 20)
    out = capsys.readouterr().out
    assert code == 1, out
    assert "FAIL: TLS to webihlaltakip.kgm.gov.tr through the proxy failed (TimeoutError)" in out
    assert proxy.targets == ["webihlaltakip.kgm.gov.tr:443"]  # stops before the allowlist probe


async def test_cli_close_does_not_hang_on_a_stuck_writer():
    class StuckWriter:
        def __init__(self):
            self.aborted = False
            self.transport = self

        def close(self):
            pass

        async def wait_closed(self):
            await asyncio.Event().wait()  # never set: what asyncio does after a cancelled start_tls

        def abort(self):
            self.aborted = True

    writer = StuckWriter()
    await asyncio.wait_for(route._close(writer, timeout=0.2), 5)
    assert writer.aborted


async def test_cli_tls_handshake_uses_the_same_ca_store_as_the_proxy_client(monkeypatch):
    seen = {}
    real = route.httpx.create_ssl_context

    def recording(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    class Tls:
        def version(self):
            return "TLSv1.3"

    class Writer:
        async def start_tls(self, context, server_hostname):
            seen["hostname"] = server_hostname
            seen["verify"] = context.verify_mode

        def get_extra_info(self, name):
            return Tls() if name == "ssl_object" else None

    monkeypatch.setattr(route.httpx, "create_ssl_context", recording)
    assert await route._tls_handshake(Writer(), "webihlaltakip.kgm.gov.tr", 1.0) == "TLSv1.3"
    assert seen["trust_env"] is False and seen["hostname"] == "webihlaltakip.kgm.gov.tr"
    assert seen["verify"] == route.ssl.CERT_REQUIRED
