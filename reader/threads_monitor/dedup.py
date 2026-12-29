"""Дедупликация без хранения идентификаторов публикаций.

- Отпечаток публикации: HMAC-SHA256(соль, "threads:" + id), первые 32 hex.
  Без соли (data/threads/dedup_salt, chmod 600, или THREADS_DEDUP_SALT) по
  отпечатку нельзя восстановить id и найти публикацию.
- Почти-дубликаты (репост с другим id, мелкая правка, эмодзи): 64-битный
  SimHash нормализованного текста; расстояние Хэмминга ≤ порога.
  Текст из SimHash не восстанавливается.
Отпечатки живут storage.dedup_retention_days и удаляются.
"""

import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path

from reader.threads_monitor.normalize import normalize_text, tokenize

_EMOJI_RE = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def load_or_create_salt(env_var: str, path: Path) -> bytes:
    value = os.getenv(env_var)
    if value:
        return value.encode("utf-8")
    path = Path(path)
    if path.exists():
        data = path.read_bytes().strip()
        if data:
            return data
    path.parent.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_hex(32).encode("ascii")
    path.write_bytes(salt)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return salt


def post_fingerprint(salt: bytes, post_id: str) -> str:
    return hmac.new(salt, f"threads:{post_id}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _shingles(tokens: list[str]) -> list[str]:
    if len(tokens) < 3:
        return tokens or [""]
    return [" ".join(tokens[i:i + 3]) for i in range(len(tokens) - 2)] + tokens


def simhash(text: str) -> int:
    norm = normalize_text(_EMOJI_RE.sub(" ", text or ""))
    tokens = tokenize(norm)
    weights = [0] * 64
    for shingle in _shingles(tokens):
        h = int.from_bytes(hashlib.blake2b(shingle.encode("utf-8"), digest_size=8).digest(), "big")
        for bit in range(64):
            weights[bit] += 1 if (h >> bit) & 1 else -1
    value = 0
    for bit in range(64):
        if weights[bit] > 0:
            value |= 1 << bit
    # SQLite INTEGER — знаковое 64-битное.
    return value - (1 << 64) if value >= (1 << 63) else value


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")
