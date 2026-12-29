"""Загрузка config/pharmbridge.yaml («ФармМост | Тбилиси»).

Отдельно от reader/settings.py и от конфигурации Threads: ошибка здесь не
мешает запуску остальных ботов, а раздел админки просто не подключается.
"""

import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from reader.pharmbridge.survey import DEFAULT_DRUGS, DRUG_OTHER

_SLUG_RE = re.compile(r"^[a-z0-9_]{1,24}$")


class PharmBridgeConfigError(Exception):
    """Ошибка конфигурации «ФармМост»."""


@dataclass(frozen=True)
class Manager:
    id: int
    name: str


@dataclass(frozen=True)
class PharmBridgeConfig:
    root: Path
    timezone: str = "Asia/Tbilisi"
    db_file: Path = Path("data/pharmbridge/pharmbridge.db")
    retention_days: int = 30
    consent_version: str = "fm-draft-2026-12-28"
    test_mode: bool = True
    drugs: tuple[str, ...] = DEFAULT_DRUGS
    max_surveys_per_chat_per_day: int = 5
    max_contacts_per_chat_per_day: int = 2
    client_bot_enabled: bool = False
    token_env_var: str = "PHARMBRIDGE_BOT_TOKEN"
    session_file: Path = Path("data/sessions/pharmbridge_bot")
    admin_panel_enabled: bool = False
    title: str = "🌉 ФармМост | Тбилиси"
    notify_new_requests: bool = True
    notify_poll_seconds: int = 60
    managers: tuple[Manager, ...] = field(default_factory=tuple)
    threads_config_file: Path | None = Path("config/threads_directions.yaml")
    threads_direction: str = "medicine_tbilisi"

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else self.root / path

    def with_trusted(self, trusted: frozenset[int] | set[int]) -> "PharmBridgeConfig":
        """Менеджеры — только из доверенных администраторов."""
        return replace(self, managers=tuple(m for m in self.managers if m.id in trusted))


def load_pharmbridge_config(path: Path | str, *, root: Path | None = None) -> PharmBridgeConfig:
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise PharmBridgeConfigError("корень конфигурации — не словарь")
    storage = raw.get("storage") or {}
    survey = raw.get("survey") or {}
    client = raw.get("client_bot") or {}
    admin = raw.get("admin_panel") or {}
    threads = raw.get("threads") or {}

    drugs = tuple(str(d) for d in (survey.get("drugs") or DEFAULT_DRUGS))
    for slug in drugs:
        if not _SLUG_RE.match(slug) or slug == DRUG_OTHER:
            raise PharmBridgeConfigError(f"недопустимый slug препарата {slug!r}")
    if len(set(drugs)) != len(drugs) or not 1 <= len(drugs) <= 12:
        raise PharmBridgeConfigError("survey.drugs: от 1 до 12 разных slug")

    managers = []
    for entry in raw.get("managers") or []:
        try:
            managers.append(Manager(id=int(entry["id"]), name=str(entry.get("name") or "").strip()[:40] or f"#{entry['id']}"))
        except (KeyError, TypeError, ValueError) as exc:
            raise PharmBridgeConfigError(f"managers: нужен числовой id ({entry!r})") from exc

    retention = int(storage.get("retention_days", 30))
    if not 1 <= retention <= 365:
        raise PharmBridgeConfigError("storage.retention_days: от 1 до 365")
    poll = int(admin.get("notify_poll_seconds", 60))
    if poll < 10:
        raise PharmBridgeConfigError("admin_panel.notify_poll_seconds: не меньше 10")

    threads_file = threads.get("config_file")
    return PharmBridgeConfig(
        root=root or path.resolve().parent.parent,
        timezone=str(raw.get("timezone") or "Asia/Tbilisi"),
        db_file=Path(storage.get("db_file") or "data/pharmbridge/pharmbridge.db"),
        retention_days=retention,
        consent_version=str(raw.get("consent_version") or "fm-draft-2026-12-28"),
        test_mode=bool(raw.get("test_mode", True)),
        drugs=drugs,
        max_surveys_per_chat_per_day=int(survey.get("max_surveys_per_chat_per_day", 5)),
        max_contacts_per_chat_per_day=int(survey.get("max_contacts_per_chat_per_day", 2)),
        client_bot_enabled=bool(client.get("enabled", False)),
        token_env_var=str(client.get("token_env_var") or "PHARMBRIDGE_BOT_TOKEN"),
        session_file=Path(client.get("session_file") or "data/sessions/pharmbridge_bot"),
        admin_panel_enabled=bool(admin.get("enabled", False)),
        title=str(admin.get("title") or "🌉 ФармМост | Тбилиси"),
        notify_new_requests=bool(admin.get("notify_new_requests", True)),
        notify_poll_seconds=poll,
        managers=tuple(managers),
        threads_config_file=Path(threads_file) if threads_file else None,
        threads_direction=str(threads.get("direction") or "medicine_tbilisi"),
    )
