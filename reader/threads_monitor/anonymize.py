"""Обезличивание текста перед этапом 2 (внешний AI) и защита логов.

Внешнему AI-сервису уходит не исходная публикация, а:
- без ссылок, @упоминаний, e-mail, телефонов, длинных чисел;
- без имён после «меня зовут / my name is / ჩემი სახელია»;
- без сведений о здоровье автора: диагнозы и состояния заменяются на
  [СОСТОЯНИЕ] (диабет, онкология, беременность, ВИЧ...);
- обрезанный до max_chars.

Автор (username, id, ссылка) в этот модуль вообще не попадает — API
запрашивается без этих полей (см. api_client.REQUEST_FIELDS).
"""

import re

_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b[\w.-]+\.(?:com|net|ge|ru|org|me|io|link|ly)(?:/\S*)?\b", re.I)
_MENTION_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9_.]{2,}")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_RE = re.compile(r"(?:\+|\b)(?:\d[\s\-().]{0,2}){7,15}\d\b")
_LONG_NUMBER_RE = re.compile(r"\b\d{5,}\b")
_NAME_INTRO_RE = re.compile(
    r"(?i)\b(меня\s+зовут|я\s+[-—]|my\s+name\s+is|i\s+am\s+called|ჩემი\s+სახელია|მქვია)\s+[^\s,.!?]+(?:\s+[A-ZА-ЯЁ][^\s,.!?]*)?"
)

# Сведения о здоровье конкретного человека (ru/en/ka). Упоминание препарата
# остаётся (это предмет спроса), состояние человека — нет.
_HEALTH_TERMS = (
    r"диабет\w*", r"сахарн\w+\s+диабет\w*", r"онколог\w*", r"рак\w*\b", r"опухол\w*",
    r"беременн\w*", r"вич\b", r"спид\b", r"гепатит\w*", r"инсульт\w*", r"инфаркт\w*",
    r"эпилепси\w*", r"депресси\w*", r"шизофрени\w*", r"бесплоди\w*", r"туберкул\w*",
    r"ожирени\w*", r"гипертони\w*", r"астм\w*", r"диагноз\w*", r"инвалидност\w*",
    r"гипотире\w*", r"гипертире\w*", r"тиреоид\w*", r"щитовидк\w*", r"панкреатит\w*",
    r"цирроз\w*", r"артрит\w*", r"артроз\w*", r"псориаз\w*", r"аутизм\w*", r"альцгеймер\w*",
    r"паркинсон\w*", r"склероз\w*", r"лейкоз\w*", r"лейкеми\w*", r"лимфом\w*", r"анеми\w*",
    r"гастрит\w*", r"язв\w*", r"аллерги\w*", r"биполяр\w*", r"тревожн\w+\s+расстройств\w*",
    r"расстройств\w*", r"остеопороз\w*", r"простатит\w*", r"эндометриоз\w*", r"мигрен\w*",
    r"hypothyroid\w*", r"hyperthyroid\w*", r"thyroid\w*", r"pancreatit\w*", r"schizophren\w*",
    r"bipolar\b", r"autis\w*", r"alzheimer\w*", r"parkinson\w*", r"sclerosis\b", r"leuk\w*mia",
    r"lymphoma\w*", r"arthritis\b", r"psoriasis\b", r"an(?:a)?emia\b", r"asthma\b", r"cirrhosis\b",
    r"migraine\w*", r"disorder\w*", r"ulcer\w*", r"allerg\w*",
    r"ფარისებრ\w*", r"ასთმ\w*", r"ეპილეფსი\w*", r"დეპრესი\w*", r"შიზოფრენი\w*", r"ანემი\w*",
    r"ალერგი\w*", r"ინსულტ\w*", r"ინფარქტ\w*",
    r"diabet\w*", r"cancer\b", r"tumou?r\w*", r"pregnan\w*", r"\bhiv\b", r"\baids\b",
    r"hepatitis", r"stroke\b", r"epilep\w*", r"depression\b", r"obesity\b", r"diagnos\w*",
    r"დიაბეტ\w*", r"კიბო\w*", r"ორსულ\w*", r"შიდს\w*", r"დიაგნოზ\w*", r"ჰეპატიტ\w*",
)
_HEALTH_RE = re.compile(r"(?i)\b(?:" + "|".join(_HEALTH_TERMS) + r")")
_TYPE_SUFFIX_RE = re.compile(r"(?i)\[СОСТОЯНИЕ\]\s*(?:\d\s*(?:типа|тип|type)|(?:1|2|i|ii)\b)")


def scrub_identifiers(text: str) -> str:
    value = _URL_RE.sub("[ССЫЛКА]", text or "")
    value = _EMAIL_RE.sub("[EMAIL]", value)
    value = _MENTION_RE.sub("[АККАУНТ]", value)
    value = _PHONE_RE.sub("[ТЕЛЕФОН]", value)
    value = _LONG_NUMBER_RE.sub("[ЧИСЛО]", value)
    value = _NAME_INTRO_RE.sub(lambda m: m.group(1) + " [ИМЯ]", value)
    return value


def scrub_health(text: str) -> str:
    value = _HEALTH_RE.sub("[СОСТОЯНИЕ]", text)
    return _TYPE_SUFFIX_RE.sub("[СОСТОЯНИЕ]", value)


def scrub_for_ai(text: str, *, max_chars: int = 400) -> str:
    value = scrub_health(scrub_identifiers(text))
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > max_chars:
        value = value[:max_chars].rsplit(" ", 1)[0] + " …"
    return value


def sensitive_words(text: str) -> set[str]:
    """Нормализованные слова, которые не должны стать «новым названием
    препарата»: состояния здоровья и имя после «меня зовут…»."""
    from reader.threads_monitor.normalize import normalize_text, tokenize

    out: set[str] = set()
    for match in _HEALTH_RE.finditer(text or ""):
        out.update(tokenize(normalize_text(match.group(0))))
    for match in _NAME_INTRO_RE.finditer(text or ""):
        tail = match.group(0)[len(match.group(1)):]
        out.update(tokenize(normalize_text(tail)))
    return out


def contains_identifiers(text: str) -> bool:
    """True, если в строке остались ссылки/упоминания/e-mail/телефоны —
    для тестов «нет персональных данных в БД и логах»."""
    return bool(
        _URL_RE.search(text) or _EMAIL_RE.search(text) or _MENTION_RE.search(text)
        or _PHONE_RE.search(text)
    )
