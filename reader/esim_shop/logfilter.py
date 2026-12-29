"""Страховка журнала раздела eSIM: даже если в сообщение лога попадёт секрет, он вырезается.

Код раздела и так не пишет в лог тексты экранов, данные установки, payload оплаты и ключи — только
id доставок, id пользователей и типы ошибок. Фильтр — второй рубеж. Ставится только при включённом
разделе (install_esim_log_redaction):
- на логгеры раздела — всё: коды активации (`LPA:1$…`), коды привязки (`esim_<код>`,
  `esim:claim:<код>`), значения ключей и заголовков доступа, `phk_…`, длинные токены/base64;
- на логгер httpx (общий для всего бота) — только конкретные шаблоны eSIM, без «длинных токенов»,
  чтобы не менять журнал других частей бота;
- на `reader.esim_shop.stars.charges` (предупреждения с id платежа Stars для разбора и возврата) — тоже
  только конкретные шаблоны: длинный telegram_payment_charge_id должен остаться читаемым.
Запросы к сервису заказов и так не несут секретов в URL (всё в теле), поэтому строка httpx
«HTTP Request: POST http://127.0.0.1:18090/v1/…» остаётся как есть.
"""

from __future__ import annotations

import logging
import re

_SPECIFIC: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"LPA:1\$[^\s'\"<>]*", re.IGNORECASE), "LPA:<redacted>"),
    (re.compile(r"(esim_|esim:claim:)[A-Za-z0-9_-]+"), r"\1<redacted>"),
    (re.compile(r"((?:x-api-key|api[_-]?key|authorization|idempotency-key)[\"']?\s*[:=]\s*[\"']?)[^\s,'\"}]+",
                re.IGNORECASE), r"\1<redacted>"),
    (re.compile(r"phk_[A-Za-z0-9]+"), "phk_<redacted>"),
)
_LONG_TOKEN = (re.compile(r"[A-Za-z0-9+/=_-]{48,}"), "<redacted-token>")


def redact(text: str, *, strict: bool = True) -> str:
    for pattern, replacement in _SPECIFIC + ((_LONG_TOKEN,) if strict else ()):
        text = pattern.sub(replacement, text)
    return text


class EsimRedactFilter(logging.Filter):
    def __init__(self, *, strict: bool = True) -> None:
        super().__init__()
        self.strict = strict

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - кривые args: пусть logging сам сообщит об ошибке форматирования
            return True
        cleaned = redact(message, strict=self.strict)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


_ESIM_LOGGERS = ("reader.esim_shop", "reader.esim_shop.shop", "reader.esim_shop.stars", "reader.esim_shop.render",
                 "reader.esim_shop.config")


def install_esim_log_redaction() -> None:
    targets = [(name, True) for name in _ESIM_LOGGERS] + [("httpx", False), ("reader.esim_shop.stars.charges", False)]
    for name, strict in targets:
        target = logging.getLogger(name)
        if not any(isinstance(f, EsimRedactFilter) for f in target.filters):
            target.addFilter(EsimRedactFilter(strict=strict))
