"""Разбор ответа GİB для тестового клона — ОБЩИЙ парсер основного бота.

Раньше здесь была отдельная копия reader/turkey_bot/gib/parser.py, и она
отставала: в ней не было защит PR #84–#86 (нестандартные "messages",
повреждённый "BORCLAR", ветка "data"), то есть тестовый бот мог давать
ложное "долга нет" или "долг 0 ₺". Теперь отдельной реализации нет:
клон использует ту же актуальную версию, что и production.
"""

from reader.turkey_bot.gib.parser import borclar_problem, parse_submit_response

__all__ = ["borclar_problem", "parse_submit_response"]
