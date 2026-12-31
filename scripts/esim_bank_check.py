"""Client scenarios of the bank payment through the REAL fines-bot handlers on a fake Telegram (see esim_demo_driver.py).

Started by `scripts/esim_demo/e2e_bots.py` of the order service, which runs Payment Hub (bank simulator) and the order
service (provider simulator) on loopback ports. No tokens, fictional users, nothing leaves the computer.

    python scripts/esim_bank_check.py --dir <demo dir> --orders-url http://127.0.0.1:18090 --hub-url http://127.0.0.1:18080
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from esim_demo_driver import GE_CLIENT, TR_CLIENT, Bot, plain, read_env  # noqa: E402

EMAIL = "bots-check@example.com"
results: list[bool] = []


def ok(cond, what: str) -> None:
    results.append(bool(cond))
    print(("ok   " if cond else "FAIL ") + what, flush=True)


def said(log) -> str:
    return "\n".join(plain(e[1]) for e in log)


def labels(log) -> list[str]:
    return [t for e in log for row in e[2] for t, _ in row]


class World:
    def __init__(self, a) -> None:
        self.dir, self.orders, self.hub = a.dir, a.orders_url, a.hub_url
        env = read_env(a.dir / "orders.env")
        self.staff = {"X-Api-Key": env["ESIM_ORDERS_STAFF_KEY"], "X-Actor-Id": "1000001"}
        self.ph = {"X-Api-Key": env["ESIM_ORDERS_PAYMENT_HUB_KEY"]}
        self.http = httpx.Client(timeout=60, trust_env=False)

    def rows(self, db: str, sql: str, *args):
        with sqlite3.connect(f"file:{(self.dir / db).as_posix()}?mode=ro", uri=True, timeout=20) as c:
            return c.execute(sql, args).fetchall()

    def order(self, user: int) -> tuple[str, str, str]:
        return self.rows("orders.sqlite3", "SELECT checkout_id, state, local_transaction_id FROM customer_checkouts "
                                           "WHERE telegram_user_id=? ORDER BY created_at DESC LIMIT 1", user)[0]

    def bought(self, tid: str) -> int:
        try:
            profiles = json.loads((self.dir / "esimaccess-sim.json").read_text(encoding="utf-8"))["profiles"]
        except (OSError, ValueError):
            return 0
        return sum(p["transaction_id"] == tid for p in profiles.values())

    def staff_post(self, path: str, body: dict | None = None) -> httpx.Response:
        return self.http.post(self.orders + path, headers=self.staff, json=body or {})

    def refund_in_payment_hub(self, checkout_id: str) -> int:
        ph_id = self.rows("payment_hub.db", "SELECT order_id FROM payments WHERE external_ref=?", f"checkout:{checkout_id}")[0][0]
        return self.http.post(f"{self.hub}/v1/payments/{ph_id}/refund", headers={**self.ph, "Idempotency-Key": f"b-{checkout_id}"},
                              json={"amount_kop": None, "reason": "bots check"}).status_code

    async def state(self, user: int, wanted: tuple[str, ...], seconds: float = 60) -> str:
        for _ in range(int(seconds * 2)):
            if self.order(user)[1] in wanted:
                break
            await asyncio.sleep(0.5)
        return self.order(user)[1]


async def to_email(bot: Bot, user: int, country: str) -> list:
    await bot.text(user, f"📶 Интернет в {country}")
    await bot.press(user, "GB")
    question = await bot.press(user, "Оформить")
    ok("поддерживает eSIM?" in said(question), f"{bot.code}: «Оформить» first asks about the phone")
    confirm = await bot.press(user, "Да, поддерживает")
    ok("example.com/esim-terms" in said(confirm), f"{bot.code}: the terms are linked before the order")
    return await bot.press(user, "Подтвердить заказ")


async def ordered(bot: Bot, user: int, country: str) -> None:
    await to_email(bot, user, country)
    await bot.text(user, EMAIL)


async def georgia(w: World, ge: Bot) -> None:
    ask = await to_email(ge, GE_CLIENT, "Грузии")
    ok("e-mail" in said(ask).lower(), "GE: the e-mail for the receipt is asked")
    plate = await ge.text(GE_CLIENT, "AB-123-CD")
    ok("e-mail" not in said(plate).lower(), "GE: a car number meanwhile goes to the fines section, not to the order")
    wrong = await ge.text(GE_CLIENT, "client@")
    ok("e-mail" in said(wrong).lower() and w.order(GE_CLIENT)[1] == "CREATED", "GE: a wrong e-mail is asked again, no invoice yet")
    await ge.text(GE_CLIENT, EMAIL)
    ok(w.order(GE_CLIENT)[1] == "AWAITING_PAYMENT", "GE: invoice after a correct e-mail")
    for _ in range(3):
        await ge.press(GE_CLIENT, "Проверить оплату")
    cid, state, tid = w.order(GE_CLIENT)
    ok(state == "AWAITING_PAYMENT" and not w.bought(tid), "GE: «Проверить оплату» three times without paying: nothing bought")
    await ge.press(GE_CLIENT, "Оплатить (ТЕСТ)")
    got = await ge.deliveries(GE_CLIENT, until_kind="photo")
    ok(sum(e[0] == "photo" for e in got) == 1 and w.bought(tid) == 1, "GE: paid: one eSIM bought, one QR in the same chat")
    await ge.press(GE_CLIENT, "Мои eSIM")
    await ge.press(GE_CLIENT, "C-")
    await ge.press(GE_CLIENT, "ещё раз")
    again = await ge.deliveries(GE_CLIENT, until_kind="photo")
    ok(sum(e[0] == "photo" for e in again) == 1 and w.bought(tid) == 1, "GE: the QR is sent again, no second purchase")

    w.staff_post("/v1/staff/demo/provider", {"fault": "reject"}).raise_for_status()
    await ordered(ge, GE_CLIENT, "Грузии")
    await ge.press(GE_CLIENT, "Оплатить (ТЕСТ)")
    ok(await w.state(GE_CLIENT, ("REFUNDED",)) == "REFUNDED", "GE: the provider refused: the money went back by itself")
    news = await ge.deliveries(GE_CLIENT)
    ok("полный возврат" in said(news) and not any(e[0] == "photo" for e in news), "GE: the client is told about the refund, no QR")


async def turkey(w: World, tr: Bot) -> None:
    await ordered(tr, TR_CLIENT, "Турции")
    w.staff_post("/v1/staff/demo/provider", {"outage": True}).raise_for_status()
    await tr.press(TR_CLIENT, "Оплатить (ТЕСТ)")
    ok(await w.state(TR_CLIENT, ("PAID",)) == "PAID", "TR: the provider is down: the paid order waits")
    cid, _, tid = w.order(TR_CLIENT)
    for _ in range(20):                                          # «busy» while the queue tries the purchase
        answer = w.staff_post(f"/v1/staff/orders/{cid}/stop-refund")
        if answer.status_code != 409:
            break
        await asyncio.sleep(0.5)
    w.staff_post("/v1/staff/demo/provider", {"outage": False}).raise_for_status()
    ok(answer.status_code == 200 and await w.state(TR_CLIENT, ("REFUNDED",)) == "REFUNDED" and not w.bought(tid),
       "TR: «stop and refund»: money back, nothing bought after the provider returned")
    ok("полный возврат" in said(await tr.deliveries(TR_CLIENT)), "TR: the client is told about the refund")

    await ordered(tr, TR_CLIENT, "Турции")
    await tr.press(TR_CLIENT, "Оплатить (ТЕСТ)")
    got = await tr.deliveries(TR_CLIENT, until_kind="photo")
    cid, _, tid = w.order(TR_CLIENT)
    ok(sum(e[0] == "photo" for e in got) == 1 and w.bought(tid) == 1, "TR: next order: paid, one eSIM, one QR")
    ok(w.staff_post(f"/v1/staff/orders/{cid}/provider-cancel").status_code == 200, "TR: the unused eSIM is cancelled at the provider")
    await tr.press(TR_CLIENT, "Мои eSIM")
    card = await tr.press(TR_CLIENT, "C-")
    ok("eSIM отменена" in said(card) and not any("ещё раз" in t for t in labels(card)),
       "TR: the order says that the eSIM is cancelled and has no «send again»")
    ok(w.refund_in_payment_hub(cid) in (200, 202), "TR: the refund is accepted by Payment Hub")
    ok(await w.state(TR_CLIENT, ("REFUNDED",)) == "REFUNDED", "TR: cancelled and refunded: the order is over")
    news = await tr.deliveries(TR_CLIENT)
    ok("полный возврат" in said(news) and not any(e[0] == "photo" for e in news), "TR: the client is told about the refund, no QR")
    await tr.text(TR_CLIENT, "📶 Интернет в Турции")
    await tr.press(TR_CLIENT, "Мои eSIM")
    card = await tr.press(TR_CLIENT, "C-")
    ok("Деньги возвращены" in said(card) and not any("ещё раз" in t for t in labels(card)),
       "TR: the order shows the refund and has no «send again»")


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--orders-url", required=True)
    parser.add_argument("--hub-url", required=True)
    args = parser.parse_args()
    if not all(u.startswith("http://127.0.0.1:") for u in (args.orders_url, args.hub_url)):
        raise SystemExit("local services only")
    world, env = World(args), {**read_env(args.dir / "alr.env"), "ESIM_ORDERS_URL": args.orders_url}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ge, tr = Bot("GE", env, Path(tmp)), Bot("TR", env, Path(tmp))
        try:
            await georgia(world, ge)
            await turkey(world, tr)
        finally:
            await ge.close()
            await tr.close()
    stored = (args.dir / "orders.sqlite3").read_bytes()
    ok(EMAIL.encode() not in stored, "the e-mail is not stored by the order service")
    print(f"{'BOTS OK' if all(results) else 'BOTS FAILED'}: {sum(results)}/{len(results)}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
