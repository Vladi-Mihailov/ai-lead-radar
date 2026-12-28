"""Локальное демо «ФармМост» — без Telegram, без BotFather, без сети.

Отдельная БД (по умолчанию data/threads_demo/pharmbridge_demo.db), только
тестовые данные. По умолчанию — сценарий: один участник проходит опрос,
повторно нажимает кнопку, отменяет ввод, отдельно оставляет заявку на
связь; затем добавляются тестовые ответы (один раз — повторный запуск их
не удваивает) и выводятся агрегаты и очередь оператора. Всё печатается и
пишется в docs/threads/demo/pharmbridge.md.

    .venv/Scripts/python.exe -X utf8 scripts/pharmbridge_demo.py
    .venv/Scripts/python.exe -X utf8 scripts/pharmbridge_demo.py --interactive   # пройти самому
"""

import argparse
import random
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.pharmbridge import survey as fm  # noqa: E402
from reader.pharmbridge.storage import PharmBridgeStore  # noqa: E402

DEFAULT_DB = PROJECT_ROOT / "data" / "threads_demo" / "pharmbridge_demo.db"
DEFAULT_OUT = PROJECT_ROOT / "docs" / "threads" / "demo" / "pharmbridge.md"
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
CHAT = 1                       # тестовый «чат», в БД не пишется
STATE_SEEDED = "test_responses_seeded"


def render(reply) -> str:
    out = [reply.text]
    if reply.rows:
        out.append("")
        out += ["  ".join(f"[{label}]" for label, _ in row) for row in reply.rows]
    if reply.ignored:
        out.append("(нажатие проигнорировано — ничего не изменилось)")
    return "\n".join(out)


def button(reply, label) -> str:
    for row in reply.rows:
        for text, data in row:
            if text == label:
                return data
    raise KeyError(label)


def walkthrough(flow: fm.PharmBridgeSurvey) -> list[tuple[str, str]]:
    shots = []
    r = flow.start(CHAT)
    shots.append(("Старт: условия опроса", render(r)))
    r = flow.press(CHAT, button(r, fm.BTN_START))
    shots.append(("Шаг 1 — город", render(r)))
    tbs = button(r, "Тбилиси")
    r = flow.press(CHAT, tbs)
    shots.append(("Шаг 2 — препарат из списка (свободного текста нет)", render(r)))
    shots.append(("Повторное нажатие «Тбилиси» из прошлого сообщения", render(flow.press(CHAT, tbs))))
    r = flow.press(CHAT, button(r, "Мунджаро"))
    shots.append(("Шаг 3 — что интересует", render(r)))
    shots.append(("Текст вместо кнопки (не сохраняется)", render(flow.text(CHAT, "у меня диабет, нужен рецепт"))))
    deliv = button(r, "Доставка")
    r = flow.press(CHAT, deliv)
    shots.append(("Ответ записан анонимно — контакты не запрашивались", render(r)))
    shots.append(("Повторное нажатие «Доставка» — второй записи нет", render(flow.press(CHAT, deliv))))
    r = flow.press(CHAT, button(r, fm.BTN_OPERATOR))
    shots.append(("Отдельное действие: условия связи с оператором", render(r)))
    r = flow.press(CHAT, button(r, fm.BTN_AGREE))
    shots.append(("Согласие получено — запрос контакта", render(r)))
    shots.append(("Контакт с лишним текстом — отклонён, не сохранён",
                  render(flow.text(CHAT, "диабет 2 типа, звоните +995555000111"))))
    r = flow.text(CHAT, "+995 555 000 111")
    shots.append(("Подтверждение", render(r)))
    send = button(r, fm.BTN_SEND)
    shots.append(("Заявка передана", render(flow.press(CHAT, send))))
    shots.append(("Повторное «Отправить» — вторая заявка не создаётся", render(flow.press(CHAT, send))))
    # второй участник: отмена посреди опроса
    r = flow.start(CHAT)
    r = flow.press(CHAT, button(r, fm.BTN_START))
    r = flow.press(CHAT, button(r, "Тбилиси"))
    shots.append(("Другой участник нажал «Отмена» на шаге 2", render(flow.press(CHAT, button(r, fm.BTN_CANCEL)))))
    return shots


