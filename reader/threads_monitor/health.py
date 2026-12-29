"""Контроль работоспособности Threads-монитора и очереди операторов.

Проверки (без секретов: токен — только срок):
- источник: сбор не остановлен (токен недействителен / нет разрешения),
  нет длительной паузы 429, последний успешный запрос к API не старше
  stale_minutes, доля ошибок за час;
- токен: настроен, не истёк, срок не меньше warn_when_days_left;
- права: публичный поиск подтверждён или только свои публикации (это
  состояние источника, а не авария — уровень «info»);
- очередь (если включена): диспетчер админ-бота жив (heartbeat не старше
  dispatcher_stale_minutes), нет карточек, ждущих оператора дольше порога,
  задержка обнаружения (публикация → карточка) за сутки в норме;
  при delivery: user_account — ещё и лента уведомлений пользовательского
  аккаунта ai-lead-radar (процесс reader/main.py) жива и отправляет.

ThreadsHealthJob раз в 5 минут сообщает администраторам о смене состояния
(авария → восстановление) — один раз на состояние. CLI для внешнего
контроля: python -m reader.threads_monitor.health [--json] — код выхода 0 /
1 (предупреждение) / 2 (авария)."""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reader.jobs.base import Job
from reader.threads_monitor import coverage as cov
from reader.threads_monitor.config import DELIVERY_USER_ACCOUNT, ThreadsMonitorConfig
from reader.threads_monitor.notifier import Notifier, notify_all
from reader.threads_monitor.planner import STATE_PAUSED_UNTIL
from reader.threads_monitor.storage import ThreadsRepository, format_time, parse_time
from reader.threads_monitor.token_store import TokenStore

OK, INFO, WARN, CRITICAL = "ok", "info", "warn", "critical"
_RANK = {OK: 0, INFO: 0, WARN: 1, CRITICAL: 2}
STATE_HEALTH = "health_alerted_state"
STATE_HEALTH_AT = "health_checked_at"
STATE_HEALTH_EXTERNAL = "health_external_alerted_state"
MONITOR_STALE_MINUTES = 15


@dataclass(frozen=True)
class HealthLimits:
    stale_minutes: int = 45              # без успешных запросов к API
    error_share: float = 0.5             # доля неудачных запросов за час
    dispatcher_stale_minutes: int = 5    # heartbeat диспетчера карточек
    feed_stale_minutes: int = 10         # лента уведомлений аккаунта ai-lead-radar
    detect_p90_minutes: int = 90         # задержка обнаружения, 90-й процентиль за сутки
    backlog_minutes: int = 60            # свободная карточка ждёт оператора


@dataclass(frozen=True)
class Check:
    key: str
    level: str
    text: str


def _queue_store(repo: ThreadsRepository):
    from reader.threads_monitor.operator_queue import OperatorQueueStore
    return OperatorQueueStore(repo.conn)


def _meta_int(store, key: str) -> int:
    raw = store.meta(key) or "0"
    return int(raw) if raw.isdigit() else 0


