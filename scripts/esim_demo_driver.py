"""Demo driver of «📶 Интернет в Грузии / Турции» against the LOCAL demo order service (127.0.0.1:18090).

Runs the real fines-bot handlers (reader.public_bot / reader.turkey_bot with the eSIM section) on a fake
Telegram client: fictional users, no tokens, no network except loopback. Each phase appends the screens
it saw to a Markdown file.

    .venv\\Scripts\\python.exe scripts\\esim_demo_driver.py --phase client --env <demo>\\alr.env --out <md> --state <json>
    .venv\\Scripts\\python.exe scripts\\esim_demo_driver.py --phase after  --env <demo>\\alr.env --out <md> --state <json>

client: GE and TR customers choose a tariff, check compatibility/installation, order, pay (TEST), receive the
        DEMO installation QR, see «Мои eSIM», ask for a repeat delivery and for operator help.
after:  a customer of a manager's DM order opens the one-time link (/start esim_…) and gets the eSIM in the bot;
        the GE customer receives the operator's message and the «returned to you» notice.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from reader.esim_shop import build_esim_shop  # noqa: E402
from reader.public_bot import keyboards as ge_keyboards  # noqa: E402
from reader.public_bot.handlers import register as ge_register  # noqa: E402
from reader.turkey_bot import keyboards as tr_keyboards  # noqa: E402
from reader.turkey_bot.handlers import register as tr_register  # noqa: E402
from test_public_bot_handlers_check_now_ack import _FakeTelethonClient  # noqa: E402
from test_public_bot_handlers_check_now_ack import _Fixture as GeFixture  # noqa: E402
from test_turkey_bot_handlers_check_callback import _Fixture as TrFixture  # noqa: E402

GE_CLIENT, TR_CLIENT, DM_CLIENT = 5_550_001, 5_550_002, 5_550_003      # fictional Telegram IDs
USERNAMES = {GE_CLIENT: "demo_client_ge", TR_CLIENT: "demo_client_tr", DM_CLIENT: "demo_dm_client2"}
_TAG_A = re.compile(r'<a href="([^"]*)">(.*?)</a>', re.S)
_TAGS = re.compile(r"</?(b|strong|i|em|u|s|code|pre|blockquote|tg-spoiler|span)[^>]*>")
_SECRET = re.compile(r"LPA:1\$[^\s<]+")


def read_env(path: Path) -> dict[str, str]:
    out = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


def plain(text: str) -> str:
    text = _TAG_A.sub(lambda m: m.group(2) if m.group(2) == m.group(1) else f"{m.group(2)} ⟨{m.group(1)}⟩", text or "")
    text = html.unescape(_TAGS.sub("", text))
    # Even DEMO activation codes are shortened in the screens file: such strings never go to shared documents.
    return _SECRET.sub(lambda m: m.group(0)[:30] + "…", text)


def rows_of(buttons) -> list[list[tuple[str, str | None]]]:
    out = []
    for row in buttons or []:
        if not isinstance(row, (list, tuple)):
            row = [row]
        line = []
        for b in row:
            b = getattr(b, "button", b)
            data = getattr(b, "data", None)
            line.append((b.text, data.decode() if isinstance(data, bytes) else data))
        out.append(line)
    return out


class Event:
    def __init__(self, user_id: int, text: str = "", data: bytes | None = None, log: list | None = None):
        self.raw_text = text
        self.text = text
        self.sender_id = user_id
        self.chat_id = user_id
        self.is_private = True
        self.data = data
        self.log = log if log is not None else []

    async def get_sender(self):
        return type("Sender", (), {"username": USERNAMES.get(self.sender_id), "first_name": "Демо",
                                   "last_name": None})()

    async def respond(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.log.append(("message", text, rows_of(buttons)))

    async def edit(self, text, *, buttons=None, parse_mode=None, link_preview=True, **_):
        self.log.append(("edit", text, rows_of(buttons)))

    async def answer(self, *args, **kwargs):
        text = args[0] if args else kwargs.get("message")
        if text:
            self.log.append(("toast", text, []))


class FakeTelegram:
    """What the bot's own token would send: recorded, never sent."""

    def __init__(self, log: list):
        self.log = log

    async def send_file(self, chat_id, file, *, caption=None, **_):
        self.log.append(("photo", f"🖼 {getattr(file, 'name', 'photo')}\n{caption or ''}", [], chat_id))

    async def send_message(self, chat_id, text, *, parse_mode=None, buttons=None, link_preview=True, **_):
        self.log.append(("message", text, rows_of(buttons), chat_id))


