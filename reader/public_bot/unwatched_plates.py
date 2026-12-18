"""Номера, за которыми больше никто активно не следит (решение владельца
18.12.2026): MAX выключен или тестировщик исключён из списка допуска — для
машины, которую мониторит только MAX, проверки police.ge не выполняются.

Номер «без наблюдателя» — у него есть задача, созданная из MAX (владелец и
чат 0), за ним не следит Telegram (FineSubscriptionRepository.
max_created_only_car_numbers: ни одной Telegram-подписки, кроме архивных;
задачи Telegram или менеджера, если есть, неактивны и без долга по снимку),
и нет MAX-подписчика, которому сейчас можно писать (MaxGeorgiaSubscriberHooks.
client_car_numbers: MAX-часть работает и не на паузе, подписчик в списке
допуска и не заблокировал бота). Есть Telegram-клиент или менеджер — номер
проверяется как раньше: правила Telegram не меняются.

Что не выполняется для такого номера: первичная проверка REDNET (pending
bootstrap) и вечерняя перепроверка. Сессий Georgian Card для него и так нет
(FineSubscriptionRepository.monitored_car_numbers). Сопоставление с лентой
REDNET остаётся — это не запрос к police.ge. Подписки, задачи, история и
состояние первичной проверки не меняются: доступ вернули — номер снова в
обеих очередях. Массовых уведомлений после возврата нет (см.
reader/max_bot/georgia/delivery.py): штрафы, совпавшие по ленте, пока
получатель был недоступен, исключены навсегда (max_recipient_unavailable),
впервые увиденные раньше 3 дней — max_stale, а первичная проверка — точка
отсчёта подписки (её штрафы — история).

Сбой чтения задач — номера не отбрасываются (проверки Telegram не страдают);
сбой MAX-части — номера только MAX считаются без наблюдателя, как при
выключенном MAX. В журнал — только количество, без номеров."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Protocol

logger = logging.getLogger(__name__)


class _SubscriptionRepositoryLike(Protocol):
    def max_created_only_car_numbers(self, car_numbers: list[str]) -> set[str]: ...


class _MaxSubscribersLike(Protocol):
    def client_car_numbers(self, car_numbers: list[str]) -> set[str]: ...


class UnwatchedMaxPlateFilter:
    def __init__(
        self, subscription_repository: _SubscriptionRepositoryLike, max_subscribers: _MaxSubscribersLike | None,
    ):
        self._subscriptions = subscription_repository
        # None — MAX Грузии выключен (или хуки не собрались).
        self._max = max_subscribers

    def unwatched(self, car_numbers: Iterable[str]) -> set[str]:
        plates = sorted(set(car_numbers))
        if not plates:
            return set()
        try:
            candidates = set(self._subscriptions.max_created_only_car_numbers(plates))
        except Exception:
            logger.exception("MAX GE: не удалось выбрать номера только MAX — проверки без фильтра")
            return set()
        if not candidates or self._max is None:
            return candidates
        try:
            served = set(self._max.client_car_numbers(sorted(candidates)))
        except Exception:
            logger.exception("MAX GE: не удалось прочитать MAX-подписчиков — номера только MAX не проверяются")
            served = set()
        return candidates - served

    def keep_watched(self, car_numbers: list[str], *, purpose: str) -> list[str]:
        skip = self.unwatched(car_numbers)
        if not skip:
            return list(car_numbers)
        logger.info("MAX GE: %s — пропущено номеров без активного мониторинга: %d", purpose, len(skip))
        return [car for car in car_numbers if car not in skip]
