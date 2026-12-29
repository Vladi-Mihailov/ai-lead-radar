"""Нормализация текста публикации перед любыми правилами.

- NFKC, нижний регистр (casefold), ё→е, типографский апостроф → ';
- удаление невидимых символов (zero-width, soft hyphen);
- латинские двойники внутри кириллического слова → кириллица
  («oзeмпик» с латинскими o/e → «оземпик») и наоборот для латинских слов
  с кириллическими вкраплениями;
- схлопывание повторов букв длиннее 2 («оооземпик» → «оозем...» нет:
  только 3+ одинаковых подряд → 2), пробелов.

Язык определяется по алфавиту (ka/ru/en/mixed): у Threads keyword search
нет поля языка (см. docs/threads/THREADS_API_LIMITS.md).
"""

import re
import unicodedata

_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)

# Латиница → кириллица (визуальные двойники).
_LAT_TO_CYR = str.maketrans({
    "a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х", "y": "у",
    "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "i": "і",
})
# Кириллица → латиница (для латинских слов с кириллическими вкраплениями).
_CYR_TO_LAT = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "к": "k", "м": "m", "т": "t", "н": "h", "в": "b", "і": "i",
})

_WORD_RE = re.compile(r"[^\W\d_]+(?:[-'][^\W\d_]+)*", re.UNICODE)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_REPEAT_RE = re.compile(r"([^\W\d_])\1{2,}", re.UNICODE)
_SPACES_RE = re.compile(r"[ \t\r\f\v]+")


def _script(ch: str) -> str | None:
    code = ord(ch)
    if 0x10A0 <= code <= 0x10FF or 0x1C90 <= code <= 0x1CBF or 0x2D00 <= code <= 0x2D2F:
        return "ka"
    if 0x0400 <= code <= 0x04FF:
        return "cyr"
    if ch.isascii() and ch.isalpha():
        return "lat"
    return None


def _fix_mixed_word(word: str) -> str:
    cyr = sum(1 for ch in word if _script(ch) == "cyr")
    lat = sum(1 for ch in word if _script(ch) == "lat")
    if cyr and lat:
        if cyr >= lat:
            fixed = word.translate(_LAT_TO_CYR)
            return fixed.replace("і", "и")
        return word.translate(_CYR_TO_LAT)
    return word


def normalize_text(text: str) -> str:
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    value = value.casefold().replace("ё", "е").replace("’", "'").replace("‘", "'").replace("ʼ", "'")
    value = _WORD_RE.sub(lambda m: _fix_mixed_word(m.group(0)), value)
    value = _REPEAT_RE.sub(r"\1\1", value)
    value = _SPACES_RE.sub(" ", value)
    value = re.sub(r"\n{2,}", "\n", value)
    return value.strip()


def tokenize(normalized: str) -> list[str]:
    """Слова нормализованного текста (буквы/цифры, включая грузинские)."""
    return _TOKEN_RE.findall(normalized)


def word_spans(normalized: str) -> list[tuple[str, int, int]]:
    return [(m.group(0), m.start(), m.end()) for m in _TOKEN_RE.finditer(normalized)]


def detect_language(text: str) -> str:
    """ka | ru | en | mixed | unknown — по доле букв каждого алфавита.

    mixed: второй по величине алфавит ≥ 30 % букв и в нём ≥ 2 слова
    (русская фраза с одним латинским названием препарата остаётся ru)."""
    counts = {"ka": 0, "cyr": 0, "lat": 0}
    words = {"ka": 0, "cyr": 0, "lat": 0}
    for match in _WORD_RE.finditer(text or ""):
        word = match.group(0)
        scripts = [_script(ch) for ch in word]
        for s in scripts:
            if s:
                counts[s] += 1
        dominant = max(("ka", "cyr", "lat"), key=lambda s: scripts.count(s))
        if scripts.count(dominant):
            words[dominant] += 1
    total = sum(counts.values())
    if not total:
        return "unknown"
    ranked = sorted(counts, key=counts.get, reverse=True)
    first, second = ranked[0], ranked[1]
    if counts[second] / total >= 0.30 and words[second] >= 2:
        return "mixed"
    return {"ka": "ka", "cyr": "ru", "lat": "en"}[first]


_SENTENCE_RE = re.compile(r"[^.!?…\n]+(?:[.!?…]+|\n|$)")
# Цитата — чужие слова («могу привезти», “I can bring it”): признаки
# продавца внутри неё не относятся к автору публикации.
_QUOTE_RE = re.compile(r"«[^»\n]{0,160}»|“[^”\n]{0,160}”|„[^“”\n]{0,160}[“”]|\"[^\"\n]{0,160}\"")


def strip_quotes(normalized: str) -> str:
    """Цитаты заменяются пробелами той же длины (позиции не сдвигаются)."""
    return _QUOTE_RE.sub(lambda m: " " * len(m.group(0)), normalized)


def sentence_spans(normalized: str, extra_markers: list[re.Pattern] | None = None) -> list[tuple[int, int, bool]]:
    """(начало, конец, вопрос ли) для каждого предложения.

    Вопрос — предложение с «?» или начинающееся с вопросительного маркера.
    Нужен, чтобы «Где купить X? У нас есть, пишите в личку!» не прятало
    признаки продавца за вопросом в первом предложении."""
    out: list[tuple[int, int, bool]] = []
    for m in _SENTENCE_RE.finditer(normalized):
        chunk = m.group(0)
        if not chunk.strip():
            continue
        stripped = chunk.strip()
        question = "?" in chunk or any(marker.search(stripped) for marker in extra_markers or ())
        out.append((m.start(), m.end(), question))
    return out


def sentence_is_question(spans: list[tuple[int, int, bool]], position: int) -> bool:
    for start, end, question in spans:
        if start <= position < end:
            return question
    return False


def is_question(normalized: str, extra_markers: list[re.Pattern] | None = None) -> bool:
    if "?" in normalized:
        return True
    for marker in extra_markers or ():
        for line in normalized.splitlines() or [normalized]:
            if marker.search(line):
                return True
    return False


def damerau_levenshtein(a: str, b: str, max_distance: int = 2) -> int:
    """Ограниченное расстояние (OSA). Возвращает max_distance+1, если больше."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > max_distance:
        return max_distance + 1
    prev_prev: list[int] | None = None
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = cur[0]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (
                prev_prev is not None and i > 1 and j > 1
                and ca == b[j - 2] and a[i - 2] == cb
            ):
                cur[j] = min(cur[j], prev_prev[j - 2] + 1)
            row_min = min(row_min, cur[j])
        if row_min > max_distance:
            return max_distance + 1
        prev_prev, prev = prev, cur
    return min(prev[-1], max_distance + 1)
