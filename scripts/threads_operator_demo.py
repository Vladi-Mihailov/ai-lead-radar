"""Демонстрация режима «обсуждения → оператор» на СИНТЕТИЧЕСКИХ данных.

Что делает: прогоняет 7 выдуманных публикаций через тот же конвейер, что и
боевой сбор (классификатор правил → DirectionProcessor → QueueIntake), в
очередь попадают только свежие запросы спроса в Тбилиси; затем диспетчер
очереди «рассылает» карточки двум выдуманным операторам и проигрывает
сценарий: взятие, попытка второго оператора взять ту же карточку, ответ,
личный пропуск, «неактуально» без взятия, возврат по таймауту, истечение.
Каждое состояние карточки у каждого оператора и итоговая статистика
сотрудников записываются в docs/threads/demo/operator_queue.md.

Чего НЕ делает: не ходит в сеть и в Telegram (отправка — подделка в
памяти), не читает токен, не пишет в боевую БД (БД — во временной папке).
Ссылки — домен threads.demo.invalid (RFC 2606): ни к какому реальному
аккаунту они не ведут. Операторы — numeric id 1001/1002, не Telegram.

Запуск:
    .venv/Scripts/python.exe -X utf8 scripts/threads_operator_demo.py
"""

import asyncio
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor import operator_queue as oq  # noqa: E402
from reader.threads_monitor.config import load_threads_config  # noqa: E402
from reader.threads_monitor.factory import build_classifier  # noqa: E402
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost  # noqa: E402
from reader.threads_monitor.storage import ThreadsRepository  # noqa: E402

OUT = PROJECT_ROOT / "docs" / "threads" / "demo" / "operator_queue.md"
NOW = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)   # 13:00 по Тбилиси
OP1, OP2 = 1001, 1002
OPERATORS = ((OP1, "Оператор 1"), (OP2, "Оператор 2"))

# Выдуманные короткие тексты (не из Threads). Ожидаемое решение — справа.
POSTS = [
    ("Где купить Седжаро в Тбилиси?", 7, "в очередь: покупка"),
    ("Кто привезёт Оземпик из России в Тбилиси?", 12, "в очередь: доставка"),
    ("В каких аптеках Тбилиси есть Семавик?", 25, "в очередь: наличие"),
    ("Сколько стоит Тирзетта в Тбилиси?", 40, "в очередь: цена"),
    ("Где найти Тирзетту?", 9, "нет: город не указан — только статистика без географии"),
    ("Продаю Мунджаро, Тбилиси, пишите в лс", 15, "нет: объявление продавца"),
    ("Колю Семавик месяц, минус 4 кг", 30, "нет: личный опыт, не спрос"),
]


class FakeTelegram:
    def __init__(self):
        self.next_id = 500
        self.current: dict[tuple[int, int], tuple[str, list]] = {}

    async def send(self, chat_id, text, rows):
        self.next_id += 1
        self.current[(chat_id, self.next_id)] = (text, rows)
        return self.next_id

    async def edit(self, chat_id, message_id, text, rows):
        self.current[(chat_id, message_id)] = (text, rows)

    def card(self, chat_id, number):
        for (c, _m), value in self.current.items():
            if c == chat_id and oq.card_number(number) + "\n" in value[0]:
                return value
        return None


def render(card) -> str:
    if card is None:
        return "_(карточки нет)_"
    text, rows = card
    out = ["```", text]
    for row in rows:
        out.append("  ".join(f"[{label}]" + (" → ссылка на публикацию" if isinstance(data, str) else "")
                             for label, data in row))
    out.append("```")
    return "\n".join(out)


