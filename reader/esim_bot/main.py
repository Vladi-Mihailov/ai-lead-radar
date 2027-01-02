"""Процесс бота @eSIM_AM_GE_TR_bot: продажа eSIM и ничего больше.

    python -m reader.esim_bot.main          (deploy/ai-lead-radar-esimbot.service)

Отдельный процесс со своим токеном (только ESIMBOT_TOKEN), своей Telethon-сессией (data/sessions/esimbot) и своим ключом к
сервису заказов. С ботами штрафов и config.yaml не связан. Неверные настройки или токен — выход с кодом 78 и понятной
строкой: systemd такой процесс не перезапускает. Обрыв связи — обычная ошибка: systemd запускает бота заново.

По сигналу остановки бот даёт начатым ответам закончиться и отключается, сохранив, до какого места прочитаны сообщения:
написанное за время перезапуска он получит при следующем старте (catch_up). Уровень журнала всегда INFO: на DEBUG Telethon
пишет содержимое запросов, а в нём токен и сообщения клиентов.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import sys
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402
from telethon import TelegramClient  # noqa: E402
from telethon.errors import AccessTokenExpiredError, AccessTokenInvalidError, ApiIdInvalidError  # noqa: E402

from reader.esim_bot.shop import EsimBotShop, build_esim_bot, register  # noqa: E402
from reader.esim_shop import run_esim_delivery_poller  # noqa: E402
from reader.logging_setup import setup_logging  # noqa: E402
from reader.settings import ConfigError  # noqa: E402

logger = logging.getLogger("reader.esim_bot.main")      # не __name__: при запуске через -m он «__main__»

SESSION_PATH = PROJECT_ROOT / "data" / "sessions" / "esimbot"
EXIT_CONFIG = 78                    # RestartPreventExitStatus в systemd-юните
STOP_SECONDS = 10.0                 # меньше TimeoutStopSec юнита
_TOKEN = re.compile(r"\d{5,20}:[A-Za-z0-9_-]{30,}")


def read_secrets(env: Mapping[str, str]) -> tuple[str, int, str]:
    """(токен, api_id, api_hash). Значения не попадают ни в журнал, ни в текст ошибки."""
    names = ("ESIMBOT_TOKEN", "TELEGRAM_API_ID", "TELEGRAM_API_HASH")
    values = [(env.get(name) or "").strip() for name in names]
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        raise ConfigError("не заданы переменные окружения: " + ", ".join(missing))
    token, api_id, api_hash = values
    if not _TOKEN.fullmatch(token):
        raise ConfigError("ESIMBOT_TOKEN не похож на токен бота из @BotFather")
    if not api_id.isdigit():
        raise ConfigError("TELEGRAM_API_ID должен быть числом")
    return token, int(api_id), api_hash


def _stop_on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(number, stop.set)
        except (NotImplementedError, RuntimeError):     # Windows: Ctrl+C прерывает asyncio.run сам
            return


async def work(client, shop: EsimBotShop, stop: asyncio.Event) -> None:
    """До сигнала остановки. Связь с Telegram закрылась сама или упала доставка — исключение."""
    online = asyncio.create_task(client.run_until_disconnected())
    outbox = asyncio.create_task(run_esim_delivery_poller(shop, client, stop=stop))
    asked = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({online, outbox, asked}, return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            await asyncio.wait({outbox}, timeout=STOP_SECONDS / 2)
            await shop.finish(STOP_SECONDS / 2)
            return
        for task in done:
            task.result()
        raise ConnectionError("связь с Telegram закрыта")
    finally:
        for task in (online, outbox, asked):
            task.cancel()
        await asyncio.gather(online, outbox, asked, return_exceptions=True)


async def run(env: Mapping[str, str]) -> None:
    setup_logging("INFO")
    token, api_id, api_hash = read_secrets(env)
    shop = build_esim_bot(env)
    stop = asyncio.Event()
    _stop_on_signals(stop)
    SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION_PATH), api_id, api_hash, catch_up=True)
    try:
        await shop.refresh_config()                     # сервис может ещё запускаться: это не ошибка, а неверный ключ — ошибка
        if shop.client.unauthorized:
            raise ConfigError("сервис заказов не принял ESIMBOT_ESIM_API_KEY")
        register(client, shop)
        try:
            await client.start(bot_token=token)
        except (AccessTokenExpiredError, AccessTokenInvalidError):
            raise ConfigError("Telegram не принял ESIMBOT_TOKEN: токен отозван или введён с ошибкой") from None
        except ApiIdInvalidError:
            raise ConfigError("Telegram не принял TELEGRAM_API_ID и TELEGRAM_API_HASH") from None
        me = await client.get_me()
        logger.info("✔ @%s подключён (id=%s), покупать могут: %s", me.username, me.id, shop.settings.audience)
        await work(client, shop, stop)
        logger.info("бот остановлен")
    finally:
        await client.disconnect()
        await shop.aclose()


def main() -> None:
    load_dotenv()                                       # TELEGRAM_API_ID / _HASH — общие для всех процессов проекта
    try:
        asyncio.run(run(os.environ))
    except ConfigError as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        sys.exit(EXIT_CONFIG)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")


if __name__ == "__main__":
    main()
