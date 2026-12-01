"""Разовый перевод в 🟢 по правилу «нет в полной проверке police.ge —
оплачен» (решение владельца 01.12.2026, см. reader/fines/payment_status.py)
неоплаченных квитанций, которых уже не было в достоверной полной проверке до
этого правила. Без запросов к police.ge и без уведомлений.

    python -m scripts.georgia_absence_paid_backfill                          # dry-run, все виды
    python -m scripts.georgia_absence_paid_backfill --only unverified         # dry-run: ⏳, не найденные один раз
    python -m scripts.georgia_absence_paid_backfill --only unverified --execute
    python -m scripts.georgia_absence_paid_backfill --only missing,gone --execute

Виды (по присутствию квитанции):
- unverified — ⏳ из истории, которых не было в новой полной проверке
  (missing_since записывает только полная проверка);
- missing — 🔴/🟡, не найденные в полной проверке один раз;
- gone — ⚪, не найденные в двух полных проверках.

Время отсутствия — первая такая проверка. Повторный запуск ничего не
меняет. Печатает номера маскированными и сколько ⏳ номеров ещё ждут новой
проверки (их добирает вечерняя перепроверка, см.
daily_recheck_unverified_backlog). Запускать от пользователя бота (sudo -u
leadradar): БД в WAL-режиме."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.fines.payment_status import (  # noqa: E402
    PRESENCE_GONE,
    PRESENCE_MISSING,
    PRESENCE_UNVERIFIED,
    FineStatusRepository,
    FineStatusTracker,
)
from reader.settings import load_settings  # noqa: E402

CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"
KINDS = (PRESENCE_UNVERIFIED, PRESENCE_MISSING, PRESENCE_GONE)


def _mask(value: str) -> str:
    return value[:2] + "•" * max(len(value) - 4, 1) + value[-2:]


def _parse_kinds(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return KINDS
    kinds = tuple(kind.strip() for kind in raw.split(",") if kind.strip())
    unknown = [kind for kind in kinds if kind not in KINDS]
    if unknown or not kinds:
        raise SystemExit(f"--only: допустимо {', '.join(KINDS)}, а не {raw!r}")
    return kinds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--only", help="виды через запятую: unverified,missing,gone (по умолчанию все)")
    parser.add_argument("--execute", action="store_true", help="применить (без флага — только показать)")
    parser.add_argument("--config", help="путь к config.yaml")
    args = parser.parse_args(argv)
    kinds = _parse_kinds(args.only)

    settings = load_settings(Path(args.config) if args.config else CONFIG_PATH)
    repository = FineStatusRepository(settings.app.users_db_file)
    try:
        tracker = FineStatusTracker(repository)
        items = tracker.backfill_absence_payments(presences=kinds, execute=args.execute)
        mode = "EXECUTE" if args.execute else "dry-run"
        by_kind = Counter(item.status.presence for item in items)
        plates = sorted({item.status.car_number for item in items})
        amount = sum(item.status.amount or 0.0 for item in items)
        print(f"[{mode}] kinds={','.join(kinds)} receipts={len(items)} plates={len(plates)} amount={amount:g} ₾")
        for kind in KINDS:
            if kind in kinds:
                print(f"  {kind}: {by_kind.get(kind, 0)}")
        for item in items:
            status = item.status
            print(
                f"  {_mask(status.car_number)} {status.presence:10} {status.payment_status:12} "
                f"amount={status.amount if status.amount is not None else '-'} "
                f"absent_since={item.absent_at:%Y-%m-%d %H:%M} applied={item.applied}"
            )
        if args.execute:
            print(f"applied={sum(item.applied for item in items)} (already handled: {sum(not i.applied for i in items)})")
        backlog = tracker.unverified_backlog_car_numbers()
        print(f"⏳ plates still waiting for a new complete check: {len(backlog)}")
    finally:
        repository.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
