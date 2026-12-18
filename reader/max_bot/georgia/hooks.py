"""Подписки MAX в общих механизмах @GEShtrafbot (передаются в
SubscriptionService и PayableAmountService как external_subscribers):

- ⛔ менеджера по задаче выключает и MAX-подписки этой задачи (stop_reason
  'manager'), ▶️ — возвращает ровно их, если клиент их с тех пор не трогал;
  уже известные штрафы номера для них — история;
- подтверждение ⛔ считает и действующие MAX-подписки;
- автоматические проверки суммы (Georgian Card) считают клиентской связью
  только действующую MAX-подписку ДОСТУПНОГО получателя (MAX не на паузе,
  пользователь не заблокировал бота и не исключён из списка допуска) и только
  пока доставка MAX жива (heartbeat фоновой доставки): иначе увеличение
  некому сообщить. Номер, который держится только MAX-подписками и у
  которого нет ни одной такой, в автоматические проверки не берётся — как
  номер со всеми выключенными Telegram-подписками. Лишних сессий Georgian
  Card из-за недоступных MAX-пользователей нет.

Подключается только когда MAX Грузии действительно запустится
(embedded_max_bot_config: MAX_GE_ENABLED=on и настройки без ошибок); сборка
хуков сама по себе Telegram-бот не останавливает (ошибка — лог и None).
Ошибки при вызовах ловит вызывающий код (Telegram продолжает работу).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

from reader.max_bot.georgia.repository import MaxGeorgiaRepository
from reader.max_bot.settings import MaxBotConfig, MaxConfigError, enabled_env_name, load_max_bot_config
from reader.max_bot.storage import MaxBotStorage

try:
    from reader.max_bot.runtime import embedded_max_bot_config
except ImportError:  # ядро MAX до 38dd1b6 — то же решение без строк лога
    from reader.max_bot.runtime import _config_problem

    def embedded_max_bot_config(bot: str, env: Mapping[str, str], *, log: bool = True) -> MaxBotConfig | None:
        if (env.get(enabled_env_name(bot)) or "").strip().lower() != "on":
            return None
        try:
            config = load_max_bot_config(bot, env)
        except MaxConfigError:
            return None
        return config if _config_problem(config) is None else None

logger = logging.getLogger(__name__)

# Доставка MAX отмечается каждый тик (30 с); дольше — MAX-часть не работает
# (перезапуск после ошибки, нет связи с MAX).
NOTIFIER_ALIVE_SECONDS = 300.0


def max_recipient_available(storage: MaxBotStorage, max_user_id: int, *, public_access: bool) -> bool:
    """Получатель, которому MAX-бот сейчас вообще пишет: не заблокировал бота
    и (закрытое тестирование) есть в списке допуска. Паузу проверяет
    вызывающий код один раз на проход."""
    if not public_access and not storage.is_allowed(max_user_id):
        return False
    user = storage.get_user(max_user_id)
    return user is None or user.blocked_at is None


class MaxGeorgiaSubscriberHooks:
    def __init__(
        self, repository: MaxGeorgiaRepository, storage: MaxBotStorage, *, public_access: bool,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._repository = repository
        self._storage = storage
        self._public_access = public_access
        self._clock = clock
        self._alive_at: float | None = None

    def close(self) -> None:
        self._repository.close()
        self._storage.close()

    # ---- жива ли доставка MAX (см. embedded.run_delivery_loop) ----

    def mark_alive(self) -> None:
        self._alive_at = self._clock()

    def notifier_alive(self) -> bool:
        return self._alive_at is not None and self._clock() - self._alive_at <= NOTIFIER_ALIVE_SECONDS

    def _available(self, max_user_id: int) -> bool:
        return max_recipient_available(self._storage, max_user_id, public_access=self._public_access)

    # ---- SubscriptionService (ExternalSubscribers) ----

    def count_active_for_task(self, task_id: int) -> int:
        return self._repository.count_active_for_task(task_id)

    def stop_for_task_by_manager(self, task_id: int, *, stopped_by: int | None) -> int:
        stopped = self._repository.stop_for_task_by_manager(task_id)
        if stopped:
            logger.info("MAX GE: ⛔ менеджера task=%d — выключено MAX-подписок: %d", task_id, stopped)
        return stopped

    def restore_after_manager_resume(self, task_id: int, *, now: datetime) -> int:
        restored = self._repository.restore_after_manager_resume(task_id, now=now)
        if restored:
            logger.info("MAX GE: ▶️ менеджера task=%d — возвращено MAX-подписок: %d", task_id, restored)
        return restored

    # ---- PayableAmountService ----

    def client_car_numbers(self, car_numbers: list[str]) -> set[str]:
        if not car_numbers or not self.notifier_alive() or self._storage.is_paused():
            return set()
        return {
            car_number for car_number, max_user_id in self._repository.active_subscribers_by_car(car_numbers)
            if self._available(max_user_id)
        }

    def stopped_only_car_numbers(self) -> set[str]:
        rows = self._repository.max_only_subscriptions()
        if not rows:
            return set()
        usable = self.notifier_alive() and not self._storage.is_paused()
        cars: dict[str, bool] = {}
        for car_number, max_user_id, status in rows:
            reachable = usable and status == "active" and self._available(max_user_id)
            cars[car_number] = cars.get(car_number, False) or reachable
        return {car_number for car_number, reachable in cars.items() if not reachable}


def build_max_georgia_hooks(env: Mapping[str, str], db_path: Path | str) -> MaxGeorgiaSubscriberHooks | None:
    """None — MAX Грузии не запустится (выключен или настроен с ошибкой) или
    хуки не собрались: в общие сервисы ничего не передаётся, Telegram-бот
    работает как без MAX."""
    try:
        config = embedded_max_bot_config("ge", env, log=False)
        if config is None:
            return None
        storage = MaxBotStorage(db_path, bot="ge")
        try:
            repository = MaxGeorgiaRepository(db_path)
        except Exception:
            storage.close()
            raise
        return MaxGeorgiaSubscriberHooks(repository, storage, public_access=config.public_access)
    except Exception:
        logger.exception("MAX GE: хуки подписок не собраны — Telegram-бот работает без учёта MAX")
        return None
