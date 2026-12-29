"""Контроль работоспособности: источник, токен, диспетчер карточек, зависшая
очередь, задержка обнаружения; уведомление администраторам один раз на
состояние и сообщение о восстановлении. Без сети, БД — временные."""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from reader.threads_monitor import coverage as cov
from reader.threads_monitor import health
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor.config import load_threads_config
from reader.threads_monitor.notifier import LogNotifier
from reader.threads_monitor.planner import STATE_PAUSED_UNTIL
from reader.threads_monitor.storage import ThreadsRepository, format_time
from reader.threads_monitor.token_store import TokenRecord, TokenStore

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
ADMINS = [685137235, 7603387662]


class _Env:
    def __init__(self, tmp_path, *, queue=False, delivery="bot"):
        cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
        token_cfg = replace(cfg.api.token, file=tmp_path / "token.json", env_var="THREADS_TEST_UNSET")
        self.cfg = replace(cfg, api=replace(cfg.api, token=token_cfg),
                           operator_queue=replace(cfg.operator_queue, enabled=queue, delivery=delivery))
        self.repo = ThreadsRepository(tmp_path / "threads.db")
        self.tokens = TokenStore(tmp_path / "token.json")
        self.store = oq.OperatorQueueStore(self.repo.conn, demo=True)

    def healthy_source(self, now=NOW):
        self.tokens.save(TokenRecord("TOKEN-1234567890abcdef", now - timedelta(days=1), now + timedelta(days=50)))
        self.repo.set_state(cov.STATE_LAST_SUCCESS, format_time(now - timedelta(minutes=3)))

    def checks(self, now=NOW):
        return {c.key: c for c in health.evaluate(self.cfg, self.repo, self.tokens, now)}


@pytest.fixture
def env(tmp_path):
    e = _Env(tmp_path)
    yield e
    e.repo.close()


@pytest.fixture
def qenv(tmp_path):
    e = _Env(tmp_path, queue=True)
    yield e
    e.repo.close()


def test_healthy_source_is_ok_and_shows_rights_as_info(env):
    env.healthy_source()
    checks = env.checks()
    assert checks["collector"].level == health.OK and checks["token"].level == health.OK
    assert checks["rights"].level == health.INFO
    assert health.overall(list(checks.values())) == health.OK
    assert "TOKEN-123" not in repr(checks)


def test_missing_or_expired_token_is_critical(env):
    assert env.checks()["token"].level == health.CRITICAL
    env.tokens.save(TokenRecord("TOKEN-1234567890abcdef", NOW - timedelta(days=60), NOW - timedelta(minutes=1)))
    assert "истёк" in env.checks()["token"].text
    env.tokens.save(TokenRecord("TOKEN-1234567890abcdef", NOW - timedelta(days=55), NOW + timedelta(days=3)))
    assert env.checks()["token"].level == health.WARN


def test_source_stale_paused_or_stopped(env):
    env.healthy_source()
    later = NOW + timedelta(minutes=60)
    assert env.checks(later)["collector"].level == health.CRITICAL
    env.repo.set_state(STATE_PAUSED_UNTIL, format_time(later + timedelta(minutes=10)))
    assert env.checks(later)["collector"].level == health.WARN
    env.repo.set_state("collector_stop_reason", "token_invalid")
    assert env.checks(later)["collector"].level == health.CRITICAL


def test_api_error_share(env):
    env.healthy_source()
    for i in range(5):
        env.repo.log_api_call(NOW - timedelta(minutes=i), "q", 500 if i < 3 else 200, 0)
    assert env.checks()["api_errors"].level == health.WARN


def test_dispatcher_heartbeat_backlog_and_latency(qenv):
    qenv.healthy_source()
    checks = qenv.checks()
    assert checks["dispatcher"].level == health.CRITICAL and "не запускался" in checks["dispatcher"].text
    qenv.store.heartbeat(NOW - timedelta(minutes=1))
    assert qenv.checks()["dispatcher"].level == health.OK
    assert qenv.checks(NOW + timedelta(minutes=10))["dispatcher"].level == health.CRITICAL
    # карточка ждёт оператора больше часа; публикация найдена через 2 ч после выхода
    qenv.store.enqueue(direction="medicine_tbilisi", post_fp="a" * 64, category="PURCHASE_REQUEST",
                       geo="TBILISI_CONFIRMED", posted_at=NOW - timedelta(hours=4), now=NOW - timedelta(hours=2),
                       permalink="https://threads.demo.invalid/post/DEMO-0001")
    checks = qenv.checks()
    assert checks["backlog"].level == health.WARN
    assert checks["latency"].level == health.WARN and "120" in checks["latency"].text


async def test_job_alerts_admins_once_per_state_and_on_recovery(env):
    notifier = LogNotifier()
    clock = {"now": NOW}
    job = health.ThreadsHealthJob(env.cfg, env.repo, env.tokens, notifier, clock=lambda: clock["now"])
    env.healthy_source()
    await job.run()
    assert notifier.sent == []  # первое состояние — норма, сообщать не о чем
    clock["now"] = NOW + timedelta(minutes=60)
    await job.run()
    assert sorted(r for r, _ in notifier.sent) == ADMINS
    assert "нет успешных запросов к API 63 мин" in notifier.sent[0][1]
    await job.run()
    assert len(notifier.sent) == 2  # то же состояние — без повторов
    env.healthy_source(clock["now"])
    await job.run()
    assert notifier.sent[-1][1].startswith("✅") and len(notifier.sent) == 4
    assert not await job.should_run(clock["now"] + timedelta(minutes=1))
    assert await job.should_run(clock["now"] + timedelta(minutes=5))


