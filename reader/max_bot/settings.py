"""Настройки MAX-ботов — ТОЛЬКО из окружения, не из config.yaml и не из
репозитория. В production переменные лежат в защищённом файле на сервере
(/etc/ai-lead-radar/max-<bot>.env, root, 0600; его создаёт
scripts/max_setup_secrets.py) и подключаются systemd drop-in'ом к процессу
Telegram-бота той же страны (см. docs/max-bots.md). Токен и секрет webhook
не попадают в логи, исключения и repr.

MAX-бот работает ВНУТРИ процесса Telegram-бота своей страны (turkeybot —
Турция, geshtrafbot — Грузия) и пользуется его проверками, лимитами и
очередями. Выключатель — отдельно для каждой страны.

Переменные (bot = TR или GE):
  MAX_<bot>_ENABLED          on — MAX-бот запускается; off, пусто, нет
                             переменной или опечатка — ВЫКЛЮЧЕН (по умолчанию)
  MAX_<bot>_BOT_TOKEN        токен бота (business.max.ru -> Чат-боты)
  MAX_<bot>_WEBHOOK_SECRET   секрет X-Max-Bot-Api-Secret, [A-Za-z0-9_-]{16,256}
  MAX_<bot>_WEBHOOK_URL      публичный https-адрес webhook (только для
                             проверки подписки при старте; сама подписка —
                             отдельным согласованным шагом)
  MAX_<bot>_WEBHOOK_HOST     адрес локального listener'а (127.0.0.1)
  MAX_<bot>_WEBHOOK_PORT     порт (TR 8782, GE 8781)
  MAX_<bot>_WEBHOOK_PATH     путь (/max/tr/webhook, /max/ge/webhook)
  MAX_<bot>_ACCESS           allowlist (по умолчанию) — только MAX ID из списка
                             допуска (scripts/max_bot_admin.py allow); public —
                             все (только по отдельному решению владельца)
  MAX_<bot>_MODE             webhook (по умолчанию) | polling (только локальная
                             разработка: MAX не рекомендует polling для production)
  MAX_API_BASE_URL           https://platform-api2.max.ru
  MAX_CA_BUNDLE              файл с корневым сертификатом Минцифры (Russian
                             Trusted Root CA) — им проверяется ТОЛЬКО TLS MAX API,
                             системное хранилище сертификатов не меняется
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from reader.max_bot.api import DEFAULT_BASE_URL

logger = logging.getLogger(__name__)

# MAX допускает 5-256 символов ^[\w-]+$; свой секрет делаем не короче 16.
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_DEFAULTS = {
    "ge": {"port": 8781, "path": "/max/ge/webhook", "name": "Грузия"},
    "tr": {"port": 8782, "path": "/max/tr/webhook", "name": "Турция"},
}
ACCESS_ALLOWLIST = "allowlist"
ACCESS_PUBLIC = "public"


class MaxConfigError(Exception):
    pass


def enabled_env_name(bot: str) -> str:
    return f"MAX_{bot.upper()}_ENABLED"


def max_bot_enabled(bot: str, env: Mapping[str, str]) -> bool:
    """Выключатель MAX-бота страны: включает только явное "on". Одна строка
    лога при старте процесса; значение переменной в лог не пишется."""
    if bot not in _DEFAULTS:
        raise MaxConfigError("bot должен быть 'ge' или 'tr'")
    name = enabled_env_name(bot)
    raw = (env.get(name) or "").strip().lower()
    label = f"MAX {bot.upper()} ({_DEFAULTS[bot]['name']})"
    if raw == "on":
        logger.info("✔ %s: включён (%s=on)", label, name)
        return True
    if raw in ("", "off"):
        logger.info("%s: выключен (%s=off) — MAX-бот не запускается", label, name)
    else:
        logger.warning("%s: %s — неизвестное значение (ожидается on или off), MAX-бот ВЫКЛЮЧЕН", label, name)
    return False


@dataclass(frozen=True)
class MaxBotConfig:
    bot: str
    token: str = field(repr=False)
    mode: str
    webhook_secret: str | None = field(repr=False)
    webhook_url: str | None
    webhook_host: str
    webhook_port: int
    webhook_path: str
    access: str
    api_base_url: str
    ca_bundle: str | None

    @property
    def tls_verify(self) -> bool | str:
        return self.ca_bundle or True

    @property
    def public_access(self) -> bool:
        return self.access == ACCESS_PUBLIC


def load_max_bot_config(bot: str, env: Mapping[str, str]) -> MaxBotConfig:
    if bot not in _DEFAULTS:
        raise MaxConfigError("bot должен быть 'ge' или 'tr'")
    prefix = f"MAX_{bot.upper()}_"
    defaults = _DEFAULTS[bot]

    token = (env.get(prefix + "BOT_TOKEN") or "").strip()
    if not token:
        raise MaxConfigError(f"{prefix}BOT_TOKEN не задан")

    mode = (env.get(prefix + "MODE") or "webhook").strip().lower()
    if mode not in ("webhook", "polling"):
        raise MaxConfigError(f"{prefix}MODE: webhook или polling")

    secret = (env.get(prefix + "WEBHOOK_SECRET") or "").strip() or None
    if mode == "webhook" and (secret is None or not _SECRET_RE.match(secret)):
        raise MaxConfigError(f"{prefix}WEBHOOK_SECRET обязателен для webhook: 16-256 символов [A-Za-z0-9_-]")

    webhook_url = (env.get(prefix + "WEBHOOK_URL") or "").strip() or None
    if webhook_url is not None and not webhook_url.startswith("https://"):
        raise MaxConfigError(f"{prefix}WEBHOOK_URL должен начинаться с https://")

    port_raw = (env.get(prefix + "WEBHOOK_PORT") or str(defaults["port"])).strip()
    if not port_raw.isdigit() or not 1 <= int(port_raw) <= 65535:
        raise MaxConfigError(f"{prefix}WEBHOOK_PORT: число 1-65535")

    path = (env.get(prefix + "WEBHOOK_PATH") or defaults["path"]).strip()
    if not path.startswith("/"):
        raise MaxConfigError(f"{prefix}WEBHOOK_PATH должен начинаться с /")

    access = (env.get(prefix + "ACCESS") or ACCESS_ALLOWLIST).strip().lower()
    if access not in (ACCESS_ALLOWLIST, ACCESS_PUBLIC):
        raise MaxConfigError(f"{prefix}ACCESS: allowlist или public")

    return MaxBotConfig(
        bot=bot,
        token=token,
        mode=mode,
        webhook_secret=secret,
        webhook_url=webhook_url,
        webhook_host=(env.get(prefix + "WEBHOOK_HOST") or "127.0.0.1").strip(),
        webhook_port=int(port_raw),
        webhook_path=path,
        access=access,
        api_base_url=(env.get("MAX_API_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/"),
        ca_bundle=(env.get("MAX_CA_BUNDLE") or "").strip() or None,
    )
