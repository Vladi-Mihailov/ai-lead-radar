"""Счётчик Telegram-лидов для фильтра «🔵 Telegram»: читает из
data/output/leads.jsonl только дату и сценарии; битые строки пропускает."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor.telegram_leads import count_leads  # noqa: E402

START = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)


def _line(date, *names):
    return json.dumps({"date": date, "text": "x", "sender_username": "u",
                       "scenarios": [{"name": n, "matched_keywords": ["k"]} for n in names]}, ensure_ascii=False)


def test_counts_only_direction_scenarios_in_period(tmp_path):
    path = tmp_path / "leads.jsonl"
    path.write_text("\n".join([
        _line("2026-12-28T10:00:00+00:00", "medicine"),
        _line("2026-12-28T11:00:00+00:00", "insurance"),
        _line("2026-12-28T12:00:00+00:00", "insurance", "medicine"),
        _line("2026-12-29T00:00:00+00:00", "medicine"),          # вне периода
        _line("2026-12-28T09:00:00", "medicine"),                # без зоны — считаем UTC
        "не json",
        json.dumps({"date": "плохая дата", "scenarios": [{"name": "medicine"}]}),
        "",
    ]), encoding="utf-8")
    assert count_leads(path, ("medicine",), START, END) == 3
    assert count_leads(path, ("insurance",), START, END) == 2


def test_no_scenarios_or_no_file(tmp_path):
    assert count_leads(tmp_path / "leads.jsonl", (), START, END) is None
    assert count_leads(tmp_path / "missing.jsonl", ("medicine",), START, END) == 0
