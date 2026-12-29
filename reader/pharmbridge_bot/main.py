"""Точка входа клиентского бота «ФармМост | Тбилиси» — ОТДЕЛЬНЫЙ процесс.

    python -m reader.pharmbridge_bot.main            # Telegram (нужны client_bot.enabled: true
                                                     # и PHARMBRIDGE_BOT_TOKEN, TELEGRAM_API_ID/HASH в .env)
    python -m reader.pharmbridge_bot.main --console  # тот же сценарий в консоли, без Telegram,
                                                     # отдельная тестовая БД

Ни один существующий процесс этот модуль не импортирует и не запускает.
Бота у BotFather создаёт владелец; токен — только из окружения, в лог не
пишется. Продажа, оплата и доставка не реализованы.
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.pharmbridge.config import PharmBridgeConfig, PharmBridgeConfigError, load_pharmbridge_config
from reader.pharmbridge.factory import build_survey, open_store
from reader.pharmbridge.storage import PharmBridgeStore

CONFIG_PATH = PROJECT_ROOT / "config" / "pharmbridge.yaml"
CONSOLE_DB = PROJECT_ROOT / "data" / "pharmbridge_demo" / "console.db"
PURGE_EVERY_SECONDS = 3600

logger = logging.getLogger(__name__)


class StartupError(Exception):
    """Бот не может быть запущен (понятная причина для оператора)."""


def check_startup(cfg: PharmBridgeConfig, env: dict) -> tuple[str, int, str]:
    """(token, api_id, api_hash) или StartupError — без печати секретов."""
    if not cfg.client_bot_enabled:
        raise StartupError("client_bot.enabled: false в config/pharmbridge.yaml — бот не запускается.")
    token = env.get(cfg.token_env_var)
    if not token:
        raise StartupError(f"{cfg.token_env_var} не задан в окружении (.env). Бота у BotFather создаёт владелец.")
    try:
        api_id = int(env["TELEGRAM_API_ID"])
        api_hash = env["TELEGRAM_API_HASH"]
    except (KeyError, ValueError) as exc:
        raise StartupError("TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы в окружении.") from exc
    return token, api_id, api_hash


async def purge_loop(store: PharmBridgeStore) -> None:
    while True:
        try:
            erased = store.purge_expired(datetime.now(timezone.utc))
            if erased:
                logger.info("фармМост: стёрто контактов с истёкшим сроком: %d", erased)
        except Exception as exc:  # noqa: BLE001
            logger.warning("фармМост: очистка не удалась (%s)", type(exc).__name__)
        await asyncio.sleep(PURGE_EVERY_SECONDS)


async def run_telegram(cfg: PharmBridgeConfig) -> None:
    from dotenv import load_dotenv
    from telethon import TelegramClient

    from reader.pharmbridge_bot.handlers import register

    load_dotenv()
    token, api_id, api_hash = check_startup(cfg, dict(os.environ))
    store = open_store(cfg)
    survey = build_survey(cfg, store)
    session = cfg.resolve(cfg.session_file)
    session.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session), api_id, api_hash)
    register(client, survey)
    purge_task = None
    try:
        await client.start(bot_token=token)
        logger.info("✔ Клиентский бот «ФармМост» подключён (%s)", "тестовый режим" if cfg.test_mode else "боевой режим")
        purge_task = asyncio.create_task(purge_loop(store))
        await client.run_until_disconnected()
    finally:
        if purge_task is not None:
            purge_task.cancel()
        store.close()


def run_console(cfg: PharmBridgeConfig, db: Path) -> None:
    """Сценарий в консоли: цифра — нажать кнопку, текст — сообщение,
    /media — «прислать фото», /start, /cancel, /help, /quit."""
    if db.resolve() == cfg.resolve(cfg.db_file).resolve():
        raise StartupError("Консольный режим пишет только в отдельную тестовую БД, не в боевую.")
    store = PharmBridgeStore(db, timezone_name=cfg.timezone)
    survey = build_survey(cfg, store)
    chat = 1
    reply = survey.start(chat, username="@console_user")
    try:
        while True:
            print("\n" + reply.text)
            flat = [b for row in reply.rows for b in row]
            for i, (label, _) in enumerate(flat, 1):
                print(f"  [{i}] {label}")
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if line == "/quit":
                break
            if line.isdigit() and 1 <= int(line) <= len(flat):
                result = survey.press(chat, flat[int(line) - 1][1])
            elif line == "/media":
                result = survey.media(chat)
            elif line == "/start":
                result = survey.start(chat, username="@console_user")
            elif line == "/cancel":
                result = survey.cancel(chat)
            elif line == "/help":
                result = survey.help(chat)
            else:
                result = survey.text(chat, line, username="@console_user")
            if result is not None:
                reply = result
    finally:
        store.close()
    print(f"\nТестовая БД: {db}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Клиентский бот «ФармМост | Тбилиси»")
    parser.add_argument("--console", action="store_true", help="сценарий в консоли, без Telegram")
    parser.add_argument("--db", type=Path, default=CONSOLE_DB, help="тестовая БД для --console")
    args = parser.parse_args()
    try:
        cfg = load_pharmbridge_config(CONFIG_PATH, root=PROJECT_ROOT)
        if args.console:
            run_console(cfg, args.db if args.db.is_absolute() else PROJECT_ROOT / args.db)
            return
        from reader.logging_setup import setup_logging
        setup_logging("INFO")
        asyncio.run(run_telegram(cfg))
    except (StartupError, PharmBridgeConfigError) as exc:
        print(f"Бот не запущен: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")


if __name__ == "__main__":
    main()
