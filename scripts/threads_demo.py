"""Локальный демо-режим Threads-аналитики «💊 Медицина | Тбилиси».

Что делает:
- создаёт ОТДЕЛЬНУЮ БД (по умолчанию data/threads_demo/threads_demo.db),
  помечает её demo_mode=1 и наполняет 30 днями СИНТЕТИЧЕСКИХ публикаций
  (шаблоны ниже, без реальных текстов, авторов и ссылок) через тот же
  конвейер, что и боевой сбор: классификатор правил → DirectionProcessor →
  HMAC-дедупликация по id публикации;
- имитирует полноту наблюдения: обычные дни, день с 429 (часть проверок
  пропущена), день с ошибками API, ответы ровно в limit с дочитыванием окна;
- рисует экраны раздела бота (тот же ThreadsController, что в админ-боте)
  и ежедневный отчёт в stdout и в docs/threads/demo/screens.md, сохраняет
  Excel-выгрузку за 30 дней рядом с демо-БД.

Чего НЕ делает: не читает токен Threads, не ходит в сеть, не вызывает AI,
не отправляет сообщений в Telegram (уведомления — LogNotifier с тестовым
получателем 1), не трогает боевую БД (путь сверяется и отклоняется).

Повторный запуск не удваивает данные: для каждого дня в БД хранится, до
какого момента он наполнен и какие счётчики уже записаны, — дописывается
только разница (тот же --now ничего не добавляет); публикации к тому же
дедуплицируются по HMAC id, ежедневный отчёт за дату отправляется один раз.

Запуск:
    .venv/Scripts/python.exe -X utf8 scripts/threads_demo.py            # наполнить + экраны
    .venv/Scripts/python.exe -X utf8 scripts/threads_demo.py --reset    # пересоздать демо-БД
"""

import argparse
import asyncio
import json
import logging
import random
import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.threads_monitor import coverage as cov  # noqa: E402
from reader.threads_monitor.config import load_threads_config  # noqa: E402
from reader.threads_monitor.factory import build_classifier, build_lexicon  # noqa: E402
from reader.threads_monitor.jobs import ThreadsDailyReportJob  # noqa: E402
from reader.threads_monitor.notifier import LogNotifier  # noqa: E402
from reader.threads_monitor.panel import ThreadsPanelService  # noqa: E402
from reader.threads_monitor.planner import build_query_specs  # noqa: E402
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost  # noqa: E402
from reader.threads_monitor.stats import resolve_period, summarize  # noqa: E402
from reader.threads_monitor.storage import ThreadsRepository, format_time  # noqa: E402
from reader.threads_monitor.texts import format_daily_report  # noqa: E402

CONFIG = PROJECT_ROOT / "config" / "threads_directions.yaml"
DEFAULT_DB = PROJECT_ROOT / "data" / "threads_demo" / "threads_demo.db"
DEFAULT_OUT = PROJECT_ROOT / "docs" / "threads" / "demo" / "screens.md"
DIRECTION = "medicine_tbilisi"
DEMO_SALT = b"threads-demo-salt-not-for-production"
DEMO_RECIPIENT = 1            # не Telegram id: LogNotifier только пишет в лог
DEMO_ADMIN = 1
DAYS = 30
# Фиксированное «сейчас» — экраны воспроизводимы; --now меняет.
DEFAULT_NOW = datetime(2026, 12, 28, 7, 30, tzinfo=timezone.utc)   # 11:30 Тбилиси
STATE_SEEDED = "demo_seeded:"

# ---------------- синтетические публикации ----------------
# Шаблоны написаны для демо; {d} — название препарата из словаря.
DRUGS_WEIGHTED = [("Мунджаро", 5), ("Оземпик", 5), ("Саксенда", 3), ("Кеппра", 2), ("Седжаро", 2), ("Тирзетта", 1)]
TEMPLATES = {
    "availability": [
        "Где в Тбилиси сейчас есть {d}? Обошла несколько аптек — нигде нет.",
        "Подскажите, в какой аптеке Тбилиси бывает {d}?",
        "Anyone know a pharmacy in Tbilisi that has {d} in stock?",
        "თბილისში სად არის {d}? ვერსად ვიპოვე.",
    ],
    "purchase": [
        "Хочу купить {d} в Тбилиси, подскажите где.",
        "Where can I buy {d} in Tbilisi?",
        "Нужен {d}, Тбилиси, куплю.",
    ],
    "delivery": [
        "Кто может привезти {d} в Тбилиси из Европы?",
        "Can someone bring {d} to Tbilisi next week?",
        "Есть ли доставка {d} по Тбилиси?",
    ],
    "price": [
        "Сколько стоит {d} в аптеках Тбилиси?",
        "How much is {d} in Tbilisi pharmacies?",
    ],
    "seller": [
        "Продаю {d}, Тбилиси, пишите в лс.",
        "Привезу {d} в Тбилиси под заказ, пишите.",
    ],
    "other_city": [
        "Ищу {d} в Батуми, где есть?",
        "Where to buy {d} in Yerevan?",
    ],
    "no_geo": [
        "Где найти {d}? Очень нужно.",
    ],
    "new_term": [
        "Где в Тбилиси купить Трулисити? Нигде не могу найти.",
        "Кто знает, есть ли Трулисити в аптеках Тбилиси?",
    ],
}
KIND_WEIGHTS = [
    ("availability", 30), ("purchase", 16), ("delivery", 12), ("price", 10),
    ("seller", 10), ("other_city", 8), ("no_geo", 6), ("new_term", 2),
]


