"""Этап 2: смысловая классификация неоднозначных публикаций (OpenAI).

Тот же подход, что у reader/lead_ai/service.py: Responses API + Structured
Outputs (pydantic), один ретрай на временные ошибки, исключения провайдера
не логируются текстом (могут содержать вход).

Выключено по умолчанию (ai.enabled: false): включение = платные запросы,
только после согласования. Защиты:
- на вход — только anonymize.scrub_for_ai(): без ссылок, @, телефонов,
  e-mail, имён, сведений о здоровье автора; ≤ max_input_chars;
- автор/ссылка/id публикации в запрос не передаются (их нет и в памяти);
- дневной лимит вызовов (ai.max_calls_per_day) — счётчик в БД;
- стоимость считается по usage ответа и ценам из конфига.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel

from reader.threads_monitor.classifier import AiVerdict
from reader.threads_monitor.config import AiConfig
from reader.threads_monitor.storage import ThreadsRepository

logger = logging.getLogger(__name__)

Category = Literal[
    "PURCHASE_REQUEST", "AVAILABILITY_REQUEST", "DELIVERY_REQUEST", "PRICE_REQUEST", "SELLER_AD",
    "MEDICAL_DISCUSSION", "PERSONAL_EXPERIENCE", "NEWS", "IRRELEVANT", "UNCERTAIN",
]


class AiDemandOutput(BaseModel):
    category: Category
    relevance_score: int
    products: list[str]


SYSTEM_PROMPT = (
    "Ты классифицируешь короткие публичные публикации из соцсети для обезличенной "
    "аналитики спроса на лекарства в Тбилиси. Персональные данные уже удалены.\n"
    "Определи ГЛАВНОЕ намерение автора:\n"
    "PURCHASE_REQUEST — хочет купить; AVAILABILITY_REQUEST — ищет, где есть в наличии, "
    "не может найти; DELIVERY_REQUEST — просит привезти/передать/доставить лекарства; "
    "PRICE_REQUEST — спрашивает цену; SELLER_AD — продавец или курьер ПРЕДЛАГАЕТ товар/услугу; "
    "MEDICAL_DISCUSSION — побочные эффекты, дозировки, врачи, сравнение; "
    "PERSONAL_EXPERIENCE — свой опыт применения или прошлой покупки; NEWS — новости, обзоры; "
    "IRRELEVANT — не о лекарствах; UNCERTAIN — информации недостаточно.\n"
    "Не путай обсуждение препарата с намерением его приобрести. Не придумывай намерение, "
    "которого нет в тексте. relevance_score 0–100 — уверенность, что это запрос спроса "
    "(покупка/наличие/доставка/цена). products — названия лекарств ровно так, как они "
    "написаны в тексте; не добавляй действующие вещества и аналоги, не рекомендуй замены."
)


class OpenAiDemandStage:
    def __init__(self, cfg: AiConfig, api_key: str, repository: ThreadsRepository, *, direction: str):
        from openai import AsyncOpenAI  # импорт только при включённом этапе 2

        self._client = AsyncOpenAI(api_key=api_key, timeout=cfg.timeout_seconds)
        self._cfg = cfg
        self._repo = repository
        self._direction = direction

    def _calls_today(self) -> int:
        day = self._repo.local_day(datetime.now(timezone.utc))
        return int(self._repo.counters(self._direction, day, day).get("ai_requests", 0))

    async def __call__(self, snippet: str, hints: dict) -> AiVerdict | None:
        if self._calls_today() >= self._cfg.max_calls_per_day:
            return None
        from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError, RateLimitError

        day = self._repo.local_day(datetime.now(timezone.utc))
        user = f"Публикация (обезличена):\n{snippet}\n\nПодсказка правил: {hints.get('rules_category')}"
        for attempt in (1, 2):
            try:
                self._repo.incr(day, self._direction, "ai_requests", 1)
                extra = {"reasoning": {"effort": self._cfg.reasoning_effort}} if self._cfg.reasoning_effort else {}
                response = await self._client.responses.parse(
                    model=self._cfg.model,
                    instructions=SYSTEM_PROMPT,
                    input=[{"role": "user", "content": user}],
                    text_format=AiDemandOutput,
                    **extra,
                )
                parsed = response.output_parsed
                if parsed is None:
                    return None
                usage = getattr(response, "usage", None)
                tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
                tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
                cost = (
                    tokens_in * self._cfg.price_per_1m_input_usd + tokens_out * self._cfg.price_per_1m_output_usd
                ) / 1_000_000
                self._repo.incr(day, self._direction, "ai_input_tokens", tokens_in)
                self._repo.incr(day, self._direction, "ai_output_tokens", tokens_out)
                return AiVerdict(
                    category=parsed.category,
                    relevance_score=max(0, min(100, parsed.relevance_score)),
                    products=tuple(p for p in parsed.products if p and p.strip())[:5],
                    cost_usd=cost,
                )
            except (APIConnectionError, APITimeoutError, RateLimitError) as exc:
                if attempt == 2:
                    logger.warning("threads ai: временная ошибка (%s)", type(exc).__name__)
                    return None
                await asyncio.sleep(1.0)
            except APIStatusError as exc:
                logger.warning("threads ai: status %s", exc.status_code)
                return None
            except OpenAIError as exc:
                logger.warning("threads ai: provider error (%s)", type(exc).__name__)
                return None
        return None
