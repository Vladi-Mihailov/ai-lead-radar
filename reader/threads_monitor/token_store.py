"""Хранение долгоживущего токена Threads (data/threads/token.json, chmod 600).

Долгоживущий токен живёт 60 дней; обновить можно, если ему ≥ 24 ч и он не
истёк (GET /refresh_access_token, grant_type=th_refresh_token); после
обновления — снова 60 дней. Не обновлённый вовремя токен истекает, тогда
нужна повторная OAuth-авторизация (docs/threads/META_APP_SETUP.md).

Первичная загрузка: THREADS_ACCESS_TOKEN (+ THREADS_TOKEN_EXPIRES_AT, ISO
8601) из окружения копируется в файл. Значение токена никогда не логируется
и не печатается; describe() показывает только срок и последние 4 символа.
"""

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

LONG_LIVED_LIFETIME = timedelta(days=60)
MIN_AGE_FOR_REFRESH = timedelta(hours=24)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TokenRecord:
    access_token: str = field(repr=False)
    obtained_at: datetime
    expires_at: datetime

    def days_left(self, now: datetime) -> float:
        return (self.expires_at - now).total_seconds() / 86400

    def expired(self, now: datetime) -> bool:
        return now >= self.expires_at

    def can_refresh(self, now: datetime) -> bool:
        return not self.expired(now) and now - self.obtained_at >= MIN_AGE_FOR_REFRESH

    def describe(self, now: datetime) -> str:
        tail = self.access_token[-4:] if len(self.access_token) >= 12 else "****"
        return f"…{tail}, истекает {self.expires_at:%Y-%m-%d %H:%M} UTC ({self.days_left(now):.1f} дн.)"


def _parse(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class TokenStore:
    def __init__(self, path: Path | str, *, env_var: str = "THREADS_ACCESS_TOKEN", expires_env_var: str = "THREADS_TOKEN_EXPIRES_AT"):
        self.path = Path(path)
        self._env_var = env_var
        self._expires_env_var = expires_env_var
        self._cached: TokenRecord | None = None
        self._mtime: float | None = None

    def load(self, now: datetime | None = None, *, bootstrap: bool = True) -> TokenRecord | None:
        """bootstrap=False — только читать файл (админ-бот), ничего не писать."""
        now = now or datetime.now(timezone.utc)
        if self.path.exists():
            mtime = self.path.stat().st_mtime
            if self._cached is not None and mtime == self._mtime:
                return self._cached
            data = json.loads(self.path.read_text(encoding="utf-8"))
            record = TokenRecord(
                access_token=str(data["access_token"]),
                obtained_at=_parse(data["obtained_at"]),
                expires_at=_parse(data["expires_at"]),
            )
            self._cached, self._mtime = record, mtime
            return record
        token = os.getenv(self._env_var)
        if not token or not bootstrap:
            return None
        expires_raw = os.getenv(self._expires_env_var)
        if not expires_raw:
            # Без срока нельзя планировать refresh: предполагать «свежие
            # 60 дней» опасно (токен истечёт раньше, чем мы начнём обновлять).
            logger.warning(
                "threads: %s задан без %s — токен не используется; получите его через oauth_cli exchange",
                self._env_var, self._expires_env_var,
            )
            return None
        # Возраст неизвестен — считаем, что токен получен 24 ч назад (refresh разрешён).
        record = TokenRecord(token, now - MIN_AGE_FOR_REFRESH, _parse(expires_raw))
        self.save(record)
        return record

    def save(self, record: TokenRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "access_token": record.access_token,
            "obtained_at": record.obtained_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
        }), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        self._cached, self._mtime = record, self.path.stat().st_mtime

    def current_token(self) -> str | None:
        record = self.load()
        if record is None or record.expired(datetime.now(timezone.utc)):
            return None
        return record.access_token