class Doc:
    def __init__(self, path: Path):
        self.path = path
        self.parts: list[str] = []

    def h(self, title: str, level: int = 2) -> None:
        self.parts.append(f"\n{'#' * level} {title}\n")

    def step(self, title: str, entries: list) -> None:
        self.parts.append(f"**{title}**\n")
        for entry in entries:
            kind, text, rows = entry[0], entry[1], entry[2]
            prefix = {"edit": "✎ (сообщение обновлено)\n", "toast": "🔔 подсказка: ", "photo": ""}.get(kind, "")
            body = prefix + plain(text).strip()
            if rows:
                body += "\n— кнопки —\n" + "\n".join("  ".join(f"[ {t} ]" for t, _ in row) for row in rows)
            self.parts.append("```text\n" + body.rstrip() + "\n```\n")

    def flush(self) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(self.parts))
        self.parts.clear()


class Bot:
    def __init__(self, code: str, env: dict[str, str], tmp: Path):
        self.code = code
        keyboards = ge_keyboards if code == "GE" else tr_keyboards
        self.fixture = GeFixture(tmp) if code == "GE" else TrFixture()
        controller = self.fixture.controller
        # Демо без списка допущенных — раздел для всех вымышленных клиентов (в проде так только с _PUBLIC=1).
        env = {"GESHTRAFBOT_ESIM_PUBLIC": "1", "TURKEYBOT_ESIM_PUBLIC": "1", **env}
        self.shop = build_esim_shop(code, env,
                                    main_menu=lambda t, uid: keyboards.main_menu_keyboard(is_trusted=t, user_id=uid),
                                    main_menu_text="Главное меню бота штрафов.",
                                    reset_conversation=controller.reset_conversation)
        if self.shop is None:
            raise SystemExit(f"eSIM section of {code} is off: check alr.env")
        keyboards.ESIM_MENU_LABEL_FOR = self.shop.menu_label_for
        self.client = _FakeTelethonClient()
        register = ge_register if code == "GE" else tr_register
        known = self.fixture.known_users_repository if code == "GE" else None
        register(self.client, controller, known_users_repository=known, esim=self.shop)
        self.last: dict[int, list] = {}
        self.outbox_log: list = []
        self.shown_upto: dict[int, int] = {}   # per chat: outbox entries already shown in the document
        self.telegram = FakeTelegram(self.outbox_log)

    async def text(self, user: int, text: str) -> list:
        event = Event(user, text)
        await self.client.message_handler(event)
        self.last[user] = event.log
        return event.log

    async def press(self, user: int, label: str) -> list:
        data = self.find(user, label)
        event = Event(user, data=data.encode())
        await self.client.callback_handler(event)
        self.last[user] = event.log
        return event.log

    def find(self, user: int, label: str) -> str:
        for entry in reversed(self.last.get(user, [])):
            for row in entry[2]:
                for text, data in row:
                    if label in text and data:
                        return data
        raise LookupError(f"{self.code}: no button «{label}» for {user}")

    async def deliveries(self, user: int, *, until_kind: str | None = None, timeout: float = 90.0) -> list:
        """Run the bot's outbox poller until something arrives for this chat (install QR if asked). Returns every
        message for this chat not shown yet, including ones the poller sent while waiting for another chat."""
        start = self.shown_upto.get(user, 0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await self.shop.deliver_pending(self.telegram)
            mine = [e for e in self.outbox_log[start:] if e[3] == user]
            if mine and (until_kind is None or any(e[0] == until_kind for e in mine)):
                await asyncio.sleep(1.5)
                await self.shop.deliver_pending(self.telegram)
                return self._seen(user, start)
            await asyncio.sleep(1.0)
        return self._seen(user, start)

    def _seen(self, user: int, start: int) -> list:
        """Delivered messages are on the customer's screen too: their buttons can be pressed next."""
        delivered = [e for e in self.outbox_log[start:] if e[3] == user]
        self.shown_upto[user] = len(self.outbox_log)
        self.last[user] = [*self.last.get(user, []), *delivered]
        return delivered

    async def close(self) -> None:
        await self.shop.aclose()
        if hasattr(self.fixture, "close"):
            self.fixture.close()


async def phase_client(ge: Bot, tr: Bot, doc: Doc, state: dict) -> None:
    doc.h("Клиент в боте штрафов Грузии (вымышленный @demo_client_ge, номер авто не нужен)")
    doc.step("1. Главное меню: новая кнопка «📶 Интернет в Грузии» — нажатие открывает раздел",
             await ge.text(GE_CLIENT, "📶 Интернет в Грузии"))
    doc.step("2. Карточка тарифа (данные поставщика; срок активации, раздача и номер — как их даёт поставщик)",
             await ge.press(GE_CLIENT, "GB"))
    doc.step("3. «📋 Совместимость» — отдельное предупреждение о поддержке eSIM и блокировке оператором",
             await ge.press(GE_CLIENT, "Совместимость"))
    await ge.press(GE_CLIENT, "К тарифам")
    await ge.press(GE_CLIENT, "GB")
    doc.step("4. «✅ Оформить» — подтверждение: цена и курс фиксируются в заказе", await ge.press(GE_CLIENT, "Оформить"))
    doc.step("5. «✅ Подтвердить заказ» — один заказ, один тестовый счёт (ссылка оплаты клиенту не выдаётся: "
             "эквайринг не подключён)", await ge.press(GE_CLIENT, "Подтвердить заказ"))
    doc.step("6. «🧪 Оплатить (ТЕСТ)» — имитация оплаты в симуляторе банка", await ge.press(GE_CLIENT, "Оплатить (ТЕСТ)"))
    doc.step("7. Сообщения от бота: оплата подтверждена, затем QR УСТАНОВКИ с пометкой ДЕМО и инструкции",
             await ge.deliveries(GE_CLIENT, until_kind="photo"))
    doc.step("8. «📱 Мои eSIM» — тот же заказ у владельца", await ge.press(GE_CLIENT, "Мои eSIM"))
    doc.step("9. Открыть заказ", await ge.press(GE_CLIENT, "C-"))
    doc.step("10. «📨 Прислать данные установки ещё раз» — тот же профиль, без новой покупки",
             await ge.press(GE_CLIENT, "ещё раз"))
    doc.step("11. Повторная выдача пришла", await ge.deliveries(GE_CLIENT, until_kind="photo"))
    await ge.press(GE_CLIENT, "Мои eSIM")
    await ge.press(GE_CLIENT, "C-")
    doc.step("12. «👨‍💼 Помощь оператора» по оплаченному заказу — заявка уходит сотрудникам с номером заказа",
             await ge.press(GE_CLIENT, "Помощь оператора"))
    doc.flush()

    doc.h("Клиент в боте штрафов Турции (вымышленный @demo_client_tr)")
    doc.step("1. «📶 Интернет в Турции»", await tr.text(TR_CLIENT, "📶 Интернет в Турции"))
    doc.step("2. «📖 Установка»", await tr.press(TR_CLIENT, "Установка"))
    doc.step("3. Инструкция для iPhone", await tr.press(TR_CLIENT, "iPhone"))
    await tr.press(TR_CLIENT, "К тарифам")
    doc.step("4. Тариф", await tr.press(TR_CLIENT, "GB"))
    await tr.press(TR_CLIENT, "Оформить")
    doc.step("5. Заказ", await tr.press(TR_CLIENT, "Подтвердить заказ"))
    await tr.text(TR_CLIENT, "📶 Интернет в Турции")
    await tr.press(TR_CLIENT, "GB")
    await tr.press(TR_CLIENT, "Оформить")
    doc.step("6. Клиент заново открыл раздел и снова подтвердил тот же тариф — открывается тот же заказ "
             "с прежней ценой, второй счёт не создаётся", await tr.press(TR_CLIENT, "Подтвердить заказ"))
    doc.step("7. Тестовая оплата", await tr.press(TR_CLIENT, "Оплатить (ТЕСТ)"))
    doc.step("8. Доставка в чат", await tr.deliveries(TR_CLIENT, until_kind="photo"))
    await tr.press(TR_CLIENT, "Мои eSIM")
    await tr.press(TR_CLIENT, "К тарифам")
    doc.step("9. «⬅️ Назад» — главное меню бота штрафов Турции, кнопка раздела на месте",
             await tr.press(TR_CLIENT, "Назад"))
    doc.flush()


async def phase_after(ge: Bot, tr: Bot, doc: Doc, state: dict) -> None:
    doc.h("Клиент заказа из ЛС открывает одноразовую ссылку (вымышленный @demo_dm_client2)")
    start = state.get("claim_start_param")
    if not start:
        raise SystemExit("no claim_start_param in the state file: run the operator phase first")
    bot = ge if state.get("claim_bot", "GE") == "GE" else tr
    doc.step(f"1. Клиент отправляет боту /start {start[:10]}… (из готового сообщения менеджера)",
             await bot.text(DM_CLIENT, f"/start {start}"))
    doc.step("2. Заказ уже оплачен — данные установки приходят в этот чат", await bot.deliveries(DM_CLIENT, until_kind="photo"))
    doc.step("3. «📱 Мои eSIM» у нового владельца", await bot.press(DM_CLIENT, "Мои eSIM"))
    doc.step("4. Повторная привязка той же ссылкой (другой человек) — отказ, профиль не выдаётся",
             await bot.text(GE_CLIENT, f"/start {start}"))
    doc.flush()
    doc.h("Клиент бота Грузии получает ответы оператора")
    doc.step("Сообщения от оператора и уведомление «заявка возвращена вам»", await ge.deliveries(GE_CLIENT))
    doc.flush()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["client", "after"], required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    env = read_env(args.env)
    if not env.get("ESIM_ORDERS_URL", "").startswith("http://127.0.0.1:"):
        raise SystemExit("the demo talks to the local order service only")
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else {}
    doc = Doc(args.out)
    if args.phase == "client" and not args.out.exists():
        args.out.write_text(
            "# eSIM в ботах штрафов — экраны локального демо\n\n"
            "Сгенерировано `scripts/esim_demo/demo.ps1 screens`: настоящие обработчики ботов штрафов и бота "
            "Payment Hub на поддельном Telegram, локальный сервис заказов (127.0.0.1:18090), тестовый Payment Hub "
            "(симулятор банка) и симулятор eSIMAccess. Пользователи и сотрудники вымышленные, токенов нет. "
            "QR и коды установки — ДЕМО (не активируются); в этом документе они дополнительно сокращены.\n",
            encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        ge, tr = Bot("GE", env, Path(tmp)), Bot("TR", env, Path(tmp))
        try:
            await (phase_client if args.phase == "client" else phase_after)(ge, tr, doc, state)
        finally:
            doc.flush()
            await ge.close()
            await tr.close()
    print(f"{args.phase}: screens appended to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
