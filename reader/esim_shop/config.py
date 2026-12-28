"""Настройки раздела eSIM в ботах штрафов. Ошибка настройки выключает раздел, а не бота."""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

LABELS = {"GE": "📶 Интернет в Грузии", "TR": "📶 Интернет в Турции"}
_PREFIX = {"GE": "GESHTRAFBOT", "TR": "TURKEYBOT"}
_TRUE = ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EsimShopSettings:
    bot_code: str                      # GE | TR — сервис всё равно определяет бота по ключу
    label: str
    orders_url: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 8.0
    poll_interval_seconds: float = 3.0


def _is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_esim_shop_settings(bot_code: str, env: Mapping[str, str]) -> EsimShopSettings | None:
    """None — раздел выключен (по умолчанию) или настроен неверно (тогда предупреждение в лог)."""
    prefix = _PREFIX[bot_code]
    if env.get(f"{prefix}_ESIM_ENABLED", "").strip().lower() not in _TRUE:
        return None
    url = env.get("ESIM_ORDERS_URL", "http://127.0.0.1:18090").strip().rstrip("/")
    if not _is_loopback(url):
        # Этап 1: сервис заказов только на этом же хосте (127.0.0.1); внешний адрес — отдельное решение.
        logger.warning("eSIM: ESIM_ORDERS_URL должен указывать на 127.0.0.1 — раздел выключен")
        return None
    key = env.get(f"{prefix}_ESIM_API_KEY", "").strip()
    if len(key) < 24:
        logger.warning("eSIM: %s_ESIM_API_KEY не задан или короче 24 символов — раздел выключен", prefix)
        return None
    try:
        interval = float(env.get("ESIM_ORDERS_POLL_SECONDS", "3") or 3)
    except ValueError:
        interval = 3.0
    try:
        timeout = float(env.get("ESIM_ORDERS_TIMEOUT_SECONDS", "8") or 8)
    except ValueError:
        timeout = 8.0
    return EsimShopSettings(bot_code=bot_code, label=LABELS[bot_code], orders_url=url, api_key=key,
                            timeout_seconds=max(2.0, min(timeout, 60.0)),
                            poll_interval_seconds=max(1.0, min(interval, 60.0)))
