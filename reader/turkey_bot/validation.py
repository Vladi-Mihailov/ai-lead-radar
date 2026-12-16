"""Валидация гос. номера для GIB-запроса.

НАМЕРЕННО ЛЁГКАЯ проверка, а не полная грамматика турецких/российских
номеров — см. design report Stage 2/3: тот же принцип "не гадать схему",
применённый здесь к формату номера: реальные граничные случаи не
изучались вживую, а сам GIB — куда более надёжный и уже проверенный
вживую (см. design report Stage 2, а также реальный успешный запрос с
российским номером A123AA123, вернувший легитимный no_debt) арбитр того,
валиден ли номер, чем регэксп, угадывающий полную грамматику. Эта функция
отсеивает только заведомый мусор (пусто, слишком длинно/коротко, не
буквы/цифры) — не более.

Целевая аудитория бота — в первую очередь русскоязычные водители с
российскими номерами (см. задачу), поэтому здесь ЖЕ нормализуются
кириллические буквы, визуально совпадающие с буквами на российских гос.
номерах (А В Е К М Н О Р С Т У Х), к их латинским аналогам ДО отправки в
GIB (см. GibSession.submit) — GIB принимает только латиницу. Только ЭТИ
12 букв — не произвольная кириллица (см. задачу: "Do NOT convert
arbitrary Cyrillic letters")."""

import re

# Визуальное соответствие кириллических букв на российских гос. номерах их
# латинским аналогам (см. задачу) — .upper() уже применён к строке до
# .translate(), поэтому здесь достаточно только заглавных кириллических
# ключей.
_CYRILLIC_TO_LATIN = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
    }
)

# Верхняя граница увеличена с 8 до 9 — российский номер с 3-значным кодом
# региона (например, A123AA123) даёт 9 символов после нормализации, длиннее
# турецкого формата (см. задачу: реальный успешный тест с этим номером).
_NORMALIZED_RE = re.compile(r"^[A-Z0-9]{5,9}$")


def normalize_plate(raw: str) -> str | None:
    """None — заведомо не похоже на номер, вызывающий код должен попросить
    ввести его снова, не отправляя запрос к GIB вовсе. Иначе — нормализованная
    строка (без пробелов, верхний регистр, кириллица российских номеров
    приведена к латинице), которую можно передать в GibSession.submit(
    plate=...) как есть.

    Буква, отсутствующая среди поддерживаемых 12 (например, Б/Г/Д/Ж/...),
    остаётся кириллической после .translate() и поэтому не проходит
    _NORMALIZED_RE (только [A-Z0-9]) — номер с такой буквой корректно
    отклоняется, а не "тихо" пропускается с мусором внутри."""
    candidate = raw.strip().upper().replace(" ", "").replace("-", "")
    candidate = candidate.translate(_CYRILLIC_TO_LATIN)
    if not _NORMALIZED_RE.fullmatch(candidate):
        return None
    return candidate


# ---- Имя клиента, которое вводит менеджер (без Telegram-логина) ----
# Только для показа менеджеру: не идентификатор, не доступ, не уведомления.

import unicodedata  # noqa: E402

CLIENT_NAME_MAX_LENGTH = 64
# Кроме букв любого алфавита, цифр и пробелов — обычная пунктуация имён.
_CLIENT_NAME_PUNCTUATION = frozenset("-'’.,()#№/&_")


