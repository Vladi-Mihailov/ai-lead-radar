"""Настройки раздела eSIM в ботах штрафов. Ошибка настройки выключает раздел, а не бота.
Те же настройки с приставкой ESIMBOT — у отдельного eSIM-бота (reader/esim_bot): он с ошибкой не запускается.

Кому виден раздел (fail closed):
- `<BOT>_ESIM_ALLOWED_IDS="id1,id2"` — только этим Telegram ID (этап «только владелец»). Список
  важнее `<BOT>_ESIM_PUBLIC`: при обоих заданных раздел остаётся закрытым для остальных.
- `<BOT>_ESIM_PUBLIC=1` при ПУСТОМ списке — всем.
- Флаг включён, но нет ни списка, ни `PUBLIC=1` — раздел скрыт от всех (build_esim_shop -> None).
- В списке есть не-число — раздел выключен целиком: опечатка не должна открыть продажи всем.

`<BOT>_ESIM_STARS=1` — бот принимает оплату Telegram Stars (счета XTR, pre_checkout, successful_payment,
возвраты, /paysupport и /terms). По умолчанию выключено: тогда ни одного обработчика оплаты нет.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

LABELS = {"GE": "📶 Интернет в Грузии", "TR": "📶 Интернет в Турции", "ES": "eSIM-бот"}   # ES — только для журнала
_PREFIX = {"GE": "GESHTRAFBOT", "TR": "TURKEYBOT", "ES": "ESIMBOT"}
_TRUE = ("1", "true", "yes", "on")
_ID_RE = re.compile(r"^[0-9]{1,20}$")


@dataclass(frozen=True)
class EsimShopSettings:
    bot_code: str                      # GE | TR | ES — сервис всё равно определяет бота по ключу
    label: str
    orders_url: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 8.0
    poll_interval_seconds: float = 3.0
    allowed_ids: frozenset[int] = frozenset()   # не пусто — только эти пользователи
    public: bool = False                        # True — всем (только при пустом allowed_ids)
    stars_enabled: bool = False

    def allows(self, user_id: int | None) -> bool:
        """Видит ли пользователь раздел и может ли им пользоваться. Неизвестный id — нет."""
        if user_id is None:
            return False
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False
        if self.allowed_ids:
            return uid in self.allowed_ids
        return self.public

    @property
    def audience(self) -> str:
        """Для журнала запуска: без самих ID."""
        if self.allowed_ids:
            return f"только допущенные ({len(self.allowed_ids)})"
        return "все пользователи" if self.public else "никто"


def _is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _flag(env: Mapping[str, str], name: str) -> bool:
    return (env.get(name) or "").strip().lower() in _TRUE


def parse_allowed_ids(raw: str | None) -> frozenset[int] | None:
    """"1, 2 3" -> {1, 2, 3}; "" -> пусто; любой не-числовой элемент -> None (ошибка настройки)."""
    tokens = [t for t in re.split(r"[,\s;]+", (raw or "").strip()) if t]
    if not all(_ID_RE.match(t) for t in tokens):
        return None
    return frozenset(int(t) for t in tokens)


def _orders_url(env: Mapping[str, str]) -> str | None:
    url = env.get("ESIM_ORDERS_URL", "http://127.0.0.1:18090").strip().rstrip("/")
    # Этап 1: сервис заказов только на этом же хосте (127.0.0.1); внешний адрес — отдельное решение.
    return url if _is_loopback(url) else None


def _api_key(prefix: str, env: Mapping[str, str]) -> str | None:
    key = env.get(f"{prefix}_ESIM_API_KEY", "").strip()
    return key if len(key) >= 24 else None


def _timings(env: Mapping[str, str]) -> tuple[float, float]:
    """(timeout, poll interval) в допустимых пределах."""
    try:
        interval = float(env.get("ESIM_ORDERS_POLL_SECONDS", "3") or 3)
    except ValueError:
        interval = 3.0
    try:
        timeout = float(env.get("ESIM_ORDERS_TIMEOUT_SECONDS", "8") or 8)
    except ValueError:
        timeout = 8.0
    return max(2.0, min(timeout, 60.0)), max(1.0, min(interval, 60.0))


def load_orders_connection(bot_code: str, env: Mapping[str, str]) -> EsimShopSettings | None:
    """Только связь с сервисом заказов (адрес и ключ бота), без флагов раздела: для повтора уже принятых
    оплат Stars, когда раздел или Stars выключены. Раздел такие настройки никому не открывают
    (allows() — всегда нет). None — адрес не 127.0.0.1 или ключ короче 24 символов (без записи в лог)."""
    prefix = _PREFIX[bot_code]
    url, key = _orders_url(env), _api_key(prefix, env)
    if url is None or key is None:
        return None
    timeout, interval = _timings(env)
    return EsimShopSettings(bot_code=bot_code, label=LABELS[bot_code], orders_url=url, api_key=key,
                            timeout_seconds=timeout, poll_interval_seconds=interval)


def load_esim_shop_settings(bot_code: str, env: Mapping[str, str]) -> EsimShopSettings | None:
    """None — раздел выключен (по умолчанию), скрыт от всех или настроен неверно (предупреждение в лог)."""
    prefix = _PREFIX[bot_code]
    if not _flag(env, f"{prefix}_ESIM_ENABLED"):
        return None
    url = _orders_url(env)
    if url is None:
        logger.warning("eSIM: ESIM_ORDERS_URL должен указывать на 127.0.0.1 — раздел выключен")
        return None
    key = _api_key(prefix, env)
    if key is None:
        logger.warning("eSIM: %s_ESIM_API_KEY не задан или короче 24 символов — раздел выключен", prefix)
        return None
    allowed = parse_allowed_ids(env.get(f"{prefix}_ESIM_ALLOWED_IDS"))
    if allowed is None:
        logger.warning("eSIM: %s_ESIM_ALLOWED_IDS — только числовые Telegram ID через запятую; "
                       "раздел выключен", prefix)
        return None
    public = _flag(env, f"{prefix}_ESIM_PUBLIC")
    if not allowed and not public:
        logger.warning("eSIM: %s_ESIM_ENABLED включён, но нет ни %s_ESIM_ALLOWED_IDS, ни %s_ESIM_PUBLIC=1 — "
                       "раздел скрыт от всех", prefix, prefix, prefix)
        return None
    if allowed and public:
        logger.warning("eSIM: заданы и %s_ESIM_ALLOWED_IDS, и %s_ESIM_PUBLIC — раздел только для списка; "
                       "для продаж всем очистите список", prefix, prefix)
        public = False
    timeout, interval = _timings(env)
    return EsimShopSettings(bot_code=bot_code, label=LABELS[bot_code], orders_url=url, api_key=key,
                            timeout_seconds=timeout, poll_interval_seconds=interval,
                            allowed_ids=allowed, public=public,
                            stars_enabled=_flag(env, f"{prefix}_ESIM_STARS"))
