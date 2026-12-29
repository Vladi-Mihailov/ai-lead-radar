"""Отрисовка того, что присылает сервис заказов: кнопки, длинные HTML-тексты, фото (QR).

Сервис решает, ЧТО показать; бот только безопасно переводит это в Telegram:
- inline-кнопки: callback только с префиксом `esim:` (сервис не может подсунуть кнопку штрафов),
  URL-кнопки только https:// (ссылка на оплату и т.п.);
- текст длиннее лимита Telegram режется по строкам с закрытием/повторным открытием HTML-тегов;
- фото — base64 PNG/JPEG с ограничением размера; подпись длиннее 1024 символов уходит текстом.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import re
from typing import Any

from telethon import Button

logger = logging.getLogger(__name__)

TEXT_LIMIT = 3900            # запас до 4096 символов Telegram (как _TELEGRAM_SAFE_TEXT_LIMIT ботов)
CAPTION_LIMIT = 1024
PHOTO_MAX_BYTES = 5 * 1024 * 1024
_CALLBACK_MAX_BYTES = 64
_TAG_RE = re.compile(r"(<[^<>]+>)")
_TAG_NAME_RE = re.compile(r"^</?\s*([a-zA-Z][a-zA-Z0-9-]*)")


def _button(item: Any) -> Button | None:
    if isinstance(item, dict):
        text, data, url = item.get("text"), item.get("data"), item.get("url")
    elif isinstance(item, (list, tuple)) and len(item) >= 2:
        text, data, url = item[0], item[1], None
        if isinstance(data, str) and data.startswith("https://"):
            data, url = None, item[1]
    else:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    if isinstance(url, str) and url.startswith("https://") and len(url) <= 2048 and not any(c.isspace() for c in url):
        return Button.url(text, url)
    if isinstance(data, str) and data.startswith("esim:") and len(data.encode()) <= _CALLBACK_MAX_BYTES:
        return Button.inline(text, data.encode())
    return None


def inline_buttons(rows: Any) -> list[list[Button]] | None:
    """[[{"text","data"|"url"}]] или [[[text, data|url]]] -> Telethon inline-кнопки.

    Пропускаются: callback без `esim:` или длиннее 64 байт, URL не https://, пустой текст."""
    result = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)):
            continue
        line = [b for b in (_button(item) for item in row) if b is not None]
        if line:
            result.append(line)
    return result or None


def _tag_name(tag: str) -> str:
    match = _TAG_NAME_RE.match(tag)
    return match.group(1).lower() if match else ""


def _hard_cut(text: str, limit: int) -> int:
    """Позиция разреза строки длиннее лимита: не посреди HTML-сущности (&amp; и т.п.)."""
    cut = limit
    amp = text.rfind("&", max(0, cut - 10), cut)
    if amp != -1 and ";" not in text[amp:cut]:
        cut = amp
    return max(cut, 1)


def split_html(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Разрезает HTML-текст Telegram на части не длиннее limit видимых символов.

    Режет по переводам строк; строку длиннее лимита — по символам (не посреди сущности). Открытые
    на месте разреза теги закрываются в конце части и открываются заново (тем же тегом с
    атрибутами) в начале следующей. Короткий текст возвращается как есть, одной частью."""
    if len(_TAG_RE.sub("", text)) <= limit:
        return [text]
    chunks: list[str] = []
    stack: list[tuple[str, str]] = []      # (имя, исходный открывающий тег)
    current: list[str] = []
    visible = 0

    def flush() -> None:
        nonlocal current, visible
        body = "".join(current)
        if body.strip() and _TAG_RE.sub("", body).strip():
            chunks.append(body + "".join(f"</{name}>" for name, _ in reversed(stack)))
        current = [open_tag for _, open_tag in stack]
        visible = 0

    for token in _TAG_RE.split(text):
        if not token:
            continue
        if _TAG_RE.fullmatch(token):
            name = _tag_name(token)
            if token.startswith("</"):
                for index in range(len(stack) - 1, -1, -1):
                    if stack[index][0] == name:
                        del stack[index:]
                        break
            elif name and not token.endswith("/>"):
                stack.append((name, token))
            current.append(token)
            continue
        for line in token.splitlines(keepends=True):
            while len(line) > limit:
                if visible:
                    flush()
                cut = _hard_cut(line, limit)
                current.append(line[:cut])
                visible += cut
                line = line[cut:]
                flush()
            if visible + len(line) > limit and visible:
                flush()
            current.append(line)
            visible += len(line)
    flush()
    return chunks or [text[:limit]]


def decode_photo(photo_b64: Any) -> io.BytesIO | None:
    """base64 -> файл для send_file. None — нет фото, не base64 или слишком большое (в лог только факт)."""
    if not isinstance(photo_b64, str) or not photo_b64:
        return None
    try:
        raw = base64.b64decode(photo_b64, validate=True)
    except (binascii.Error, ValueError):
        logger.warning("eSIM: фото от сервиса не в base64 — отправляется только текст")
        return None
    if not raw or len(raw) > PHOTO_MAX_BYTES:
        logger.warning("eSIM: фото от сервиса пустое или больше %s байт — отправляется только текст", PHOTO_MAX_BYTES)
        return None
    photo = io.BytesIO(raw)
    photo.name = "esim-install-qr.jpg" if raw[:3] == b"\xff\xd8\xff" else "esim-install-qr.png"
    return photo


def caption_parts(caption: Any) -> tuple[str | None, str | None]:
    """(подпись под фото, отдельный текст): подпись длиннее 1024 символов уходит отдельным сообщением."""
    if not isinstance(caption, str) or not caption.strip():
        return None, None
    if len(caption) <= CAPTION_LIMIT:
        return caption, None
    return None, caption
