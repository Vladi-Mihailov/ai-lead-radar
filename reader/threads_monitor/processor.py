"""Обработка найденных публикаций одного направления:
дедупликация → классификация → обезличенная запись.

Текст публикации существует только внутри process(): в БД уходят
категория/география/язык/препараты, в лог — только счётчики.

Дедупликация — ТОЛЬКО по публикации: HMAC-SHA256 её id с солью. Один пост,
найденный двумя поисковыми запросами (или в перекрывающихся окнах since),
— один запрос спроса. Два разных поста с одинаковым текстом — два запроса
(разные люди пишут одинаково коротко: «Где купить Оземпик в Тбилиси?»);
похожие тексты только считаются (счётчик similar_texts), не склеиваются.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from reader.threads_monitor.classifier import UNCERTAIN, DemandClassifier
from reader.threads_monitor.dedup import post_fingerprint, simhash
from reader.threads_monitor.lexicon import term_key
from reader.threads_monitor.storage import ThreadsRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ThreadsPost:
    id: str
    text: str
    timestamp: datetime
    media_type: str | None = None
    # Своя ли публикация: owner.id из ответа сравнивается в api_client с id
    # владельца токена (GET /me), сам id автора не хранится. True — своя
    # (в т.ч. свой ответ), False — подтверждённо чужая, None — неизвестно.
    is_own: bool | None = None
    # Только в режиме очереди операторов (operator_queue.enabled): ссылка
    # живёт в памяти и попадает в очередь лишь для спроса в Тбилиси.
    permalink: str | None = field(default=None, repr=False, compare=False)


@dataclass
class ProcessStats:
    received: int = 0
    duplicates: int = 0
    similar_texts: int = 0
    processed: int = 0
    demand: int = 0
    counted: int = 0
    seller_ads: int = 0
    ai_calls: int = 0
    queued: int = 0

    def merge(self, other: "ProcessStats") -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


class DirectionProcessor:
    def __init__(
        self,
        direction_id: str,
        classifier: DemandClassifier,
        repository: ThreadsRepository,
        salt: bytes,
        *,
        dedup_retention: timedelta = timedelta(days=30),
        near_duplicate_window: timedelta = timedelta(hours=72),
        near_duplicate_max_distance: int = 3,
        unknown_reveal_at: int = 3,
        queue_intake=None,
    ):
        self.direction_id = direction_id
        self._classifier = classifier
        self._repo = repository
        self._salt = salt
        self._retention = dedup_retention
        self._window = near_duplicate_window
        self._max_distance = near_duplicate_max_distance
        self._reveal_at = max(1, unknown_reveal_at)
        self._queue = queue_intake

    async def process(self, posts: list[ThreadsPost], *, query_key: str | None, now: datetime | None = None) -> ProcessStats:
        now = now or datetime.now(timezone.utc)
        stats = ProcessStats()
        today = self._repo.local_day(now)
        for post in posts:
            stats.received += 1
            if not post.text or not post.text.strip():
                continue
            fp = post_fingerprint(self._salt, post.id)
            if self._repo.is_seen_post(self.direction_id, fp):
                stats.duplicates += 1
                continue
            text_hash = simhash(post.text)
            if self._repo.has_near_duplicate(
                self.direction_id, text_hash, since=now - self._window, max_distance=self._max_distance,
            ):
                # Другой пост с похожим текстом — считается, но не склеивается.
                stats.similar_texts += 1

            result = await self._classifier.classify(post.text)
            self._repo.record_event(self.direction_id, result, posted_at=post.timestamp, query_key=query_key)
            # Отметки «увидено» — только после записи события: если запись
            # не удалась (например, БД занята), публикация придёт снова.
            self._repo.mark_seen_post(self.direction_id, fp, now + self._retention)
            self._repo.add_text_hash(self.direction_id, text_hash, now)
            stats.processed += 1
            if result.is_demand:
                stats.demand += 1
            if result.counted:
                stats.counted += 1
            if result.category == "SELLER_AD":
                stats.seller_ads += 1
            if self._queue is not None:
                # Сбой очереди операторов не должен ломать аналитику.
                try:
                    if self._queue.offer(self.direction_id, fp, post, result, now):
                        stats.queued += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("threads[%s]: очередь операторов недоступна (%s)", self.direction_id,
                                   type(exc).__name__)
            if result.stage == "ai":
                stats.ai_calls += 1
                self._repo.incr(today, self.direction_id, "ai_calls", 1)
                self._repo.incr(today, self.direction_id, "ai_cost_usd", result.ai_cost_usd)
            demand_intent = result.is_demand or (
                result.category == UNCERTAIN and any(
                    result.scores.get(c, 0) >= 3
                    for c in ("PURCHASE_REQUEST", "AVAILABILITY_REQUEST", "DELIVERY_REQUEST", "PRICE_REQUEST")
                )
            )
            if result.unknown_terms and demand_intent and result.reason is None:
                # Ключ — фонетическая основа: «Трулисити», «Trulicity», «ტრულისითი»
                # и падежные формы складываются в один кандидат.
                keyed = [(post_fingerprint(self._salt, "term:" + term_key(t)), t) for t in result.unknown_terms]
                self._repo.add_unknown_terms(
                    self.direction_id, keyed, self._repo.local_day(post.timestamp), reveal_at=self._reveal_at,
                )

        self._repo.incr(today, self.direction_id, "posts_received", stats.received)
        self._repo.incr(today, self.direction_id, "posts_processed", stats.processed)
        self._repo.incr(today, self.direction_id, "duplicates_excluded", stats.duplicates)
        if stats.similar_texts:
            self._repo.incr(today, self.direction_id, "similar_texts", stats.similar_texts)
        logger.info(
            "threads[%s]: получено %d, дубликатов %d, обработано %d, спрос %d, в статистике %d",
            self.direction_id, stats.received, stats.duplicates, stats.processed, stats.demand, stats.counted,
        )
        return stats
