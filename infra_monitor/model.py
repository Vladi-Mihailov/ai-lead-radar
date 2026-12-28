"""Core data types of the infrastructure monitor (stdlib only, no imports from reader/)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import IntEnum


class Severity(IntEnum):
    OK = 0
    WARNING = 1
    CRITICAL = 2


# Human labels used in Telegram messages, by check kind.
KIND_LABELS = {
    "server": "Сервер",
    "service": "Сервис",
    "bot": "Бот",
    "source": "Источник",
    "job": "Фоновая задача",
    "database": "База данных",
    "resources": "Ресурсы",
    "cert": "SSL-сертификат",
    "domain": "Домен",
    "api": "Внешний API",
    "translator": "Переводчик",
    "backup": "Резервная копия",
    "network": "Сеть",
    "monitor": "Мониторинг",
}


@dataclass(frozen=True)
class Result:
    """One observation of one check. `summary` is the short human status ("недоступен")."""

    check_id: str
    severity: Severity
    summary: str
    detail: str = ""


@dataclass
class CheckSpec:
    """Static description of a check from the config (or a default for dynamic probe items)."""

    id: str
    title: str
    kind: str = "service"
    group: str = "Прочее"
    depends_on: list[str] = field(default_factory=list)
    affects: list[str] = field(default_factory=list)
    fail_threshold: int = 2
    recover_threshold: int = 2
    # None -> engine defaults by severity
    renotify: list[timedelta] | None = None
    params: dict = field(default_factory=dict)

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, "Сервис")


@dataclass
class CheckState:
    check_id: str
    severity: Severity = Severity.OK
    summary: str = ""
    detail: str = ""
    consecutive_fail: int = 0
    consecutive_ok: int = 0
    last_ok_at: datetime | None = None
    last_seen_at: datetime | None = None
    fail_since: datetime | None = None


@dataclass
class Incident:
    id: int
    check_id: str
    severity: Severity
    summary: str
    opened_at: datetime
    notified: bool = False
    last_notified_at: datetime | None = None
    notify_count: int = 0
    closed_at: datetime | None = None
    suppressed_by: str | None = None
    flaps: int = 0


@dataclass
class PaymentItem:
    id: str
    title: str
    due: date
    kind: str = "server"  # server | domain | service
    period_months: int = 1
    amount: str = ""
    where: str = ""
    auto_source: str = ""  # e.g. "rdap" for domains; empty = manual only
    # days before `due` when a reminder goes out (one message per stage); after `due` a red reminder daily
    stages: tuple[int, ...] = (7, 3, 1)
