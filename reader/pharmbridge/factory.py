"""Сборка «ФармМост» для админ-бота и клиентского бота.

build_panel() открывает БД «ФармМост» и, если настроен мониторинг Threads,
его БД и словарь — для источника «Threads API» в сводке. Ошибка в части
Threads не мешает разделу: источник просто «не подключён».
"""

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from reader.pharmbridge import analytics as an
from reader.pharmbridge.admin_panel import PharmBridgePanel
from reader.pharmbridge.config import PharmBridgeConfig
from reader.pharmbridge.storage import PharmBridgeStore
from reader.pharmbridge.survey import PharmBridgeSurvey

logger = logging.getLogger(__name__)


def open_store(cfg: PharmBridgeConfig) -> PharmBridgeStore:
    return PharmBridgeStore(cfg.resolve(cfg.db_file), timezone_name=cfg.timezone)


def build_survey(cfg: PharmBridgeConfig, store: PharmBridgeStore, *, clock=None) -> PharmBridgeSurvey:
    kwargs = {"clock": clock} if clock is not None else {}
    return PharmBridgeSurvey(
        store, retention_days=cfg.retention_days, is_test=cfg.test_mode, drugs=cfg.drugs,
        consent_version=cfg.consent_version, max_surveys_per_day=cfg.max_surveys_per_chat_per_day,
        max_contacts_per_day=cfg.max_contacts_per_chat_per_day, **kwargs,
    )


def build_threads_source(cfg: PharmBridgeConfig, *, clock: Callable[[], datetime], threads_cfg=None):
    """(ThreadsSource, closables, {slug: имя}). threads_cfg — уже загруженная
    конфигурация Threads (тесты, демо); иначе — из cfg.threads_config_file."""
    try:
        from reader.threads_monitor.config import load_threads_config
        from reader.threads_monitor.factory import build_lexicon
        from reader.threads_monitor.panel import ThreadsPanelService
        from reader.threads_monitor.storage import ThreadsRepository
        if threads_cfg is None:
            if cfg.threads_config_file is None:
                return an.ThreadsSource(), [], {}
            path = cfg.resolve(cfg.threads_config_file)
            if not Path(path).exists():
                return an.ThreadsSource(), [], {}
            threads_cfg = load_threads_config(path, root=cfg.root)
        direction = threads_cfg.direction(cfg.threads_direction)
        if direction is None:
            return an.ThreadsSource(), [], {}
        lexicon = build_lexicon(threads_cfg, direction)
        repo = ThreadsRepository(threads_cfg.resolve(threads_cfg.storage.db_file), timezone_name=threads_cfg.timezone)
        panel = ThreadsPanelService(threads_cfg, repo, clock=clock)
    except Exception as exc:  # noqa: BLE001 — раздел работает и без Threads
        logger.warning("ФармМост: источник Threads не подключён (%s)", type(exc).__name__)
        return an.ThreadsSource(), [], {}
    names = {p.slug: p.canonical for p in lexicon.products if p.slug}
    source = an.ThreadsSource(panel, repo, direction=direction.id, slug_of=lexicon.slug)
    return source, [repo], names


def build_panel(cfg: PharmBridgeConfig, *, store: PharmBridgeStore | None = None,
                clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), threads_cfg=None,
                client_bot_running: bool | None = None):
    """(PharmBridgePanel, closables)."""
    own_store = store is None
    store = store or open_store(cfg)
    threads, closables, names = build_threads_source(cfg, clock=clock, threads_cfg=threads_cfg)
    mode = "🧪 тестовый режим" if cfg.test_mode else "боевой режим"
    survey = an.SurveySource(store, status=lambda: mode, include_test=cfg.test_mode)
    analytics = an.DemandAnalytics(survey, an.ManualSource(store, include_test=cfg.test_mode), threads,
                                   tz=store.tz, clock=clock)
    panel = PharmBridgePanel(cfg, store, analytics, clock=clock, drug_names=names,
                             client_bot_running=client_bot_running)
    return panel, closables + ([store] if own_store else [])
