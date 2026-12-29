"""Адаптер классификатора Threads к внешнему формату регрессионной проверки.

    .venv/Scripts/python.exe scripts/threads_qa_adapter.py CASES.jsonl OUT.jsonl
        [--direction medicine_tbilisi]

Читает строки {"id", "text"} (UTF-8), передаёт классификатору ТОЛЬКО text
и пишет одну строку на id: {"id", "category", "drugs"}. Никаких меток,
языка или подсказок из эталона классификатор не получает; id копируется
только в результат.

Сопоставление с форматом проверки (FORMAT.md):
- публикация вне основной статистики (counted = False — финальное решение
  проекта) → category OUT, drugs [];
- PURCHASE_REQUEST → PURCHASE, AVAILABILITY_REQUEST → AVAILABILITY_REQUEST,
  PRICE_REQUEST → PRICE, DELIVERY_REQUEST → DELIVERY; другие учтённые →
  OTHER_DEMAND;
- drugs — уникальные препараты, которые попадут в отчёт: поле slug из
  словаря, а если его нет — таблица ниже или транслитерация канонического
  имени. Нераспознанные тестом бренды не отбрасываются: ложные совпадения
  должны попасть в оценку.

Тексты не пишутся ни в вывод, ни в лог.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from reader.threads_monitor.config import load_threads_config  # noqa: E402
from reader.threads_monitor.factory import build_classifier, build_lexicon  # noqa: E402

CATEGORY_MAP = {
    "PURCHASE_REQUEST": "PURCHASE",
    "AVAILABILITY_REQUEST": "AVAILABILITY_REQUEST",
    "PRICE_REQUEST": "PRICE",
    "DELIVERY_REQUEST": "DELIVERY",
}
# Названия, у которых в словаре ещё нет slug (версия до 28.12).
LEGACY_SLUGS = {
    "Тирзетта": "tirzetta",
    "Седжаро": "sedzharo",
    "Оземпик": "ozempic",
    "Вегови": "wegovy",
    "Мунджаро": "mounjaro",
}
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "sch", "ы": "y", "э": "e", "ю": "yu", "я": "ya", "ь": "", "ъ": "",
})


def slug_for(canonical: str, lexicon) -> str:
    product = lexicon.product(canonical)
    slug = getattr(product, "slug", None) if product is not None else None
    if slug:
        return slug
    if canonical in LEGACY_SLUGS:
        return LEGACY_SLUGS[canonical]
    return canonical.lower().translate(_TRANSLIT)


def predict(classifier, lexicon, text: str) -> dict:
    result = asyncio.run(classifier.classify(text))
    if not result.counted:
        return {"category": "OUT", "drugs": []}
    drugs: list[str] = []
    for canonical in result.products:
        slug = slug_for(canonical, lexicon)
        if slug not in drugs:
            drugs.append(slug)
    return {"category": CATEGORY_MAP.get(result.category, "OTHER_DEMAND"), "drugs": drugs}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--direction", default="medicine_tbilisi")
    args = parser.parse_args()

    cfg = load_threads_config(ROOT / "config" / "threads_directions.yaml", root=ROOT)
    direction = cfg.direction(args.direction)
    if direction is None:
        print(f"Нет направления {args.direction}", file=sys.stderr)
        return 2
    lexicon = build_lexicon(cfg, direction)
    # Этап 2 (AI) не подключается: ai_classify=None — как в текущей конфигурации.
    classifier = build_classifier(cfg, direction, lexicon=lexicon)

    rows = []
    with args.cases.open(encoding="utf-8-sig") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    seen: set[str] = set()
    out_lines = []
    for row in rows:
        key = row["id"]
        if key in seen:
            print(f"Повтор id {key!r} — пропущен", file=sys.stderr)
            continue
        seen.add(key)
        pred = predict(classifier, lexicon, str(row.get("text") or ""))
        out_lines.append(json.dumps({"id": key, **pred}, ensure_ascii=False))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    print(f"Записано {len(out_lines)} прогнозов → {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