def _pick(rng: random.Random, weighted):
    items, weights = zip(*weighted)
    return rng.choices(items, weights=weights, k=1)[0]


def synthetic_posts(day: date, tz, rng: random.Random, offset: int) -> list[ThreadsPost]:
    # Немного больше спроса к концу периода и по будням — чтобы динамика была видна.
    base = 7 + (DAYS - offset) // 6 + (2 if day.weekday() < 5 else 0)
    count = max(3, base + rng.randint(-2, 2))
    posts = []
    for i in range(count):
        kind = _pick(rng, KIND_WEIGHTS)
        drug = _pick(rng, DRUGS_WEIGHTED)
        text = rng.choice(TEMPLATES[kind]).format(d=drug)
        local = datetime.combine(day, time(8, 0), tzinfo=tz) + timedelta(minutes=rng.randint(0, 14 * 60))
        posts.append(ThreadsPost(id=f"demo-{day:%Y%m%d}-{i:03d}", text=text, timestamp=local.astimezone(timezone.utc)))
    return posts


RATE_LIMIT_DAY, ERROR_DAY, AT_LIMIT_DAY = 3, 11, 6


def coverage_for_day(offset: int, planned: int, rng: random.Random | None) -> dict[str, int]:
    """Имитация счётчиков полноты за день (offset — дней назад от «сейчас»)."""
    c = {cov.C_OK: planned, cov.C_EMPTY: int(planned * 0.7)}
    if offset == RATE_LIMIT_DAY:      # лимит API: пауза по Retry-After — 45 % проверок пропущено
        missed = int(planned * 0.45)
        c.update({cov.C_OK: planned - missed, cov.C_MISSED_RATE_LIMIT: missed, cov.C_RATE_LIMITED: 1})
    elif offset == ERROR_DAY:   # временные ошибки API
        missed = int(planned * 0.2)
        c.update({cov.C_OK: planned - missed, cov.C_FAILED: missed, cov.C_MISSED_ERROR: missed})
    elif offset == AT_LIMIT_DAY:    # ответы ровно в limit, окно дочитано через until
        c.update({cov.C_AT_LIMIT: 2, cov.C_SPLITS: 3})
    c[cov.C_EMPTY] = min(c[cov.C_EMPTY], c[cov.C_OK])
    c["api_requests"] = c[cov.C_OK] + c.get(cov.C_SPLITS, 0) + c.get(cov.C_FAILED, 0)
    c["api_nonempty"] = c[cov.C_OK] - c[cov.C_EMPTY]
    return c


# ---------------- демо-окружение ----------------

def demo_config(db: Path):
    cfg = load_threads_config(CONFIG, root=PROJECT_ROOT)
    token_cfg = replace(cfg.api.token, file=db.parent / "no_token.json", env_var="THREADS_DEMO_TOKEN_UNSET",
                        expires_at_env_var="THREADS_DEMO_TOKEN_EXPIRES_UNSET")
    directions = tuple(
        replace(d, daily_report_recipients=(DEMO_RECIPIENT,), alert_recipients=(DEMO_RECIPIENT,))
        for d in cfg.directions
    )
    return replace(cfg, api=replace(cfg.api, token=token_cfg), admin_panel_enabled=True,
                   directions=directions, ai=replace(cfg.ai, enabled=False))


def open_demo_repo(cfg, db: Path, *, reset: bool) -> ThreadsRepository:
    prod = cfg.resolve(load_threads_config(CONFIG, root=PROJECT_ROOT).storage.db_file).resolve()
    if db.resolve() == prod:
        raise SystemExit(f"Отказ: {db} — это боевая БД Threads. Демо пишет только в отдельный файл.")
    db.parent.mkdir(parents=True, exist_ok=True)
    if reset:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
    existed = db.exists()
    repo = ThreadsRepository(db, timezone_name=cfg.timezone)
    if existed and not cov.is_demo(repo):
        repo.close()
        raise SystemExit(f"Отказ: {db} существует и не помечен как демо (demo_mode=1).")
    repo.set_state(cov.STATE_DEMO, "1")
    return repo