async def test_dispatcher_writes_heartbeat(qenv):
    async def send(*_a):
        return 1

    async def edit(*_a):
        return None

    dispatcher = oq.OperatorQueueDispatcher(qenv.store, qenv.cfg.operator_queue, send, edit, clock=lambda: NOW)
    await dispatcher.check_once()
    assert qenv.store.heartbeat_at() == NOW


def test_alert_text_lists_only_problems():
    checks = [health.Check("token", health.OK, "ok"), health.Check("dispatcher", health.CRITICAL, "молчит"),
              health.Check("backlog", health.WARN, "ждут 2")]
    text = health.format_alert(checks)
    assert text.startswith("⛔") and "• ⛔ молчит" in text and "• ⚠️ ждут 2" in text and "ok" not in text


async def test_external_check_detects_dead_monitor_and_alerts_once(env):
    """Внешний таймер: монитор не запускался / завис → critical; своё
    состояние уведомлений, не мешает самопроверке монитора."""
    env.healthy_source()
    ext = {c.key: c for c in health.evaluate(env.cfg, env.repo, env.tokens, NOW, external=True)}
    assert ext["monitor"].level == health.CRITICAL and "не запускался" in ext["monitor"].text
    assert "monitor" not in env.checks()  # самопроверка внутри процесса — без этой строки

    env.repo.set_state(health.STATE_HEALTH_AT, format_time(NOW - timedelta(minutes=4)))
    ext = {c.key: c for c in health.evaluate(env.cfg, env.repo, env.tokens, NOW, external=True)}
    assert ext["monitor"].level == health.OK

    notifier = LogNotifier()
    later = NOW + timedelta(minutes=40)
    env.repo.set_state(cov.STATE_LAST_SUCCESS, format_time(later - timedelta(minutes=3)))
    checks = health.evaluate(env.cfg, env.repo, env.tokens, later, external=True)
    assert any(c.key == "monitor" and "44 мин" in c.text for c in checks)
    recipients = tuple(ADMINS)
    assert await health.notify_change(env.repo, notifier, recipients, checks, state_key=health.STATE_HEALTH_EXTERNAL)
    assert not await health.notify_change(env.repo, notifier, recipients, checks, state_key=health.STATE_HEALTH_EXTERNAL)
    assert sorted(r for r, _ in notifier.sent) == ADMINS and "процесс монитора не работает" in notifier.sent[0][1]
    assert env.repo.get_state(health.STATE_HEALTH) is None  # состояние самопроверки не тронуто


def test_cli_external_exit_code(env, tmp_path, monkeypatch, capsys):
    """CLI без --notify ничего не отправляет; код возврата = худший уровень."""
    monkeypatch.setattr(health, "evaluate", lambda *a, **k: [health.Check("monitor", health.CRITICAL, "x")])
    monkeypatch.setattr("reader.threads_monitor.config.load_threads_config", lambda *a, **k: env.cfg)
    monkeypatch.setattr(health, "ThreadsRepository", lambda *a, **k: _KeepOpen(env.repo))  # не рабочая БД
    assert health.main(["--external", "--json"]) == 2
    assert '"monitor"' in capsys.readouterr().out


class _KeepOpen:
    def __init__(self, repo):
        self._repo = repo

    def __getattr__(self, name):
        return getattr(self._repo, name)

    def close(self):
        pass


class _FailingNotifier:
    def __init__(self):
        self.calls = 0

    async def send(self, recipient_id, text):
        self.calls += 1
        return False


async def test_failed_alert_is_retried_next_time(env):
    """Сообщение не дошло ни до кого — состояние не запоминается, следующая
    проверка пробует снова."""
    checks = [health.Check("monitor", health.CRITICAL, "процесс монитора не работает")]
    failing = _FailingNotifier()
    assert not await health.notify_change(env.repo, failing, tuple(ADMINS), checks, state_key=health.STATE_HEALTH_EXTERNAL)
    assert env.repo.get_state(health.STATE_HEALTH_EXTERNAL) is None and failing.calls == 2
    ok = LogNotifier()
    assert await health.notify_change(env.repo, ok, tuple(ADMINS), checks, state_key=health.STATE_HEALTH_EXTERNAL)


def test_cli_external_notify_sends_only_monitor_and_exit_zero(env, monkeypatch, capsys):
    sent = {}

    async def fake_notify(cfg, repo, checks):
        sent["keys"] = [c.key for c in checks]

    monkeypatch.setattr(health, "evaluate", lambda *a, **k: [
        health.Check("monitor", health.CRITICAL, "x"), health.Check("token", health.WARN, "y")])
    monkeypatch.setattr(health, "_notify", fake_notify)
    monkeypatch.setattr("reader.threads_monitor.config.load_threads_config", lambda *a, **k: env.cfg)
    monkeypatch.setattr(health, "ThreadsRepository", lambda *a, **k: _KeepOpen(env.repo))  # не рабочая БД
    assert health.main(["--external", "--notify", "--exit-zero"]) == 0
    assert sent["keys"] == ["monitor"]  # о токене сообщает самопроверка монитора — без дублей
    capsys.readouterr()