def normalize_client_name(raw: str | None) -> tuple[str | None, str | None]:
    """(имя, None) или (None, код ошибки: empty | too_long | bad_chars).

    Управляющие и форматирующие символы (в т.ч. невидимые) удаляются,
    любые пробельные — схлопываются в один обычный пробел, края обрезаются.
    Остальное хранится как есть: буквы и знаки любых алфавитов (кириллица,
    грузинский, латиница…), цифры, пробел и обычная пунктуация имён."""
    if raw is None:
        return None, "empty"
    kept = []
    for char in raw:
        category = unicodedata.category(char)
        if char.isspace() or category in ("Zs", "Zl", "Zp"):
            kept.append(" ")
        elif category.startswith("C"):
            continue  # Cc/Cf/Co/Cs/Cn — управляющие, форматирующие, невидимые
        else:
            kept.append(char)
    name = " ".join("".join(kept).split())
    if not name:
        return None, "empty"
    if len(name) > CLIENT_NAME_MAX_LENGTH:
        return None, "too_long"
    for char in name:
        category = unicodedata.category(char)
        if char == " " or category[0] in ("L", "M", "N") or char in _CLIENT_NAME_PUNCTUATION:
            continue
        return None, "bad_chars"
    if not any(unicodedata.category(char)[0] in ("L", "N") for char in name):
        return None, "bad_chars"
    return name, None


# ---- Telegram клиента, который вводит менеджер (контакт, не привязка) ----
# Только для показа менеджеру: не доступ, не привязка, не уведомления.

# 4..32 символа: начинается с буквы, латиница/цифры/«_», без «_» в конце.
_TELEGRAM_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,30}[A-Za-z0-9]")
# t.me/… и telegram.me/… — со схемой или без, хост без учёта регистра.
_TELEGRAM_LINK_RE = re.compile(r"(?:https?://)?(?:t|telegram)\.me/(?P<path>.*)", re.IGNORECASE | re.DOTALL)
# Служебные адреса t.me, которые выглядят как логин, но ведут не на аккаунт.
_TELEGRAM_SERVICE_PATHS = frozenset({
    "joinchat", "addstickers", "addemoji", "addtheme", "addlist", "share", "proxy", "socks",
    "setlanguage", "login", "confirmphone", "invoice", "boost", "giftcode", "contact",
})
_PHONE_CHARS = frozenset("0123456789+() -‐‑‒–—")
_PHONE_MIN_DIGITS = 7


def _clean_input(raw: str) -> str:
    """Невидимые/управляющие символы удалены, пробельные — обычный пробел,
    края обрезаны (внутренние пробелы остаются)."""
    kept = []
    for char in raw:
        if char.isspace():
            kept.append(" ")
        elif unicodedata.category(char).startswith("C"):
            continue  # Cc/Cf/Co/Cs/Cn — управляющие, форматирующие, невидимые
        else:
            kept.append(char)
    return "".join(kept).strip()


def looks_like_telegram_login(raw: str | None) -> bool:
    """Текст для имени клиента похож на логин Telegram: начинается с «@» или
    содержит ссылку t.me/… / telegram.me/…"""
    text = _clean_input(raw or "").lower()
    return text.startswith("@") or "t.me/" in text or "telegram.me/" in text


def normalize_client_telegram_username(raw: str | None) -> tuple[str | None, str | None]:
    """(логин без «@», None) или (None, код ошибки: empty | phone | chat_link | format).

    Принимает «@name», «name», «t.me/name», «https://t.me/name», «http://t.me/name»,
    «telegram.me/name» (можно с «/» в конце). Регистр логина сохраняется как
    введён. Логин — 4..32 символа: латинские буквы, цифры и «_», начинается с
    буквы, без «__» и без «_» в конце."""
    text = _clean_input(raw or "")
    body = text[1:].strip() if text.startswith("@") else text
    if not body:
        return None, "empty"
    if all(char in _PHONE_CHARS for char in body) and sum(char.isdigit() for char in body) >= _PHONE_MIN_DIGITS:
        return None, "phone"
    link = _TELEGRAM_LINK_RE.fullmatch(text)
    if link is not None:
        path = link.group("path")
        if path.endswith("/"):
            path = path[:-1]
        if (
            path.startswith("+") or any(char in path for char in "/?#&=")
            or path.lower() in _TELEGRAM_SERVICE_PATHS
        ):
            return None, "chat_link"
        body = path
    if "__" in body or not _TELEGRAM_USERNAME_RE.fullmatch(body):
        return None, "format"
    return body, None
