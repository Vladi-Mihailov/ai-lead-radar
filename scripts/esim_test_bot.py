"""TEST bot with the real eSIM section and a stand-in for the fines checks, for a check with a phone.

Runs on a workstation against the LOCAL order service only (the stand: `scripts/esim_demo/stand.py --serve` of the order
service). It needs a separate bot from @BotFather with «test» in its username, never a production one: a file outside
the repository with TEST_BOT_TOKEN=…. TELEGRAM_API_ID and TELEGRAM_API_HASH come from the same file or from another
--secrets file (the project's usual .env; nothing else is taken from it). Values are never printed. Fines are not checked:
a fixture answers instead of police.ge / KGM.

    python scripts/esim_test_bot.py --secrets <file> [--secrets <file>] --env <stand>/alr.env --bot GE --allow <Telegram ID>[,<ID>]
    python scripts/esim_test_bot.py --check --env <stand>/alr.env --bot GE --allow 1        (builds everything, connects nowhere)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from esim_demo_driver import ROOT, GeFixture, TrFixture, ge_keyboards, ge_register, read_env, tr_keyboards, tr_register  # noqa: E402
from telethon import TelegramClient  # noqa: E402
from telethon.sessions import MemorySession  # noqa: E402

from reader.esim_shop import build_esim_shop, run_esim_delivery_poller  # noqa: E402

KEYS = ("TEST_BOT_TOKEN", "TELEGRAM_API_ID", "TELEGRAM_API_HASH")


def build(client, code: str, env: dict[str, str], allowed: str, tmp: Path):
    prefix = "GESHTRAFBOT" if code == "GE" else "TURKEYBOT"
    if not env.get("ESIM_ORDERS_URL", "").startswith("http://127.0.0.1:"):
        raise SystemExit("the test bot talks to the local order service only")
    if not all(x.strip().isdigit() for x in allowed.split(",")):
        raise SystemExit("--allow: Telegram IDs separated by commas")
    env = {k: v for k, v in env.items() if "_ESIM_PUBLIC" not in k and "_ESIM_STARS" not in k}
    env[f"{prefix}_ESIM_ALLOWED_IDS"] = allowed
    keyboards = ge_keyboards if code == "GE" else tr_keyboards
    fixture = GeFixture(tmp) if code == "GE" else TrFixture()
    shop = build_esim_shop(code, env, main_menu=lambda t, uid: keyboards.main_menu_keyboard(is_trusted=t, user_id=uid),
                           main_menu_text="🧪 Тестовый бот: штрафы здесь не проверяются.",
                           reset_conversation=fixture.controller.reset_conversation)
    if shop is None:
        raise SystemExit("the eSIM section is off: check the env file")
    keyboards.ESIM_MENU_LABEL_FOR = shop.menu_label_for
    (ge_register if code == "GE" else tr_register)(
        client, fixture.controller, known_users_repository=fixture.known_users_repository if code == "GE" else None, esim=shop)
    return fixture, shop


async def run(client, shop, token: str) -> None:
    await client.connect()
    try:
        await client.sign_in(bot_token=token)
        name = (await client.get_me()).username or ""
        if "test" not in name.lower():
            raise SystemExit("refused: the username of a test bot must contain «test»")
        print(f"@{name} is running; Ctrl+C stops it", flush=True)
        await asyncio.gather(client.run_until_disconnected(), run_esim_delivery_poller(shop, client))
    finally:
        if client.is_connected() and await client.is_user_authorized():
            await client.log_out()               # the session lives in memory only: nothing stays signed in
        await client.disconnect()


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", type=Path, required=True)
    ap.add_argument("--bot", choices=["GE", "TR"], required=True)
    ap.add_argument("--allow", required=True)
    ap.add_argument("--secrets", type=Path, action="append", default=[])
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    secrets = {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "check"}
    if not a.check:
        if not a.secrets or any(ROOT in f.resolve().parents for f in a.secrets):
            raise SystemExit("--secrets: a file outside the repository")
        secrets = {k: v for f in a.secrets for k, v in read_env(f).items() if k in KEYS and v}
        missing = [k for k in KEYS if k not in secrets]
        if missing:
            raise SystemExit(f"--secrets: missing {', '.join(missing)}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        client = TelegramClient(MemorySession(), int(secrets["TELEGRAM_API_ID"]), secrets["TELEGRAM_API_HASH"])
        fixture, shop = build(client, a.bot, read_env(a.env), a.allow, Path(tmp))
        try:
            if a.check:
                print(f"ok   {a.bot}: {len(client.list_event_handlers())} handlers, section for {shop.settings.audience}; not connected")
            else:
                await run(client, shop, secrets["TEST_BOT_TOKEN"])
        finally:
            await shop.aclose()
            if hasattr(fixture, "close"):
                fixture.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
