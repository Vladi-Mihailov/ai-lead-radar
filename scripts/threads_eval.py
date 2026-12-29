"""Оценка классификатора Threads на размеченных выборках.

    .venv/Scripts/python.exe scripts/threads_eval.py [--direction medicine_tbilisi]
        [--set dev|holdout|all] [--errors]

dev — выборка, на которой настраивались правила (tests/fixtures/threads/
medicine_dev.jsonl); holdout — отдельная выборка, написанная независимо и
не использовавшаяся при настройке (medicine_holdout.jsonl).
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from reader.threads_monitor.config import load_threads_config  # noqa: E402
from reader.threads_monitor.evaluation import evaluate, format_report, load_cases  # noqa: E402
from reader.threads_monitor.factory import build_classifier  # noqa: E402

SETS = {
    "dev": ROOT / "tests" / "fixtures" / "threads" / "medicine_dev.jsonl",
    "holdout": ROOT / "tests" / "fixtures" / "threads" / "medicine_holdout.jsonl",
    "holdout2": ROOT / "tests" / "fixtures" / "threads" / "medicine_holdout2.jsonl",
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--direction", default="medicine_tbilisi")
    parser.add_argument("--set", default="dev", choices=["dev", "holdout", "holdout2", "all"])
    parser.add_argument("--errors", action="store_true")
    args = parser.parse_args()

    cfg = load_threads_config(ROOT / "config" / "threads_directions.yaml", root=ROOT)
    direction = cfg.direction(args.direction)
    if direction is None:
        print(f"Нет направления {args.direction}", file=sys.stderr)
        return 2
    classifier = build_classifier(cfg, direction)
    names = ["dev", "holdout", "holdout2"] if args.set == "all" else [args.set]
    for name in names:
        report = evaluate(classifier, load_cases(SETS[name]))
        print(format_report(report, title=name, show_errors=args.errors))
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
