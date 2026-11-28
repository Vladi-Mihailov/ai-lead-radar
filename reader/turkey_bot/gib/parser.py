"""Разбор сырого JSON-ответа payment/verification/with-mys-borc-list.

ВАЖНО (см. design report Stage 2 — задача явно требует "не гадать схему"):
уверенно можно утверждать только про ОБЩИЙ envelope апигейта ("messages":
[{"type", "text"}, ...]) — он вычитан из реального кода фронтенда (см.
design report Stage 1, модуль 14317 общей fetch-обёртки): ЛЮБОЙ ответ
ЛЮБОГО эндпоинта этого шлюза проходит через один и тот же разбор
`messages||[response]`, независимо от HTTP-статуса.

Первый реальный live-запуск (см. design report Stage 2, обновление после
ручного теста) показал, что GIB использует type="ERROR" НЕ только для
реальных ошибок/отказов — "штрафов/долга не найдено" тоже приходит как
type="ERROR":

    {"messages": [{"type": "ERROR",
                   "text": "Girdiğiniz plakaya ait borç bulunamadı."}],
     "data": null}

("borç bulunamadı" = "долг не найден"). Поэтому исходная логика ("любое
ERROR/WARNING -> rejected") была НЕВЕРНОЙ и здесь исправлена: только ЭТОТ
конкретный, реально увиденный текст сообщения классифицируется как
"no_debt". Любой ДРУГОЙ, ещё не увиденный вживую ERROR/WARNING -> НЕ
"rejected" (это была бы новая догадка того же рода, которую только что
пришлось исправлять) и НЕ "no_debt" — это "unexpected": мы действительно
не знаем, что означает текст, которого ещё не видели, и это должно
приводить к "остановиться и разобраться", а не к тихому предположению
в любую сторону.

Второй live-запуск (см. design report Stage 2, второе обновление) —
заведомо неверный код — дал ВТОРОЙ реально увиденный текст, тоже
type="ERROR":

    {"messages": [{"type": "ERROR",
                   "text": "Güvenlik kodunu yanlış girdiniz. Lütfen "
                            "kontrol ederek tekrar deneyiniz."}],
     "data": null}

("вы ввели неверный код безопасности, пожалуйста, проверьте и попробуйте
снова") — ЭТО и есть реальный текст отклонённой CAPTCHA, поэтому "rejected"
теперь тоже сопоставляется по конкретному, реально увиденному тексту, тем
же способом, что и _NO_DEBT_MESSAGE_TEXT. Любой ТРЕТИЙ, ещё не увиденный
ERROR/WARNING по-прежнему остаётся "unexpected", а не обобщается ни в
"rejected", ни в "no_debt" — см. задачу: "do not generalize other unknown
ERROR messages to rejected".

Третий live-запуск (см. design report Stage 4/live-test — принятая
CAPTCHA, реальный штраф) показал, что УСПЕШНЫЙ ответ с найденным долгом
использует СОВСЕМ ДРУГУЮ, плоскую форму — БЕЗ обёртки "data" вовсе и БЕЗ
envelope "messages": [...] (там "messages" — буквально null, не список):

    {"BORCLAR": [{"KK_ACIKLAMA": "...", "KK_BORC": "3000.00",
                  "KK_TUTANAKNO": "MC03475903", "KK_PLAKA": "E911EE95",
                  ...}, ...],
     "BORC_SORGU_TARIHI": "20260914",
     "SPOS_ISLEM_TIPI": "7",
     "messages": null,
     "pageDetail": null}

До этого фикса такой ответ падал в "unexpected" ИМЕННО через ветку
'"data" not in payload' (см. ниже) — не потому что форма была неопознана
как ошибка, а потому что успешный ответ с долгом ПРОСТО не имеет "data"
на верхнем уровне вовсе, в отличие от изначального (недоказанного, см.
Stage 1) предположения об едином envelope апигейта для ВСЕХ эндпоинтов.
"BORCLAR" ("долги" по-турецки) — реальное, увиденное вживую имя поля;
непустой список -> "has_debt", пустой -> "no_debt" — raw_data отдаёт
вызывающему коду весь payload целиком. Отдельные записи ДОПОЛНИТЕЛЬНО
парсятся в типизированные GibFineRecord (см. reader/turkey_bot/gib/
fine_parser.py про полный аудит полей и то, какие из них подтверждены/
неоднозначны/платёжные-и-никогда-не-парсятся) и кладутся в
GibSubmitOutcome.fines — только для kind "has_debt".

Обновление (2026-11, PR #84–#86): нестандартный ответ — ошибка разбора
("unexpected"), а не "долга нет" или "долг 0 ₺": повреждённые "messages"
(#84), повреждённый "BORCLAR" (#85), а ветка "data" удалена совсем (#86) —
ни один сохранённый реальный ответ через неё не проходил. Поддерживаемые
формы: известный текст "долг не найден" (ровно одно сообщение ERROR;
"data" нет, null или пустой), известный текст отклонённой CAPTCHA и
"BORCLAR" (в том числе пустой; "data" рядом нет, null или пустой).
"""

