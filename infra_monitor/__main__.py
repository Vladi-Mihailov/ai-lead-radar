"""python -m infra_monitor {serve|once|test-alert|check-config} --config monitor.toml"""

from __future__ import annotations

import argparse
import logging
import sys

from .config import load
from .runner import Monitor


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="infra_monitor")
    ap.add_argument("command", choices=["serve", "once", "test-alert", "check-config"])
    ap.add_argument("--config", default="/etc/infra-monitor/monitor.toml")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    if args.command == "check-config":
        print(f"checks={len(cfg.checks)} hosts={[h.id for h in cfg.hosts]} payments={[p.id for p in cfg.payments]} "
              f"telegram={'yes' if cfg.telegram_token else 'NO TOKEN'} chat={'set' if cfg.admin_chat_id else 'NOT SET'}")
        return 0
    mon = Monitor(cfg)
    if args.command == "test-alert":
        mon.outbox("🟢 Тестовое сообщение мониторинга: доставка работает.")
        sent, failed = mon.outbox.flush(mon.tg, mon.clock())
        print(f"sent={sent} failed={failed}")
        return 0 if sent else 1
    if args.command == "once":
        for text in mon.tick():
            print(text, end="\n---\n")
        return 0
    mon.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
