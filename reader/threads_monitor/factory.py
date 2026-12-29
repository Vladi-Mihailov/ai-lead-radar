"""Сборка классификатора направления из конфигурации (без сети)."""

from reader.threads_monitor.classifier import AiClassifyFn, DemandClassifier
from reader.threads_monitor.config import DirectionConfig, ThreadsConfigError, ThreadsMonitorConfig
from reader.threads_monitor.geo import GeoClassifier
from reader.threads_monitor.lexicon import Lexicon, load_lexicon


def build_lexicon(cfg: ThreadsMonitorConfig, direction: DirectionConfig) -> Lexicon:
    if direction.lexicon_file is None:
        raise ThreadsConfigError(f"{direction.id}: lexicon_file не задан")
    return load_lexicon(cfg.resolve(direction.lexicon_file))


def build_classifier(
    cfg: ThreadsMonitorConfig,
    direction: DirectionConfig,
    *,
    ai_classify: AiClassifyFn | None = None,
    lexicon: Lexicon | None = None,
) -> DemandClassifier:
    lexicon = lexicon or build_lexicon(cfg, direction)
    geo = GeoClassifier.from_file(
        cfg.resolve(cfg.geo_file),
        target_place=direction.target_place,
        target_country=direction.target_country,
    )
    return DemandClassifier(
        lexicon,
        geo,
        relevance_threshold=direction.relevance_threshold,
        count_geo=direction.count_in_main_stats,
        ai_classify=ai_classify,
        ai_confidence_cutoff=cfg.ai.confidence_cutoff,
        ai_max_chars=cfg.ai.max_input_chars,
    )
