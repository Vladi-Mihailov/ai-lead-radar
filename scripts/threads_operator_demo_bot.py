"""Интерактивное демо рабочего места операторов «💊 Медицина | Тбилиси»
в отдельном ТЕСТОВОМ Telegram-боте.

    python scripts/threads_operator_demo_bot.py            # запустить (Ctrl+C — остановить)
    python scripts/threads_operator_demo_bot.py --reset    # начать демо заново
    python scripts/threads_operator_demo_bot.py --operator 123456789:Тест:admin   # добавить участника

Токен — THREADS_DEMO_BOT_TOKEN в .env (бота создаёт владелец у @BotFather).
Скрипт откажется работать с токеном, совпадающим с любой другой переменной
окружения с TOKEN в имени (production-боты), и не печатает токен.

Участники — из config/threads_directions.yaml (operator_queue.operators):
каждый должен один раз открыть бота и нажать /start — иначе Telegram не даёт
боту писать первым. Данные — data/threads_operator_demo/ (синтетика)."""

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from reader.threads_monitor import demo_bot  # noqa: E402
from reader.threads_monitor.config import ROLE_ADMIN, ROLE_OPERATOR, load_threads_config  # noqa: E402

DATA_DIR = PROJECT_ROOT / "data" / "threads_operator_demo"
TOKEN_VAR = "THREADS_DEMO_BOT_TOKEN"


def _operators(cfg, extra: list[str]):
    q = cfg.operator_queue
    out = [(uid, label, q.role(uid) or ROLE_OPERATOR) for uid, label in q.operators]
    for raw in extra:
        uid, _, rest = raw.partition(":")
        label, _, role = rest.partition(":")
        role = role or ROLE_OPERATOR
        if not uid.isdigit() or role not in (ROLE_ADMIN, ROLE_OPERATOR):
            raise SystemExit(f"--operator id:подпись:admin|operator, получено {raw!r}")
        out = [o for o in out if o[0] != int(uid)] + [(int(uid), label or f"Оператор {uid}", role)]
    return out


def _token() -> str:
    load_dotenv(PROJECT_ROOT / ".env")
    token = os.getenv(TOKEN_VAR, "").strip()
    if not token:
        raise SystemExit(
            f"{TOKEN_VAR} не задан. Создайте отдельного тестового бота у @BotFather и запишите токен в .env "
            f"строкой {TOKEN_VAR}=… (не присылайте токен в чат)."
        )
    # Любая переменная с TOKEN в имени: у штрафботов это GESHTRAFBOT_TOKEN,
    # TURKEYBOT_TOKEN — без суффикса _BOT_TOKEN.
    for name, value in os.environ.items():
        if name != TOKEN_VAR and "TOKEN" in name.upper() and value.strip() == token:
            raise SystemExit(f"{TOKEN_VAR} совпадает с {name}: демо запускается только в отдельном тестовом боте.")
    return token


async def _run(args) -> int:
    base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    cfg = demo_bot.demo_config(base, DATA_DIR, operators=_operators(base, args.operator))
    token = _token()
    async with httpx.AsyncClient() as http:
        api = demo_bot.BotApi(http, token)
        me = await api.call("getMe")
        print(f"Демо-бот: @{me.get('username')} · участники: "
              + ", ".join(f"{label} ({role})" for _uid, label, role in _operators(base, args.operator)))
        bot = demo_bot.DemoBot(cfg, api, DATA_DIR, drip_seconds=args.drip_seconds)
        try:
            if args.reset:
                await bot.reset()
            print("Откройте бота в Telegram и нажмите /start. Остановить — Ctrl+C.")
            await bot.run_forever()
        finally:
            bot.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--reset", action="store_true", help="очистить демо-очередь и начать заново")
    parser.add_argument("--operator", action="append", default=[], help="id:подпись:admin|operator")
    parser.add_argument("--drip-seconds", type=int, default=90, help="как часто приходит новое обсуждение")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx пишет URL запросов — в нём токен
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
