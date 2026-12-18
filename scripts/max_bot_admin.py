"""Служебные действия MAX-ботов (см. docs/max-bots.md).

Действия с MAX API — от root (файл секретов читается только root):

    python scripts/max_bot_admin.py tr me
    python scripts/max_bot_admin.py tr subscriptions
    python scripts/max_bot_admin.py tr subscribe        # адрес — MAX_TR_WEBHOOK_URL
    python scripts/max_bot_admin.py tr unsubscribe
    python scripts/max_bot_admin.py tr set-commands

Список допуска — от пользователя бота (sudo -u leadradar -H ...), не от root:

    python scripts/max_bot_admin.py tr allow 123456789
    python scripts/max_bot_admin.py tr revoke 123456789
    python scripts/max_bot_admin.py tr allowed
    python scripts/max_bot_admin.py tr pause     # быстрый откат без перезапуска
    python scripts/max_bot_admin.py tr resume
    python scripts/max_bot_admin.py tr status

Настройки — из --env-file (по умолчанию /etc/ai-lead-radar/max-<bot>.env,
его создаёт scripts/max_setup_secrets.py) и config/config.yaml (путь к БД).
Токен и секрет webhook в вывод не попадают.

subscribe/unsubscribe/set-commands меняют настройки бота в MAX — только в
рамках согласованного запуска. allow/revoke меняют список допуска сразу,
без перезапуска процессов.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import dotenv_values  # noqa: E402

from reader.max_bot.api import MaxApi, MaxApiError  # noqa: E402
from reader.max_bot.settings import MaxConfigError, load_max_bot_config  # noqa: E402
from reader.max_bot.storage import MaxBotStorage  # noqa: E402
from reader.max_bot.updates import SUPPORTED_UPDATE_TYPES  # noqa: E402

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"
COMMANDS = [
    ("start", "Главное меню"),
    ("help", "Справка"),
    ("cancel", "Отменить текущее действие"),
]
_API_ACTIONS = ("me", "subscriptions", "subscribe", "unsubscribe", "set-commands")
_ACCESS_ACTIONS = ("allow", "revoke", "allowed", "pause", "resume", "status")


def _env(env_file: str) -> dict[str, str]:
    values = {key: value for key, value in dotenv_values(env_file).items() if value is not None}
    return {**os.environ, **values}


async def _run_api(args, env: dict[str, str]) -> int:
    config = load_max_bot_config(args.bot, env)
    api = MaxApi(config.token, base_url=config.api_base_url, verify=config.tls_verify)
    try:
        if args.action == "me":
            me = await api.get_me()
            print(f"@{me.get('username')} name={me.get('first_name')}")
        elif args.action == "subscriptions":
            subscriptions = await api.subscriptions()
            print(f"Подписок: {len(subscriptions)}")
            for subscription in subscriptions:
                mark = "  (наш адрес)" if subscription.get("url") == config.webhook_url else ""
                print(f"- {subscription.get('url')} {subscription.get('update_types')}{mark}")
        elif args.action in ("subscribe", "unsubscribe"):
            if config.webhook_url is None:
                print(f"MAX_{args.bot.upper()}_WEBHOOK_URL не задан.", file=sys.stderr)
                return 2
            if args.action == "subscribe":
                await api.subscribe(config.webhook_url, secret=config.webhook_secret,
                                    update_types=SUPPORTED_UPDATE_TYPES)
                print("Подписка webhook создана.")
            else:
                await api.unsubscribe(config.webhook_url)
                print("Подписка webhook удалена.")
        elif args.action == "set-commands":
            await api.set_commands(COMMANDS)
            print("Команды бота обновлены.")
    except MaxApiError as exc:
        print(f"MAX API: status={exc.status} code={exc.code} message={exc.message}", file=sys.stderr)
        return 1
    finally:
        await api.close()
    return 0


def _run_access(args) -> int:
    from reader.settings import load_settings

    if getattr(os, "geteuid", lambda: -1)() == 0:
        # root мог бы создать служебные файлы SQLite (-wal/-shm) со своим
        # владельцем, и боты потеряли бы доступ к БД.
        print("Список допуска меняется от пользователя бота: sudo -u leadradar -H "
              "/home/leadradar/.venv/bin/python scripts/max_bot_admin.py ...", file=sys.stderr)
        return 2

    settings = load_settings(CONFIG_PATH)
    storage = MaxBotStorage(settings.app.users_db_file, bot=args.bot)
    try:
        if args.action in ("pause", "resume"):
            storage.set_paused(args.action == "pause")
            print(f"MAX {args.bot.upper()}: " + ("на паузе — события и уведомления не обрабатываются."
                                                if args.action == "pause" else "пауза снята."))
            return 0
        if args.action == "status":
            print(f"MAX {args.bot.upper()}: {'на паузе' if storage.is_paused() else 'работает (если включён)'}, "
                  f"в списке допуска: {len(storage.list_allowed())}")
            return 0
        if args.action == "allowed":
            ids = storage.list_allowed()
            print(f"В списке допуска MAX {args.bot.upper()}: {len(ids)}")
            for max_user_id in ids:
                print(f"- {max_user_id}")
            return 0
        if args.max_user_id is None or not args.max_user_id.isdigit():
            print("Нужен числовой MAX ID.", file=sys.stderr)
            return 2
        max_user_id = int(args.max_user_id)
        if args.action == "allow":
            added = storage.allow(max_user_id)
            print("Добавлен в список допуска." if added else "Уже был в списке допуска.")
        else:
            removed = storage.revoke(max_user_id)
            print("Удалён из списка допуска." if removed else "В списке допуска его не было.")
        return 0
    finally:
        storage.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bot", choices=["ge", "tr"])
    parser.add_argument("action", choices=[*_API_ACTIONS, *_ACCESS_ACTIONS])
    parser.add_argument("max_user_id", nargs="?")
    parser.add_argument("--env-file", default=None, help="по умолчанию /etc/ai-lead-radar/max-<bot>.env")
    args = parser.parse_args()
    if args.action in _ACCESS_ACTIONS:
        sys.exit(_run_access(args))
    env_file = args.env_file or f"/etc/ai-lead-radar/max-{args.bot}.env"
    if not os.path.isfile(env_file):
        print(f"Нет файла настроек {env_file} (см. scripts/max_setup_secrets.py).", file=sys.stderr)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(_run_api(args, _env(env_file))))
    except MaxConfigError as exc:
        print(f"Ошибка настройки: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