import re
from decimal import Decimal

from reader.turkey_bot.gib.fine_parser import parse_fine_records
from reader.turkey_bot.gib.models import GibMessage, GibSubmitOutcome

_BLOCKING_MESSAGE_TYPES = frozenset({"ERROR", "WARNING"})

# Поля записи "BORCLAR", из которых складывается сумма долга (см.
# reader/turkey_bot/unified/check_service.py::_gib_outcome_to_result). Во
# всех сохранённых реальных ответах все три поля есть в каждой записи и это
# строки "цифры.две цифры". Допускаем 1–2 знака после точки или без точки;
# "1.234" (турецкий разделитель тысяч), "1,234.56", "-5", "NaN", "1e3" и
# не-строки — ответ, который мы не понимаем, а не сумма.
_BORCLAR_AMOUNT_KEYS = ("KK_BORC", "KK_GECIKMEZAMMI", "KK_INDIRIM_MIKTARI")
_AMOUNT_RE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?")  # только ASCII-цифры


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "other"


def borclar_problem(borclar: object) -> str | None:
    """None, если по "BORCLAR" можно безопасно посчитать долг: список (в
    том числе пустой) объектов, у каждого три поля суммы — строки-числа,
    итог записи (долг + пеня − скидка, та же формула, что и в
    _gib_outcome_to_result) не отрицательный, а у непустого списка общий
    итог больше нуля. Иначе — короткая причина из фиксированного словаря
    (без значений), её же пишет безопасная диагностика PR #83."""
    if not isinstance(borclar, list):
        return f"not_list:{_json_type(borclar)}"
    total = Decimal(0)
    for item in borclar:
        if not isinstance(item, dict):
            return f"item_not_object:{_json_type(item)}"
        for key in _BORCLAR_AMOUNT_KEYS:
            if key not in item:
                return f"bad_amount:{key}:missing"
            value = item[key]
            if not isinstance(value, str) or not _AMOUNT_RE.fullmatch(value.strip()):
                return f"bad_amount:{key}:{_json_type(value)}"
        borc, late_fee, discount = (Decimal(item[key].strip()) for key in _BORCLAR_AMOUNT_KEYS)
        item_total = borc + late_fee - discount
        if item_total < 0:
            return "negative_item_total"
        total += item_total
    if borclar and total <= 0:
        # Непустой список долгов с итогом 0 — противоречие (во всех
        # сохранённых реальных записях сумма долга больше нуля), а не
        # "долг стал 0 ₺".
        return "zero_total"
    return None


# Оба текста ниже — РЕАЛЬНО наблюдавшиеся (live, см. design report Stage 2),
# не догадки. Сравнение — по strip(), без изменения регистра (турецкий
# текст, регистр значим для İ/I/ı/i).
_NO_DEBT_MESSAGE_TEXT = "Girdiğiniz plakaya ait borç bulunamadı."
_CAPTCHA_REJECTED_MESSAGE_TEXT = (
    "Güvenlik kodunu yanlış girdiniz. Lütfen kontrol ederek tekrar deneyiniz."
)


def _extract_messages(payload: dict) -> tuple[GibMessage, ...]:
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return ()
    return tuple(
        GibMessage(type=item.get("type"), text=item.get("text"))
        for item in raw_messages
        if isinstance(item, dict)
    )


def _has_malformed_message(payload: dict) -> bool:
    """Нестандартное поле "messages": само поле есть, но это не список и
    не null (реальный успешный ответ с "BORCLAR" присылает null), либо
    элемент списка не объект, либо его "type"/"text" не строка (null, число,
    массив, объект, поле отсутствует). Во всех сохранённых реальных ответах
    GİB оба поля — строки; другой тип — ответ, который мы не понимаем, а не
    "штрафов нет"."""
    raw_messages = payload.get("messages")
    if raw_messages is None:
        return False
    if not isinstance(raw_messages, list):
        return True
    return any(
        not isinstance(item, dict)
        or not isinstance(item.get("type"), str)
        or not isinstance(item.get("text"), str)
        for item in raw_messages
    )


def _has_message_text(messages: tuple[GibMessage, ...], known_text: str) -> bool:
    return any(
        isinstance(message.text, str) and message.text.strip() == known_text
        for message in messages
    )


def _is_sole_error_message(messages: tuple[GibMessage, ...]) -> bool:
    """Все сохранённые реальные "долга нет" — ровно одно сообщение типа
    ERROR с известным текстом. Тот же текст рядом с другим сообщением
    (ошибка, текст CAPTCHA) или с другим типом — противоречие, а не
    погашение."""
    return len(messages) == 1 and messages[0].type == "ERROR"


