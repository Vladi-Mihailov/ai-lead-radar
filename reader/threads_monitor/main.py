"""Точка входа Threads-монитора: python -m reader.threads_monitor.main

Отдельный процесс (свой systemd-юнит, deploy/ai-lead-radar-threads-monitor.service
— черновик, не установлен). Не трогает reader/main.py и боты.

Режимы:
    (без аргументов)          — постоянная работа по расписанию;
    --fixtures FILE.jsonl     — локально: прогнать публикации из файла через
                                тот же конвейер (дедупликация, классификация,
                                запись) без сети, затем напечатать сводку;
    --report                  — напечатать текст ежедневного отчёта (вчера);
    --once                    — один тик планировщика и выход.

Без токена Threads процесс работает (отчёты, обслуживание), сбор простаивает.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from reader.jobs.scheduler import Scheduler  # noqa: E402
from reader.logging_setup import setup_logging  # noqa: E402
from reader.threads_monitor.api_client import ThreadsApiClient, parse_timestamp  # noqa: E402
from reader.threads_monitor.config import ThreadsConfigError, ThreadsMonitorConfig, load_threads_config  # noqa: E402
from reader.threads_monitor.dedup import load_or_create_salt  # noqa: E402
from reader.threads_monitor.factory import build_classifier, build_lexicon  # noqa: E402
from reader.threads_monitor.jobs import (  # noqa: E402
    ThreadsCollectorJob,
    ThreadsDailyReportJob,
    ThreadsMaintenanceJob,
    ThreadsTokenJob,
)
from reader.threads_monitor.health import ThreadsHealthJob  # noqa: E402
from reader.threads_monitor.notifier import BotApiNotifier, LogNotifier  # noqa: E402
from reader.threads_monitor.planner import QueryPlanner, build_query_specs  # noqa: E402
from reader.threads_monitor.processor import DirectionProcessor, ThreadsPost  # noqa: E402
from reader.threads_monitor.stats import resolve_period, summarize, today_local  # noqa: E402
from reader.threads_monitor.storage import ThreadsRepository  # noqa: E402
from reader.threads_monitor.texts import format_daily_report, format_stats  # noqa: E402
from reader.threads_monitor.token_store import TokenStore  # noqa: E402

CONFIG_PATH = PROJECT_ROOT / "config" / "threads_directions.yaml"
NEAR_DUPLICATE_WINDOW = timedelta(hours=72)

logger = logging.getLogger(__name__)


class Runtime:
    def __init__(self, cfg: ThreadsMonitorConfig, *, db_path: Path | None = None, http: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.repo = ThreadsRepository(db_path or cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
        self.salt = load_or_create_salt(cfg.storage.dedup_salt_env_var, cfg.resolve(cfg.storage.dedup_salt_file))
        self.http = http
        self.lexicons = {}
        self.processors: dict[str, DirectionProcessor] = {}
        self.queue_store = None
        queue_intake = None
        if cfg.operator_queue.enabled:
            from reader.threads_monitor.operator_queue import OperatorQueueStore, QueueIntake
            self.queue_store = OperatorQueueStore(self.repo.conn)
            queue_intake = QueueIntake(self.queue_store, cfg.operator_queue)
        for d in cfg.enabled_directions():
            lexicon = build_lexicon(cfg, d)
            self.lexicons[d.id] = lexicon
            ai = self._build_ai(d.id)
            classifier = build_classifier(cfg, d, ai_classify=ai, lexicon=lexicon)
            self.processors[d.id] = DirectionProcessor(
                d.id, classifier, self.repo, self.salt,
                dedup_retention=timedelta(days=cfg.storage.dedup_retention_days),
                near_duplicate_window=NEAR_DUPLICATE_WINDOW,
                near_duplicate_max_distance=cfg.storage.near_duplicate_max_distance,
                unknown_reveal_at=lexicon.unknown_min_occurrences,
                queue_intake=queue_intake if d.id == cfg.operator_queue.direction else None,
            )
        self.specs = build_query_specs(cfg.enabled_directions(), self.lexicons)
        self.planner = QueryPlanner(self.repo, cfg.api.budget)
        self.planner.register(self.specs)
        self.tokens = TokenStore(
            cfg.resolve(cfg.api.token.file), env_var=cfg.api.token.env_var,
            expires_env_var=cfg.api.token.expires_at_env_var,
        )

    def _build_ai(self, direction_id: str):
        if not self.cfg.ai.enabled:
            return None
        key = os.getenv(self.cfg.ai.api_key_env_var)
        if not key:
            logger.warning("threads: ai.enabled, но %s не задан — этап 2 выключен", self.cfg.ai.api_key_env_var)
            return None
        from reader.threads_monitor.ai_stage import OpenAiDemandStage
        return OpenAiDemandStage(self.cfg.ai, key, self.repo, direction=direction_id)

    def notifier(self):
        if self.cfg.notifications.transport == "bot_api":
            token = os.getenv(self.cfg.notifications.bot_token_env_var)
            if token and self.http is not None:
                return BotApiNotifier(self.http, token, self.cfg.notifications.allowed_recipient_ids)
            logger.warning("threads: transport=bot_api, но токен бота не задан — уведомления только в лог")
        return LogNotifier()

    def jobs(self, notifier) -> list:
        # Клиент строится всегда: токен читается при каждом запросе, поэтому
        # токен, полученный через oauth_cli при работающем сервисе,
        # подхватывается без перезапуска (сбор ждёт его появления).
        client = ThreadsApiClient(
            self.http, self.cfg.api, self.tokens.current_token, with_permalink=self.cfg.operator_queue.enabled,
        ) if self.http is not None else None
        if self.tokens.load() is None:
            logger.warning("threads: токен не настроен — сбор ждёт oauth_cli exchange")
        min_terms = {d: lex.unknown_min_occurrences for d, lex in self.lexicons.items()}
        return [
            ThreadsCollectorJob(self.cfg, self.repo, self.planner, self.specs, self.processors, client, self.tokens, notifier),
            ThreadsTokenJob(self.cfg, self.repo, self.tokens, client, notifier),
            ThreadsDailyReportJob(
                self.cfg, self.repo, notifier, min_term_occurrences=min_terms, token_store=self.tokens, specs=self.specs,
            ),
            ThreadsMaintenanceJob(self.cfg, self.repo, text_window=NEAR_DUPLICATE_WINDOW),
            ThreadsHealthJob(self.cfg, self.repo, self.tokens, notifier),
        ]


def load_fixture_posts(path: Path) -> list[ThreadsPost]:
    posts = []
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    for i, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        raw = json.loads(line)
        ts = parse_timestamp(raw.get("timestamp")) if raw.get("timestamp") else base + timedelta(seconds=i)
        posts.append(ThreadsPost(id=str(raw.get("post_id") or raw.get("id")), text=raw["text"], timestamp=ts))
    return posts


async def run_fixtures(cfg: ThreadsMonitorConfig, path: Path, *, db_path: Path | None) -> str:
    rt = Runtime(cfg, db_path=db_path)
    out = []
    posts = load_fixture_posts(path)
    for d_id, processor in rt.processors.items():
        stats = await processor.process(posts, query_key="fixtures")
        today = today_local(rt.repo)
        summary = summarize(rt.repo, d_id, resolve_period("today", today))
        previous = summarize(rt.repo, d_id, resolve_period("yesterday", today))
        out.append(f"[{d_id}] получено {stats.received}, дубликатов {stats.duplicates}, "
                   f"обработано {stats.processed}, спрос {stats.demand}, в статистике {stats.counted}")
        out.append(format_stats(cfg.direction(d_id).title, summary, previous))
    rt.repo.close()
    return "\n\n".join(out)


async def run_forever(cfg: ThreadsMonitorConfig, *, once: bool = False) -> None:
    async with httpx.AsyncClient(headers={"User-Agent": "ai-lead-radar-threads-monitor/1.0"}) as http:
        rt = Runtime(cfg, http=http)
        notifier = rt.notifier()
        scheduler = Scheduler(rt.jobs(notifier), poll_interval_seconds=cfg.tick_seconds)
        status = rt.planner.status(datetime.now(timezone.utc))
        logger.info(
            "threads: направлений %d, запросов %d, бюджет %d/%dч (использовано непустых %d), темп ≥ %.0f с",
            len(rt.processors), len(rt.specs), status.usable, status.window_hours, status.used_nonempty,
            status.min_gap_seconds,
        )
        try:
            if once:
                await scheduler.tick(datetime.now(timezone.utc))
            else:
                await scheduler.run_forever()
        finally:
            rt.repo.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Threads demand monitor")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--fixtures", help="JSONL с публикациями для локального прогона")
    parser.add_argument("--db", help="путь к БД (по умолчанию из конфига)")
    parser.add_argument("--report", action="store_true", help="напечатать ежедневный отчёт")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    try:
        cfg = load_threads_config(Path(args.config), root=PROJECT_ROOT)
    except ThreadsConfigError as exc:
        print(f"Ошибка конфигурации Threads: {exc}", file=sys.stderr)
        sys.exit(1)
    setup_logging("INFO")
    db_path = Path(args.db) if args.db else None
    if args.fixtures:
        print(asyncio.run(run_fixtures(cfg, Path(args.fixtures), db_path=db_path)))
        return
    if args.report:
        rt = Runtime(cfg, db_path=db_path)
        today = today_local(rt.repo)
        for d in cfg.enabled_directions():
            period = resolve_period("yesterday", today)
            print(format_daily_report(d.title, summarize(rt.repo, d.id, period), summarize(rt.repo, d.id, period.previous())))
        rt.repo.close()
        return
    try:
        asyncio.run(run_forever(cfg, once=args.once))
    except KeyboardInterrupt:
        print("\nОстановлено.")


if __name__ == "__main__":
    main()