def seed_test_responses(store: PharmBridgeStore) -> int:
    if store.get_state(STATE_SEEDED):
        return 0
    rng = random.Random("pharmbridge-demo")
    weights = {"mounjaro": 6, "ozempic": 6, "saxenda": 3, "wegovy": 2, "keppra": 3, "tirzetta": 1, "sedzharo": 1,
               fm.DRUG_OTHER: 2}
    q_weights = {"availability": 5, "price": 3, "delivery": 3}
    added = 0
    tz = store.tz
    for offset in range(14, 0, -1):
        day = NOW.astimezone(tz).date() - timedelta(days=offset)
        for i in range(rng.randint(2, 7)):
            at = datetime.combine(day, time(9, 0), tzinfo=tz) + timedelta(minutes=rng.randint(0, 600))
            if rng.random() < 0.08:
                store.add_survey(city=fm.CITY_OTHER, drug=None, question=None, at=at)
            else:
                drug = rng.choices(list(weights), weights=list(weights.values()))[0]
                q = rng.choices(list(q_weights), weights=list(q_weights.values()))[0]
                store.add_survey(city=fm.CITY_TBILISI, drug=drug, question=q, at=at)
                if rng.random() < 0.15:
                    store.add_contact(drug=drug, question=q, contact=f"@test_user_{offset:02d}{i}",
                                      consent_version=fm.CONSENT_VERSION, at=at, retention_days=fm.RETENTION_DAYS)
            added += 1
    store.set_state(STATE_SEEDED, "1")
    return added


def interactive(flow: fm.PharmBridgeSurvey) -> None:
    print("ФармМост — интерактивное демо. Введите номер кнопки или текст; пустая строка — выход.\n")
    reply = flow.start(CHAT)
    while True:
        print(reply.text)
        buttons = [(label, data) for row in reply.rows for label, data in row]
        for i, (label, _) in enumerate(buttons, 1):
            print(f"  {i}. {label}")
        if reply.finished:
            print("\n— сеанс завершён —")
            return
        line = input("> ").strip()
        if not line:
            return
        if line.isdigit() and 1 <= int(line) <= len(buttons):
            reply = flow.press(CHAT, buttons[int(line) - 1][1]) or reply
        else:
            reply = flow.text(CHAT, line)
        print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args()
    db = args.db if args.db.is_absolute() else PROJECT_ROOT / args.db
    if args.reset:
        db.unlink(missing_ok=True)
    store = PharmBridgeStore(db)
    try:
        if args.interactive:
            interactive(fm.PharmBridgeSurvey(store))
            print("\n" + fm.format_aggregates(fm.aggregates(store, date(2026, 1, 1), date.today())))
            return
        if store.get_state("walkthrough_done"):
            # сценарий уже записан в эту БД — показываем его на временной БД, чтобы не удваивать ответы
            temp = PharmBridgeStore(":memory:")
            shots = walkthrough(fm.PharmBridgeSurvey(temp, clock=lambda: NOW))
            temp.close()
        else:
            shots = walkthrough(fm.PharmBridgeSurvey(store, clock=lambda: NOW))
            store.set_state("walkthrough_done", "1")
        seeded = seed_test_responses(store)
        today = NOW.astimezone(store.tz).date()
        agg = fm.format_aggregates(fm.aggregates(store, today - timedelta(days=13), today))
        queue = fm.format_operator_queue(store, masked=True)
    finally:
        store.close()

    md = [
        "# Демо «ФармМост»: добровольный опрос и заявка на связь",
        "",
        "Сгенерировано `scripts/pharmbridge_demo.py`: отдельная БД, только тестовые данные, без Telegram,",
        "без нового бота, без сети. Опрос не связан с публикациями Threads и их авторами.",
        "",
        f"Тестовых ответов добавлено в этом запуске: {seeded} (повторный запуск не добавляет).",
        "",
    ]
    for name, text in shots:
        md += [f"## {name}", "", "```", text, "```", ""]
    md += ["## Итоги для владельца (агрегаты, 14 дней)", "", "```", agg, "```", "",
           "## Очередь оператора (контакты замаскированы в этом документе)", "", "```", queue, "```", ""]
    text = "\n".join(md)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(text)
    print(f"\nБД: {db}\nЭкраны: {args.out}")


if __name__ == "__main__":
    main()