async def seed(cfg, repo: ThreadsRepository, now: datetime) -> tuple[int, int]:
    d = cfg.direction(DIRECTION)
    lexicon = build_lexicon(cfg, d)
    processor = DirectionProcessor(
        d.id, build_classifier(cfg, d, ai_classify=None, lexicon=lexicon), repo, DEMO_SALT,
        dedup_retention=timedelta(days=cfg.storage.dedup_retention_days),
        near_duplicate_max_distance=cfg.storage.near_duplicate_max_distance,
        unknown_reveal_at=lexicon.unknown_min_occurrences,
    )
    specs = build_query_specs(cfg.enabled_directions(), {d.id: lexicon})
    per_day = cov.planned_per_day([s.min_interval_minutes for s in specs], cfg.api.budget.usable, cfg.api.budget.window_hours)
    tz = repo.tz
    today = now.astimezone(tz).date()
    start = today - timedelta(days=DAYS - 1)
    obs_start = datetime.combine(start, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
    cov.mark_observation_started(repo, obs_start)
    seeded_days = posts_total = 0
    for offset in range(DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        key = STATE_SEEDED + day.isoformat()
        progress = json.loads(repo.get_state(key) or "{}")
        day_end = datetime.combine(day, time(23, 59), tzinfo=tz).astimezone(timezone.utc)
        cutoff = min(day_end, now)
        done_until = datetime.fromisoformat(progress["cutoff"]) if progress.get("cutoff") else None
        if done_until is not None and done_until >= cutoff:
            continue        # уже наполнено до этого момента — повторный запуск ничего не добавляет
        rng = random.Random(f"demo-{day.isoformat()}")
        posts = [
            p for p in synthetic_posts(day, tz, rng, offset)
            if p.timestamp <= cutoff and (done_until is None or p.timestamp > done_until)
        ]
        await processor.process(posts, query_key="demo", now=cutoff)
        planned = cov.coverage(repo, day, day, per_day=per_day, now=now).planned
        written = progress.get("counters", {})
        target = coverage_for_day(offset, planned, rng)
        for metric, value in target.items():
            delta = value - int(written.get(metric, 0))
            if delta > 0:
                repo.incr(day.isoformat(), "", metric, delta)
        repo.set_state(key, json.dumps({"cutoff": cutoff.isoformat(), "counters": target}))
        seeded_days += 1
        posts_total += len(posts)
    repo.set_state(cov.STATE_LAST_SUCCESS, format_time(now - timedelta(minutes=7)))
    return seeded_days, posts_total


# ---------------- экраны ----------------

def render(reply) -> str:
    out = [reply.text]
    if reply.inline_rows:
        out.append("")
        for row in reply.inline_rows:
            out.append("  ".join(f"[{label}]" for label, _ in row))
    if reply.document:
        filename, content = reply.document
        out.append(f"\n📎 {filename} ({len(content)} байт)")
    return "\n".join(out)


def screens(cfg, repo: ThreadsRepository, now: datetime, excel_path: Path) -> list[tuple[str, str]]:
    from reader.inviter_admin_bot import threads_callbacks as cb
    from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
    from reader.inviter_admin_bot.threads_controller import ThreadsController

    panel = ThreadsPanelService(cfg, repo, clock=lambda: now)
    states = AdminBotConversationStateRepository(":memory:")
    controller = ThreadsController(panel, states, is_trusted=lambda uid: uid == DEMO_ADMIN)
    title = cfg.direction(DIRECTION).title

    def click(view, period=None):
        data = cb.view(DIRECTION, view, period) if period else cb.view(DIRECTION, view)
        return controller.handle_callback(data, chat_id=DEMO_ADMIN, telegram_user_id=DEMO_ADMIN)

    out = [("Кнопка раздела в главном меню бота", render(controller.handle_text(title, chat_id=DEMO_ADMIN, telegram_user_id=DEMO_ADMIN)))]
    out.append(("📊 Спрос сегодня", render(click(cb.VIEW_TODAY))))
    out.append(("📈 Динамика спроса — 30 дней", render(click(cb.VIEW_TREND, "30d"))))
    out.append(("💊 Популярные препараты — 7 дней", render(click(cb.VIEW_PRODUCTS, "7d"))))
    out.append(("🚚 Спрос на доставку — 7 дней", render(click(cb.VIEW_DELIVERY, "7d"))))
    out.append(("📋 Статистика — 7 дней", render(click(cb.VIEW_STATS, "7d"))))
    out.append(("📋 Статистика — 30 дней", render(click(cb.VIEW_STATS, "30d"))))
    out.append(("🆕 Новые препараты", render(click(cb.VIEW_NEW_TERMS))))
    out.append(("📡 Источник данных", render(click(cb.VIEW_SOURCE))))
    excel = click(cb.VIEW_EXCEL, "30d")
    if excel.document:
        excel_path.write_bytes(excel.document[1])
    out.append(("📤 Выгрузить Excel — 30 дней", render(excel)))
    states.close()
    return out


async def mode_screens(cfg, now: datetime) -> list[tuple[str, str]]:
    """Те же экраны в других режимах источника — каждый во временной БД
    (удаляется после запуска): «нет доступа» (так раздел выглядит сейчас,
    без Meta), «только свои посты», «частичные данные»."""
    import tempfile
    from reader.inviter_admin_bot import threads_callbacks as cb
    from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
    from reader.inviter_admin_bot.threads_controller import ThreadsController
    from reader.threads_monitor.token_store import TokenRecord, TokenStore

    d = cfg.direction(DIRECTION)
    lexicon = build_lexicon(cfg, d)
    out = []
    scenarios = [
        ("⛔ нет доступа — токена нет (текущее состояние без Meta)", "none"),
        ("🟡 только свои посты — токен есть, но выдача содержит только свои публикации", "own"),
        ("🟠 частичные данные — чужие публикации видны, два последних дня паузы по 429", "partial"),
    ]
    for caption, kind in scenarios:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            scfg = replace(cfg, api=replace(cfg.api, token=replace(cfg.api.token, file=tmp / "token.json")))
            repo = ThreadsRepository(tmp / "mode.db", timezone_name=cfg.timezone)
            processor = DirectionProcessor(d.id, build_classifier(scfg, d, ai_classify=None, lexicon=lexicon), repo, DEMO_SALT)
            tz = repo.tz
            today = now.astimezone(tz).date()
            for offset in range(14, -1, -1):
                day = today - timedelta(days=offset)
                rng = random.Random(f"demo-{day.isoformat()}")
                cutoff = min(datetime.combine(day, time(23, 59), tzinfo=tz).astimezone(timezone.utc), now)
                await processor.process([p for p in synthetic_posts(day, tz, rng, offset) if p.timestamp <= cutoff],
                                        query_key="demo", now=cutoff)
            if kind != "none":
                TokenStore(tmp / "token.json").save(TokenRecord("DEMO-NOT-A-REAL-TOKEN", now - timedelta(days=2), now + timedelta(days=58)))
                start = datetime.combine(today - timedelta(days=14), time(0, 0), tzinfo=tz).astimezone(timezone.utc)
                cov.mark_observation_started(repo, start)
                repo.set_state(cov.STATE_LAST_SUCCESS, format_time(now - timedelta(minutes=12)))
                specs = build_query_specs(cfg.enabled_directions(), {d.id: lexicon})
                per_day = cov.planned_per_day([s.min_interval_minutes for s in specs], cfg.api.budget.usable,
                                              cfg.api.budget.window_hours)
                for offset in range(14, -1, -1):
                    day = today - timedelta(days=offset)
                    planned = cov.coverage(repo, day, day, per_day=per_day, now=now).planned
                    for metric, value in coverage_for_day(RATE_LIMIT_DAY if kind == "partial" and offset in (1, 2) else 0, planned, None).items():
                        if value:
                            repo.incr(day.isoformat(), "", metric, value)
            if kind == "own":
                repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_OWN)
                repo.set_state(cov.STATE_RIGHTS_AT, format_time(now - timedelta(minutes=12)))
            if kind == "partial":
                repo.set_state(cov.STATE_RIGHTS, cov.RIGHTS_PUBLIC)
                repo.set_state(cov.STATE_PUBLIC_SEEN_AT, format_time(now - timedelta(minutes=12)))
                repo.set_state(cov.STATE_RIGHTS_AT, format_time(now - timedelta(minutes=12)))
            panel = ThreadsPanelService(scfg, repo, clock=lambda: now)
            states = AdminBotConversationStateRepository(":memory:")
            controller = ThreadsController(panel, states, is_trusted=lambda uid: uid == DEMO_ADMIN)

            def click(view, period=None):
                data = cb.view(DIRECTION, view, period) if period else cb.view(DIRECTION, view)
                return controller.handle_callback(data, chat_id=DEMO_ADMIN, telegram_user_id=DEMO_ADMIN)

            out.append((f"{caption}: 📋 Статистика — 7 дней", render(click(cb.VIEW_STATS, "7d"))))
            if kind != "partial":
                out.append((f"{caption}: 📡 Источник данных", render(click(cb.VIEW_SOURCE))))
            else:
                out.append((f"{caption}: 📈 Динамика спроса — 7 дней", render(click(cb.VIEW_TREND, "7d"))))
            states.close()
            repo.close()
    return out


async def daily_report(cfg, repo: ThreadsRepository, now: datetime) -> tuple[str, str]:
    """Ежедневный отчёт: отправка (LogNotifier) — один раз за дату; текст для
    экрана строится тем же кодом и при повторном запуске."""
    d = cfg.direction(DIRECTION)
    lexicon = build_lexicon(cfg, d)
    specs = build_query_specs(cfg.enabled_directions(), {d.id: lexicon})
    notifier = LogNotifier()
    from reader.threads_monitor.token_store import TokenStore
    tokens = TokenStore(cfg.resolve(cfg.api.token.file), env_var=cfg.api.token.env_var,
                        expires_env_var=cfg.api.token.expires_at_env_var)
    job = ThreadsDailyReportJob(cfg, repo, notifier, clock=lambda: now, token_store=tokens, specs=specs,
                                min_term_occurrences={d.id: lexicon.unknown_min_occurrences})
    due = await job.should_run(now)
    if due:
        await job.run()
    today = now.astimezone(repo.tz).date()
    period = resolve_period("yesterday", today)
    summary = summarize(repo, d.id, period, min_term_occurrences=lexicon.unknown_min_occurrences)
    previous = summarize(repo, d.id, period.previous(), min_term_occurrences=lexicon.unknown_min_occurrences)
    status, current_cov, prev_cov = job._source(now, period)
    text = format_daily_report(d.title, summary, previous, source=status, cov=current_cov, prev_cov=prev_cov, tz=repo.tz)
    note = (f"отправлен тестовому получателю {DEMO_RECIPIENT} через LogNotifier (в Telegram ничего не уходит)"
            if due else "за эту дату уже отправлялся — повторный запуск отчёт не дублирует")
    return text, note


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="путь к ОТДЕЛЬНОЙ демо-БД")
    parser.add_argument("--reset", action="store_true", help="пересоздать демо-БД")
    parser.add_argument("--now", default=None, help="«сейчас» в ISO 8601 (по умолчанию 2026-12-28T07:30Z)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="куда записать экраны (markdown)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    now = datetime.fromisoformat(args.now) if args.now else DEFAULT_NOW
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    db = args.db if args.db.is_absolute() else (PROJECT_ROOT / args.db)
    cfg = demo_config(db)
    repo = open_demo_repo(cfg, db, reset=args.reset)
    try:
        seeded, posts = asyncio.run(seed(cfg, repo, now))
        report, report_note = asyncio.run(daily_report(cfg, repo, now))
        excel_path = db.parent / "threads_demo_30d.xlsx"
        shots = screens(cfg, repo, now, excel_path)
    finally:
        repo.close()
    modes = asyncio.run(mode_screens(cfg, now))

    local = now.astimezone(cfg_tz(cfg))
    header = [
        "# Демо: экраны раздела «💊 Медицина | Тбилиси»",
        "",
        "Сгенерировано `scripts/threads_demo.py`: отдельная демо-БД, СИНТЕТИЧЕСКИЕ публикации,",
        "без токена Threads, без сети, без AI, без отправки в Telegram. Цифры показывают работу",
        "отчётов, а не рынок.",
        "",
        f"«Сейчас» в демо: {local:%d.%m.%Y %H:%M} (Тбилиси). Наполнено дней в этом запуске: {seeded}, "
        f"публикаций: {posts}.",
        "",
    ]
    body = [f"## Ежедневный отчёт (09:00 Тбилиси) — {report_note}", "", "```", report, "```", ""]
    for name, text in shots:
        body += [f"## {name}", "", "```", text, "```", ""]
    body += ["# Другие режимы источника (временные БД, те же синтетические публикации)", ""]
    for name, text in modes:
        body += [f"## {name}", "", "```", text, "```", ""]
    md = "\n".join(header + body)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(md, encoding="utf-8")
    print(md)
    print(f"\nДемо-БД: {db}\nExcel: {excel_path}\nЭкраны: {args.out}")


def cfg_tz(cfg):
    from zoneinfo import ZoneInfo
    return ZoneInfo(cfg.timezone)


if __name__ == "__main__":
    main()