def _data_agrees_with_no_debt(payload: dict) -> bool:
    """"data" рядом с известным текстом "долг не найден": во всех
    сохранённых реальных ответах его нет или он null. Пустой список/объект
    тоже ничего не противоречит. Непустой "data" или скаляр рядом с "долг
    не найден" — ответ, который мы не понимаем, а не погашение."""
    data = payload.get("data")
    return data is None or (isinstance(data, (list, dict)) and len(data) == 0)


def parse_submit_response(payload: object) -> GibSubmitOutcome:
    if not isinstance(payload, dict):
        return GibSubmitOutcome(kind="unexpected", messages=(), raw_data=payload)

    if _has_malformed_message(payload):
        # Раньше такой ответ ронял разбор (AttributeError на text.strip(),
        # TypeError на нехешируемом type) или молча становился "no_debt".
        # Теперь — "unexpected": проверка GİB = ошибка, без сравнения и
        # без уведомлений; GibProvider пишет безопасную диагностику.
        return GibSubmitOutcome(kind="unexpected", messages=(), raw_data=payload)

    messages = _extract_messages(payload)

    borclar = payload.get("BORCLAR")
    if borclar is not None and borclar_problem(borclar) is not None:
        # Повреждённый "BORCLAR" (не список, элемент не объект, сумма не
        # строка-число) раньше давал "has_debt" с суммой 0 или "no_debt" —
        # ложное "сумма изменилась"/"оплачено". Теперь — ошибка разбора при
        # любых сообщениях: проверка GİB = ERROR, сравнения и уведомлений нет.
        return GibSubmitOutcome(kind="unexpected", messages=messages, raw_data=payload)

    if _has_message_text(messages, _NO_DEBT_MESSAGE_TEXT):
        if borclar or not _data_agrees_with_no_debt(payload) or not _is_sole_error_message(messages):
            # Текст "долг не найден" рядом с непустым списком долгов, с
            # непонятным "data" или среди других сообщений — противоречивый
            # ответ, а не погашение.
            return GibSubmitOutcome(kind="unexpected", messages=messages, raw_data=payload)
        return GibSubmitOutcome(kind="no_debt", messages=messages, raw_data=payload.get("data"))

    if _has_message_text(messages, _CAPTCHA_REJECTED_MESSAGE_TEXT):
        return GibSubmitOutcome(kind="rejected", messages=messages, raw_data=payload.get("data"))

    if any(message.type in _BLOCKING_MESSAGE_TYPES for message in messages):
        # ERROR/WARNING, но НЕ один из двух известных текстов выше — см.
        # докстрок модуля: реальный смысл неизвестен — "unexpected", не
        # догадка (см. задачу: "do not generalize other unknown ERROR
        # messages to rejected").
        return GibSubmitOutcome(kind="unexpected", messages=messages, raw_data=payload.get("data"))

    if "BORCLAR" in payload:
        # Реальная, плоская форма успешного ответа с результатом проверки
        # долга (см. докстрок модуля, третий live-запуск) — БЕЗ обёртки
        # "data". Проверяется ДО ветки "data" ниже: у этой формы "data"
        # никогда нет, а "BORCLAR" — самый надёжный (реально увиденный)
        # признак именно этого случая. Структура уже проверена выше
        # (borclar_problem); null без известного текста "долг не найден"
        # ничего не говорит о долге — ошибка разбора, а не "no_debt".
        if borclar is None or not _data_agrees_with_no_debt(payload):
            # У реальных ответов с "BORCLAR" поля "data" нет; непустой или
            # скалярный "data" рядом — форма, которую мы не понимаем.
            return GibSubmitOutcome(kind="unexpected", messages=messages, raw_data=payload)
        if not borclar:
            return GibSubmitOutcome(kind="no_debt", messages=messages, raw_data=payload)
        return GibSubmitOutcome(
            kind="has_debt", messages=messages, raw_data=payload, fines=parse_fine_records(borclar),
        )

    # Ни известного текста, ни "BORCLAR". Раньше здесь была ветка "data"
    # (пустой -> "no_debt", непустой -> "has_debt" без записей, сумма 0) —
    # предположение Stage 1, ни разу не подтверждённое: все сохранённые
    # реальные "долга нет" пришли с известным текстом, а "есть долг" — с
    # "BORCLAR". Ответ только с "data" (null, [], {}, непустой, скаляр) или
    # вовсе без него — форма, которую мы не понимаем: "unexpected", а не
    # ложное "оплачено" или "долг 0 ₺".
    return GibSubmitOutcome(kind="unexpected", messages=messages, raw_data=payload)
