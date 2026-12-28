"""Счётчик Telegram-лидов для фильтра «🔵 Telegram» в статистике раздела.

Telegram-лиды ищет и пересылает основной процесс ai-lead-radar
(reader/main.py → TelegramSink); их логика здесь не меняется. Единственный
след лида — строка в data/output/leads.jsonl (reader/sinks/file_sink.py).
Отсюда читаются ТОЛЬКО два поля — дата и названия сценариев; тексты,
авторы, ссылки и чаты не читаются в память дольше разбора строки и никуда
не сохраняются.

Направлению соответствуют сценарии Telegram-поиска из
directions[].telegram_scenarios (config/threads_directions.yaml). Пустой
список — по направлению в Telegram-поиске нет сценария (тогда счётчика нет,
а не «0 лидов»)."""

import json
from datetime import datetime, timezone
from pathlib import Path


def count_leads(path: Path, scenarios: tuple[str, ...], start: datetime, end: datetime) -> int | None:
    """Число лидов со сценарием из scenarios за [start, end) (UTC).
    None — сценариев нет; 0 — файла нет или лидов не было."""
    if not scenarios:
        return None
    wanted = set(scenarios)
    path = Path(path)
    if not path.exists():
        return 0
    total = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                moment = datetime.fromisoformat(str(record.get("date")))
                names = {str(s.get("name")) for s in record.get("scenarios") or [] if isinstance(s, dict)}
            except (ValueError, TypeError, AttributeError):
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            if start <= moment < end and names & wanted:
                total += 1
    return total
