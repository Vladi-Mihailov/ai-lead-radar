"""Выключатель автоматических проверок Avrasya Tüneli — переменная окружения
TURKEY_AVRASYA_CHECKS. Читается ОДИН раз при старте reader/turkey_bot/main.py
(и тестового клона reader/turkey_bot_test/main.py) после load_dotenv() — тот
же приём, что TURKEY_KGM_ROUTE (см. reader/turkey_bot/kgm/route.py).

Зачем. С 11.12.2026 ~18:10 UTC avrasyatuneli.com принимает соединения только
с турецких адресов, поэтому сейчас все запросы бота к Avrasya не проходят
(см. reader/turkey_bot/avrasya/availability.py). Договор ATAŞ (оператор
Avrasya Tüneli) запрещает ботов, сбор данных и проверки «от имени любого
лица». Решение владельца (16.12.2026): пока ATAŞ письменно не согласует
автоматизированный доступ, бот не отправляет на Avrasya ни одного
автоматического запроса — ни «🔎 Проверить сейчас», ни плановый проход 21:00
и его повтор, ни «🔄 Проверить авто с задолженностью» менеджера (везде
CAPTCHA распознаёт программа). Географическое ограничение могут снять в любой
момент без предупреждения, и проверки не должны возобновиться сами: они
выключены, пока оператор их явно не включит.

Значения (пробелы по краям и регистр не важны):
  - on — автоматические проверки включены (как до выключателя);
  - off, пустое значение или переменная не задана — ВЫКЛЮЧЕНЫ (по умолчанию);
  - любое другое значение — тоже ВЫКЛЮЧЕНЫ, и при старте одна строка WARNING
    с именем переменной и допустимыми значениями: опечатка никогда не
    включает запросы. Само значение в лог не пишется.

Выключено: Avrasya в каждой проверке — ERROR "disabled" без HTTP-клиента,
запросов и CAPTCHA, пауза после ошибок соединения не меняется (см.
reader/turkey_bot/unified/check_service.py::UnifiedTurkeyCheckService.
_check_avrasya). Это не «долга нет»: без уведомлений, без «погашено», без
повтора через 5 минут и не в итоговой сумме; GİB и KGM проверяются как
обычно. Пользователь видит «⏸ проверка временно приостановлена» и, если он
вправе их видеть, последние известные данные Avrasya с датой.

Включить в production — ТОЛЬКО после go владельца (письменное согласие
ATAŞ). systemd drop-in
/etc/systemd/system/ai-lead-radar-turkeybot.service.d/avrasya.conf:

    [Service]
    Environment=TURKEY_AVRASYA_CHECKS=on

затем systemctl daemon-reload и systemctl restart ai-lead-radar-turkeybot.
При старте в журнале — «✔ Turkey Avrasya: автоматические проверки включены
(TURKEY_AVRASYA_CHECKS=on)». Выключить снова — удалить drop-in (или указать
off), daemon-reload, restart. Значение из systemd главнее .env (load_dotenv()
не перекрывает уже заданные переменные), но строка в .env тоже включила бы
проверки — в .env её не добавлять.

Ручная диагностика человеком выключателем не затрагивается (например,
python -m reader.turkey_bot.avrasya.manual_test — отдельная утилита
разработчика, не бот: код CAPTCHA читает и вводит человек)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

AVRASYA_CHECKS_ENV = "TURKEY_AVRASYA_CHECKS"

_NO_REQUESTS = "бот не отправляет запросы на avrasyatuneli.com"
_ENABLED_LOG = f"✔ Turkey Avrasya: автоматические проверки включены ({AVRASYA_CHECKS_ENV}=on)"
_DISABLED_LOG = f"Turkey Avrasya: автоматические проверки ВЫКЛЮЧЕНЫ ({AVRASYA_CHECKS_ENV}=off) — {_NO_REQUESTS}"
_MISCONFIGURED_LOG = (
    f"Turkey Avrasya: {AVRASYA_CHECKS_ENV} — неизвестное значение (ожидается on или off), "
    f"автоматические проверки ВЫКЛЮЧЕНЫ — {_NO_REQUESTS}"
)


@dataclass(frozen=True)
class AvrasyaChecksSwitch:
    """state: "on" | "off" | "misconfigured" (неизвестное значение — то же,
    что off). Значение переменной не хранится."""

    state: str

    @property
    def enabled(self) -> bool:
        return self.state == "on"


def resolve_avrasya_checks(env: Mapping[str, str]) -> AvrasyaChecksSwitch:
    value = (env.get(AVRASYA_CHECKS_ENV) or "").strip().lower()
    if value == "on":
        return AvrasyaChecksSwitch(state="on")
    if value in ("", "off"):
        return AvrasyaChecksSwitch(state="off")
    return AvrasyaChecksSwitch(state="misconfigured")


def avrasya_checks_enabled_from_env(env: Mapping[str, str]) -> bool:
    """Для main.py: одна строка лога при старте (включено/выключено — INFO,
    неизвестное значение — WARNING) и avrasya_enabled для
    UnifiedTurkeyCheckService."""
    switch = resolve_avrasya_checks(env)
    if switch.enabled:
        logger.info(_ENABLED_LOG)
    elif switch.state == "misconfigured":
        logger.warning(_MISCONFIGURED_LOG)
    else:
        logger.info(_DISABLED_LOG)
    return switch.enabled