def _feed_checks(store, q, now: datetime, limits: HealthLimits) -> list[Check]:
    """Лента уведомлений (lead_feed.py) пишет время и состояние каждой
    проверки; диспетчер админ-бота — свой режим доставки."""
    from reader.threads_monitor import lead_feed as lf
    checks: list[Check] = []
    prefix = "уведомления Threads не отправляются: "
    # Порог — не меньше трёх интервалов опроса (poll_seconds до 600 с).
    stale_minutes = max(limits.feed_stale_minutes, -(-3 * q.poll_seconds // 60))
    try:
        at = lf.oq._parse(store.meta(lf.META_FEED_AT))
    except ValueError:
        at = None
    state = store.meta(lf.META_FEED_STATE) or lf.STATE_OK
    if at is None:
        checks.append(Check("feed", CRITICAL, prefix + "лента аккаунта ai-lead-radar не запускалась"))
    elif now - at > timedelta(minutes=stale_minutes):
        minutes = int((now - at).total_seconds() // 60)
        checks.append(Check("feed", CRITICAL, prefix + f"лента аккаунта ai-lead-radar молчит {minutes} мин"))
    elif state == lf.STATE_OK:
        checks.append(Check("feed", OK, "уведомления Threads отправляются (аккаунт ai-lead-radar)"))
    else:
        level = WARN if state == lf.STATE_PAUSED else CRITICAL
        checks.append(Check("feed", level, prefix + lf.STATE_LABELS.get(state, state)))
    failing = _meta_int(store, lf.META_FEED_FAILING)
    if failing:
        checks.append(Check("feed_recipients", WARN,
                            f"уведомления Threads не доходят до части получателей ({failing}) — 3 попытки подряд"))
    without_role = _meta_int(store, lf.META_FEED_WITHOUT_ROLE)
    if without_role:
        checks.append(Check("feed_roles", WARN,
                            f"получателей LEAD_FORWARD_TO без роли в направлении: {without_role} — им "
                            "уведомления Threads не приходят (сверьте id в operator_queue.operators)"))
    published = store.meta(lf.META_BOT_USERNAME)
    if q.deep_link_bot and published and q.deep_link_bot.lower() != published.lower():
        checks.append(Check("feed_bot", WARN,
                            f"ссылки ведут на @{q.deep_link_bot}, а админ-бот очереди — @{published} "
                            "(operator_queue.deep_link_bot)"))
    return checks


def evaluate(cfg: ThreadsMonitorConfig, repo: ThreadsRepository, tokens: TokenStore, now: datetime,
             limits: HealthLimits = HealthLimits(), *, external: bool = False) -> list[Check]:
    """external — проверка снаружи процесса монитора (таймер systemd): ещё
    и жив ли сам монитор (его самопроверка пишет health_checked_at)."""
    checks: list[Check] = []
    demo = cov.is_demo(repo)
    if external:
        raw = repo.get_state(STATE_HEALTH_AT)
        beat = parse_time(raw) if raw else None
        if beat is None:
            checks.append(Check("monitor", CRITICAL, "процесс монитора не запускался (нет самопроверки)"))
        elif now - beat > timedelta(minutes=MONITOR_STALE_MINUTES):
            minutes = int((now - beat).total_seconds() // 60)
            checks.append(Check("monitor", CRITICAL, f"процесс монитора не работает: самопроверка {minutes} мин назад"))
        else:
            checks.append(Check("monitor", OK, "процесс монитора работает"))
    # ---- источник ----
    stop = repo.get_state("collector_stop_reason")
    if stop:
        checks.append(Check("collector", CRITICAL, f"сбор остановлен ({stop}) — нужна повторная авторизация"))
    else:
        paused = repo.get_state(STATE_PAUSED_UNTIL)
        paused_until = parse_time(paused) if paused else None
        last = cov.last_success(repo)
        if paused_until is not None and paused_until > now:
            checks.append(Check("collector", WARN, f"пауза из-за лимита API до {format_time(paused_until)} UTC"))
        elif demo:
            checks.append(Check("collector", INFO, "демо-режим: реальный сбор не выполняется"))
        elif last is None:
            checks.append(Check("collector", WARN, "успешных запросов к Threads API ещё не было"))
        elif now - last > timedelta(minutes=limits.stale_minutes):
            minutes = int((now - last).total_seconds() // 60)
            checks.append(Check("collector", CRITICAL, f"нет успешных запросов к API {minutes} мин"))
        else:
            checks.append(Check("collector", OK, "сбор работает"))
        hour = repo.conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN status < 200 OR status >= 300 THEN 1 ELSE 0 END) "
            "FROM thr_api_calls WHERE at >= ?", (format_time(now - timedelta(hours=1)),),
        ).fetchone()
        total, failed = int(hour[0] or 0), int(hour[1] or 0)
        if total >= 4 and failed / total >= limits.error_share:
            checks.append(Check("api_errors", WARN, f"ошибок API за час: {failed} из {total}"))
    # ---- токен ----
    record = tokens.load(now, bootstrap=False)
    if demo:
        pass
    elif record is None:
        checks.append(Check("token", CRITICAL, "токен Threads не настроен"))
    elif record.expired(now):
        checks.append(Check("token", CRITICAL, "токен Threads истёк"))
    elif record.days_left(now) <= cfg.api.token.warn_when_days_left:
        checks.append(Check("token", WARN, f"токен истекает через {record.days_left(now):.1f} дн."))
    else:
        checks.append(Check("token", OK, f"токен действует ещё {record.days_left(now):.0f} дн."))
    # ---- права ----
    rights = cov.rights(repo, now)
    checks.append(Check("rights", INFO, cov.RIGHTS_LABELS.get(rights, rights)))
    # ---- очередь операторов ----
    q = cfg.operator_queue
    if q.enabled:
        store = _queue_store(repo)
        feed_mode = q.delivery == DELIVERY_USER_ACCOUNT
        from reader.threads_monitor.operator_queue import META_DISPATCHER_DELIVERY
        running = store.meta(META_DISPATCHER_DELIVERY)
        if running and running != q.delivery:
            checks.append(Check("delivery", CRITICAL,
                                f"админ-бот работает в режиме доставки «{running}», а в конфигурации — "
                                f"«{q.delivery}»: перезапустите админ-бот и ai-lead-radar"))
        beat = store.heartbeat_at()
        if beat is None or now - beat > timedelta(minutes=limits.dispatcher_stale_minutes):
            ago = "не запускался" if beat is None else f"молчит {int((now - beat).total_seconds() // 60)} мин"
            what = "не обрабатывает карточки" if feed_mode else "не доставляет карточки"
            checks.append(Check("dispatcher", CRITICAL, f"админ-бот {what} (диспетчер {ago})"))
        else:
            checks.append(Check("dispatcher", OK, "карточки обрабатываются" if feed_mode else "карточки доставляются"))
        if feed_mode:
            checks.extend(_feed_checks(store, q, now, limits))
        stale = store.stale_count(now, timedelta(minutes=limits.backlog_minutes))
        if stale:
            checks.append(Check("backlog", WARN, f"ждут оператора дольше {limits.backlog_minutes} мин: {stale}"))
        stats = store.stats(now - timedelta(hours=24), now + timedelta(seconds=1), q.operators)
        if stats.detect_minutes_p90 is not None and stats.detect_minutes_p90 > limits.detect_p90_minutes:
            checks.append(Check("latency", WARN, f"задержка обнаружения 90% — {stats.detect_minutes_p90:g} мин "
                                                 f"(порог {limits.detect_p90_minutes})"))
    return checks


def overall(checks: list[Check]) -> str:
    worst = max((_RANK[c.level] for c in checks), default=0)
    return {0: OK, 1: WARN, 2: CRITICAL}[worst]


def format_alert(checks: list[Check]) -> str:
    bad = [c for c in checks if c.level in (WARN, CRITICAL)]
    if not bad:
        return "✅ Threads / очередь операторов: всё в норме."
    lines = ["⛔ Threads / очередь операторов — нужна проверка:" if overall(checks) == CRITICAL
             else "⚠️ Threads / очередь операторов — предупреждение:"]
    lines += [f"• {'⛔' if c.level == CRITICAL else '⚠️'} {c.text}" for c in bad]
    return "\n".join(lines)


def problem_key(checks: list[Check]) -> str:
    return ",".join(sorted(f"{c.key}:{c.level}" for c in checks if c.level in (WARN, CRITICAL))) or OK


async def notify_change(repo: ThreadsRepository, notifier: Notifier, recipients: tuple[int, ...],
                        checks: list[Check], *, state_key: str) -> bool:
    """Сообщить получателям, если набор проблем изменился (и о восстановлении).

    Состояние запоминается, только если сообщение дошло хотя бы до одного
    получателя: при сбое сети / Telegram попытка повторится в следующий раз."""
    key = problem_key(checks)
    previous = repo.get_state(state_key)
    if previous == key or (previous is None and key == OK):
        return False
    delivered = await notify_all(notifier, recipients, format_alert(checks))
    if recipients and delivered == 0:
        return False
    repo.set_state(state_key, key)
    return True


class ThreadsHealthJob(Job):
    """Раз в interval: проверки → сообщение администраторам при смене
    набора проблем (и одно сообщение о восстановлении)."""

    name = "threads_health"

    def __init__(self, cfg: ThreadsMonitorConfig, repo: ThreadsRepository, tokens: TokenStore, notifier: Notifier,
                 *, interval: timedelta = timedelta(minutes=5), limits: HealthLimits = HealthLimits(),
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._cfg = cfg
        self._repo = repo
        self._tokens = tokens
        self._notifier = notifier
        self._interval = interval
        self._limits = limits
        self._clock = clock
        self._recipients = tuple(sorted({r for d in cfg.enabled_directions() for r in d.alert_recipients}))
        self.last_checks: list[Check] = []

    async def should_run(self, now: datetime) -> bool:
        raw = self._repo.get_state(STATE_HEALTH_AT)
        return raw is None or now - parse_time(raw) >= self._interval

    async def run(self) -> None:
        now = self._clock()
        self._repo.set_state(STATE_HEALTH_AT, format_time(now))
        checks = evaluate(self._cfg, self._repo, self._tokens, now, self._limits)
        self.last_checks = checks
        await notify_change(self._repo, self._notifier, self._recipients, checks, state_key=STATE_HEALTH)


def main(argv: list[str] | None = None) -> int:
    from reader.threads_monitor.config import load_threads_config
    parser = argparse.ArgumentParser(description="Состояние Threads-монитора и очереди операторов")
    parser.add_argument("--config", default="config/threads_directions.yaml")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--external", action="store_true",
                        help="запуск снаружи монитора (таймер): проверить и сам процесс монитора")
    parser.add_argument("--notify", action="store_true",
                        help="при смене состояния написать администраторам (бот из notifications.bot_token_env_var)")
    parser.add_argument("--exit-zero", action="store_true",
                        help="код 0 при любом результате проверки (для таймера: сбой самой проверки — код 1)")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent.parent
    cfg = load_threads_config(root / args.config, root=root)
    repo = ThreadsRepository(cfg.resolve(cfg.storage.db_file), timezone_name=cfg.timezone)
    try:
        tokens = TokenStore(cfg.resolve(cfg.api.token.file), env_var=cfg.api.token.env_var,
                            expires_env_var=cfg.api.token.expires_at_env_var)
        checks = evaluate(cfg, repo, tokens, datetime.now(timezone.utc), external=args.external)
        if args.notify:
            import asyncio
            # Снаружи сообщаем только о том, чего не видит самопроверка
            # монитора (жив ли сам процесс), иначе каждое сообщение пришло бы дважды.
            to_send = [c for c in checks if c.key == "monitor"] if args.external else checks
            asyncio.run(_notify(cfg, repo, to_send))
    finally:
        repo.close()
    level = overall(checks)
    if args.json:
        print(json.dumps({"status": level, "checks": [asdict(c) for c in checks]}, ensure_ascii=False))
    else:
        print(f"Состояние: {level}")
        for c in checks:
            print(f"[{c.level}] {c.key}: {c.text}")
    return 0 if args.exit_zero else _RANK[level]


async def _notify(cfg: ThreadsMonitorConfig, repo: ThreadsRepository, checks: list[Check]) -> None:
    import os

    import httpx
    from dotenv import load_dotenv

    from reader.threads_monitor.notifier import BotApiNotifier, LogNotifier
    load_dotenv(cfg.root / ".env")
    recipients = tuple(sorted({r for d in cfg.enabled_directions() for r in d.alert_recipients}))
    token = os.getenv(cfg.notifications.bot_token_env_var)
    use_bot = cfg.notifications.transport == "bot_api" and token
    async with httpx.AsyncClient(timeout=20) as http:
        notifier = (BotApiNotifier(http, token, cfg.notifications.allowed_recipient_ids) if use_bot
                    else LogNotifier())
        await notify_change(repo, notifier, recipients, checks, state_key=STATE_HEALTH_EXTERNAL)


if __name__ == "__main__":
    sys.exit(main())