async def main() -> int:
    base = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    qcfg = replace(base.operator_queue, enabled=True, operators=OPERATORS)
    d = base.direction("medicine_tbilisi")
    lines = [
        "# Демо: обсуждения Threads → операторы (синтетика)",
        "",
        "Сгенерировано `scripts/threads_operator_demo.py`. Тексты выдуманы, ссылки — домен",
        "`threads.demo.invalid` (не ведёт ни к одному аккаунту), операторы — id 1001/1002, Telegram",
        "не используется. Режим в конфигурации выключен (`operator_queue.enabled: false`).",
        "",
        "## 1. Что попало в очередь",
        "",
        "| Синтетическая публикация | Ожидание | Решение классификатора | В очереди |",
        "|---|---|---|---|",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        repo = ThreadsRepository(Path(tmp) / "demo.db")
        store = oq.OperatorQueueStore(repo.conn, demo=True)
        classifier = build_classifier(base, d)
        processor = DirectionProcessor(d.id, classifier, repo, b"demo-salt",
                                       queue_intake=oq.QueueIntake(store, qcfg))
        for i, (text, minutes, expected) in enumerate(POSTS, 1):
            post = ThreadsPost(id=f"demo{i}", text=text, timestamp=NOW - timedelta(minutes=minutes),
                               permalink=f"https://threads.demo.invalid/post/DEMO-{i:03d}")
            result = classifier.classify_rules(text)
            stats = await processor.process([post], query_key="demo", now=NOW)
            lines.append(f"| {text} | {expected} | {result.category}, {result.geo}, "
                         f"в статистике: {'да' if result.counted else 'нет'} | {'✅' if stats.queued else '—'} |")

        tg = FakeTelegram()
        clock = {"now": NOW}
        dispatcher = oq.OperatorQueueDispatcher(store, qcfg, tg.send, tg.edit, clock=lambda: clock["now"])
        sent = await dispatcher.check_once()
        lines += ["", f"Карточек отправлено: {sent} (4 обсуждения × 2 оператора).", ""]

        def snapshot(title: str, number: int, ops=(OP1, OP2)):
            lines.extend([f"### {title}", ""])
            for op in ops:
                lines.extend([f"**{dict(OPERATORS)[op]}:**", "", render(tg.card(op, number)), ""])

        async def press(action, number, op, at_minutes):
            clock["now"] = NOW + timedelta(minutes=at_minutes)
            result = await dispatcher.handle_callback(oq.callback(action, number), op)
            lines.append(f"> {dict(OPERATORS)[op]} нажимает кнопку → всплывающее сообщение: «{result.toast}»")
            lines.append("")
            return result

        lines += ["## 2. Карточка №1: взятие, конфликт, ответ", ""]
        snapshot("Новая карточка у обоих операторов", 1)
        await press(oq.ACTION_TAKE, 1, OP1, 3)
        await press(oq.ACTION_TAKE, 1, OP2, 3)
        snapshot("После взятия: у второго оператора кнопок и ссылки больше нет", 1)
        await press(oq.ACTION_ANSWERED, 1, OP1, 9)
        snapshot("Ответ предоставлен: ссылка стёрта из БД, кнопки убраны у всех копий", 1)

        lines += ["## 3. Карточка №2: личный пропуск", ""]
        await press(oq.ACTION_SKIP, 2, OP1, 10)
        snapshot("Оператор 1 пропустил — у Оператора 2 карточка осталась", 2)
        await press(oq.ACTION_TAKE, 2, OP2, 11)
        await press(oq.ACTION_ANSWERED, 2, OP2, 20)

        lines += ["## 4. Карточка №3: результат — только после взятия", ""]
        await press(oq.ACTION_IRRELEVANT, 3, OP2, 12)
        await press(oq.ACTION_TAKE, 3, OP2, 12)
        await press(oq.ACTION_IRRELEVANT, 3, OP2, 13)
        snapshot("Закрыто как неактуальное", 3, ops=(OP1,))

        lines += ["## 5. Карточка №4: возврат по таймауту и истечение", ""]
        await press(oq.ACTION_TAKE, 4, OP1, 13)
        clock["now"] = NOW + timedelta(minutes=13 + qcfg.take_timeout_minutes - qcfg.warn_before_minutes + 1)
        await dispatcher.check_once()
        warning = [v for (c, _m), v in sorted(tg.current.items()) if c == OP1 and v[0].startswith("⏳")]
        lines.extend([f"### За {qcfg.warn_before_minutes} мин до автовозврата — предупреждение взявшему", "",
                      render(warning[-1] if warning else None), ""])
        clock["now"] = NOW + timedelta(minutes=13 + qcfg.take_timeout_minutes + 1)
        await dispatcher.check_once()
        snapshot(f"Не закрыта за {qcfg.take_timeout_minutes} мин — вернулась в очередь (свежая карточка)", 4,
                 ops=(OP2,))
        clock["now"] = NOW + timedelta(hours=qcfg.link_ttl_hours, minutes=1)
        await dispatcher.check_once()
        snapshot(f"Через {qcfg.link_ttl_hours} ч без ответа — истекла, ссылка стёрта", 4, ops=(OP2,))

        stats = store.stats(NOW - timedelta(days=1), NOW + timedelta(days=4), OPERATORS)
        lines += ["## 6. Статистика сотрудников (экран «🙋 Операторы» в админ-боте)", "", "```",
                  oq.format_staff_stats(stats, "демо"), "```", ""]
        dump = repo.dump_all_text()
        lines += [
            "## 7. Проверка хранения после сценария",
            "",
            f"- ссылок (`https://`) в БД: {dump.count('https://')}",
            f"- колонки thr_opq_items: {', '.join(repo.table_columns()['thr_opq_items'])}",
            "- текстов публикаций, имён, username, препаратов рядом со ссылкой в БД нет "
            "(проверяется тестами tests/test_threads_operator_queue.py).",
            "",
        ]
        repo.close()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"демо записано: {OUT.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
