"""Отчёт 📊 Статистика Turkey-бота с листанием страниц — тот же механизм,
что и у Georgia-бота (reader/public_bot/conversation.py::_DebtReport/
_DebtReportStore/_paginate_debt_blocks; боты не импортируют друг друга).

Отчёт создаётся открытием 📊 Статистика и итогом "🔄 Проверить авто с
задолженностью": текст над списком машин и уже нарезанные страницы
запоминаются в памяти процесса. Листание показывает страницы ЭТОГО отчёта,
а не текущие данные, поэтому отчёт до проверки и отчёт после неё листаются
независимо и не меняются задним числом. После перезапуска бота старый
отчёт не листается (кнопка отвечает алертом, сообщение остаётся как есть).

Ни Telegram, ни БД, ни сети здесь нет."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

# Машин на странице (см. задачу "статистика с перелистыванием страниц":
# ориентировочно 4–6).
DEBT_LIST_PAGE_SIZE = 5

# Одно сообщение Telegram — тот же безопасный предел, что и у
# reader/turkey_bot/handlers.py::_TELEGRAM_SAFE_TEXT_LIMIT (тест следит,
# чтобы они совпадали): длиннее handlers режет текст на несколько
# сообщений, и листание (edit одного сообщения) оставило бы над страницей
# устаревший кусок.
MESSAGE_CHAR_LIMIT = 3900

# Запас под строку «Страница N из M» с пустой строкой перед ней и
# разделитель между текстом отчёта и страницей.
_PAGE_FOOTER_RESERVE = 40

# Меньше этого бюджет страницы не опускается, даже если текст над списком
# длинный: иначе каждая машина ушла бы на свою страницу.
_MIN_PAGE_CHAR_BUDGET = 1500

# Сколько последних отчётов бот помнит для листания.
DEBT_REPORTS_KEPT = 50

_BLOCK_SEPARATOR = "\n\n"


def page_char_budget(head: str) -> int:
    """Сколько символов блоков машин помещается на страницу под текстом
    отчёта head, чтобы всё сообщение осталось одним сообщением Telegram."""
    return max(_MIN_PAGE_CHAR_BUDGET, MESSAGE_CHAR_LIMIT - len(head) - _PAGE_FOOTER_RESERVE)


def paginate_debt_blocks(blocks: list[str], *, char_budget: int, page_size: int = DEBT_LIST_PAGE_SIZE) -> list[list[str]]:
    """Режет уже отсортированные блоки машин на страницы подряд: не больше
    page_size машин и char_budget символов на страницу (с пустой строкой
    между блоками). Блок никогда не разрывается; блок длиннее бюджета
    (десятки владельцев одной машины) — отдельной страницей, целиком.
    Порядок машин не меняется."""
    pages: list[list[str]] = []
    current: list[str] = []
    current_length = 0
    for block in blocks:
        addition = len(block) + (len(_BLOCK_SEPARATOR) if current else 0)
        if current and (len(current) >= page_size or current_length + addition > char_budget):
            pages.append(current)
            current, current_length = [], 0
            addition = len(block)
        current.append(block)
        current_length += addition
    if current:
        pages.append(current)
    return pages


@dataclass(frozen=True)
class DebtReport:
    """Отчёт, как он был сформирован: head — всё над списком машин
    (заголовок, сводка задолженности), pages — готовые тексты страниц
    списка (уже со строкой «Страница N из M», если страниц больше одной)."""

    head: str
    pages: tuple[str, ...]

    def render(self, page: int) -> tuple[str, int | None, int | None]:
        """(текст, страница, всего страниц); страница клампится — чужой или
        устаревший номер страницы показывает ближайшую существующую."""
        if not self.pages:
            return self.head, None, None
        total_pages = len(self.pages)
        page = max(0, min(page, total_pages - 1))
        return f"{self.head}{_BLOCK_SEPARATOR}{self.pages[page]}", page, total_pages


class DebtReportStore:
    """Последние отчёты в памяти процесса. Код отчёта случайный, поэтому
    кнопки отчёта из прошлого запуска бота не откроют чужой отчёт нового
    запуска."""

    def __init__(self, *, limit: int = DEBT_REPORTS_KEPT):
        self._limit = limit
        self._reports: dict[str, DebtReport] = {}

    def add(self, report: DebtReport) -> str:
        report_id = secrets.token_hex(4)
        while report_id in self._reports:
            report_id = secrets.token_hex(4)
        self._reports[report_id] = report
        while len(self._reports) > self._limit:
            del self._reports[next(iter(self._reports))]
        return report_id

    def get(self, report_id: str) -> DebtReport | None:
        return self._reports.get(report_id)
