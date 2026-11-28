"""Модели GİB для тестового клона — общие модели основного бота: общий
парсер (см. reader/turkey_bot_test/gib/parser.py) возвращает именно эти
типы, поэтому отдельной копии нет."""

from reader.turkey_bot.gib.models import (
    CaptchaChallenge,
    GibFineRecord,
    GibMessage,
    GibSubmitKind,
    GibSubmitOutcome,
)

__all__ = ["CaptchaChallenge", "GibFineRecord", "GibMessage", "GibSubmitKind", "GibSubmitOutcome"]
