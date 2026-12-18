"""MAX-бот Турции внутри процесса Telegram-бота Турции (reader/turkey_bot/main.py).

    hook = create_monitoring_hook(os.environ, db_path)          # None — MAX выключен
    monitoring_service = TurkeyMonitoringService(..., max_hook=hook)
    ...
    await _run_concurrently([..., run_max_turkey(os.environ, db_path, check_service, run_repository, hook, ...)])

Всё общее с Telegram-ботом передаётся готовыми объектами: тот же
UnifiedTurkeyCheckService (ограничитель и суточный лимит GİB, выключатель
Avrasya, маршрут KGM, общая блокировка проверок) и та же история проверок.
MAX выключен (по умолчанию) — create_monitoring_hook возвращает None, а
run_max_turkey сразу завершается: Telegram-бот работает как без MAX.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

from reader.max_bot.api import MaxApi
from reader.max_bot.runtime import (
    MaxBotRuntime,
    MaxDispatcher,
    MaxNotificationSender,
    MaxResponder,
    embedded_max_bot_config,
    run_embedded_max_bot,
)
from reader.max_bot.settings import MaxBotConfig
from reader.max_bot.storage import MaxBotStorage
from reader.max_bot.turkey import keyboards as tr_keyboards
from reader.max_bot.turkey.conversation import MaxTurkeyBot
from reader.max_bot.turkey.monitoring import MaxTurkeyMonitoringHook
from reader.max_bot.turkey.repository import MaxTurkeyRepository
from reader.max_bot.turkey.service import MaxTurkeyService
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository

logger = logging.getLogger(__name__)

BOT = "tr"

# Закрытый тест: не больше стольких разных номеров под MAX-мониторингом
# (решение владельца: 2–3 новых номера). «off» — без ограничения, 0 —
# новые номера не берутся; неверное значение — значение по умолчанию.
MONITORED_PLATES_LIMIT_ENV = "MAX_TR_MONITORED_PLATES_LIMIT"
DEFAULT_MONITORED_PLATES_LIMIT = 3


def monitored_plates_limit(env: Mapping[str, str]) -> int | None:
    raw = (env.get(MONITORED_PLATES_LIMIT_ENV) or "").strip().lower()
    if not raw:
        return DEFAULT_MONITORED_PLATES_LIMIT
    if raw == "off":
        return None
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning(
            "MAX TR: %s=%r не число ≥ 0 и не off — лимит %d номеров",
            MONITORED_PLATES_LIMIT_ENV, raw, DEFAULT_MONITORED_PLATES_LIMIT,
        )
        return DEFAULT_MONITORED_PLATES_LIMIT
    return value


def create_monitoring_hook(
    env: Mapping[str, str], db_path: Path | str, run_repository: TurkeyCheckRunRepository,
) -> MaxTurkeyMonitoringHook | None:
    """Хук MAX-подписчиков для планового прохода — только при MAX_TR_ENABLED=on
    и верных настройках (те же проверки, что у run_max_turkey: MAX не
    запустится — номера MAX-подписчиков в проход не попадают). Создаётся при
    старте процесса; пока MAX-часть не работает (не запустилась,
    перезапускается), хук неактивен: номера только MAX-подписчиков не
    проверяются, результаты не копятся (см. monitoring.py)."""
    # Без строк лога: их пишет run_embedded_max_bot.
    try:
        config = embedded_max_bot_config(BOT, env, log=False)
        if config is None:
            return None
        storage = MaxBotStorage(db_path, bot=BOT)
        try:
            repository = MaxTurkeyRepository(db_path)
        except Exception:
            storage.close()
            raise
        return MaxTurkeyMonitoringHook(repository, run_repository, storage, public_access=config.public_access)
    except Exception:
        # Сбой MAX-части не мешает запуску Telegram-бота: проход — без MAX.
        logger.exception("MAX TR: хук мониторинга не создан — плановый проход без MAX")
        return None


def build_runtime_factory(
    db_path: Path | str,
    check_service: UnifiedTurkeyCheckService,
    run_repository: TurkeyCheckRunRepository,
    hook: MaxTurkeyMonitoringHook | None,
    *,
    payment_help_url: str | None,
    monitored_plates_limit: int | None = DEFAULT_MONITORED_PLATES_LIMIT,
):
    def build(config: MaxBotConfig, api: MaxApi) -> MaxBotRuntime:
        storage = MaxBotStorage(db_path, bot=BOT)
        try:
            repository = MaxTurkeyRepository(db_path)
        except Exception:
            storage.close()
            raise
        service = MaxTurkeyService(
            repository, run_repository, check_service, monitored_plates_limit=monitored_plates_limit,
        )
        logger.info(
            "MAX TR: под MAX-мониторингом не больше %s разных номеров (%s)",
            "∞" if monitored_plates_limit is None else monitored_plates_limit, MONITORED_PLATES_LIMIT_ENV,
        )
        responder = MaxResponder(api, error_keyboard=tr_keyboards.back_to_menu())
        bot = MaxTurkeyBot(service, storage, payment_help_url=payment_help_url)
        dispatcher = MaxDispatcher(storage, bot, responder, public_access=config.public_access)
        background = ()
        if hook is not None:
            sender = MaxNotificationSender(responder, storage)
            # Пока идёт рассылка, хук считает MAX работающим (см. monitoring.py).
            background = (lambda: hook.run_notifier(sender),)

        def close() -> None:
            storage.close()
            repository.close()

        return MaxBotRuntime(config, api, dispatcher, background=background, close=close)

    return build


async def run_max_turkey(
    env: Mapping[str, str],
    db_path: Path | str,
    check_service: UnifiedTurkeyCheckService,
    run_repository: TurkeyCheckRunRepository,
    hook: MaxTurkeyMonitoringHook | None,
    *,
    payment_help_url: str | None,
) -> None:
    """Никогда не бросает исключений (кроме отмены при остановке процесса).
    MAX включён и настроен, но хук мониторинга не создан (сбой при старте) —
    MAX-часть не запускается: иначе пользователь включал бы мониторинг,
    который не работает."""
    if hook is None and embedded_max_bot_config(BOT, env, log=False) is not None:
        logger.error("MAX TR не запущен: хук мониторинга не создан при старте (см. ошибку выше)")
        return
    await run_embedded_max_bot(
        BOT, env,
        build_runtime_factory(
            db_path, check_service, run_repository, hook,
            payment_help_url=payment_help_url, monitored_plates_limit=monitored_plates_limit(env),
        ),
    )
