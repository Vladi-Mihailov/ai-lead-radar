"""Имя, описание и команды @eSIM_AM_GE_TR_bot через Bot API.

    python scripts/esim_bot_profile.py --show            только показать, что сейчас
    python scripts/esim_bot_profile.py                   привести к тексту ниже
    … --env-file /etc/ai-lead-radar/esim-bot.env         взять ESIMBOT_TOKEN из файла, а не из окружения

Меняется только то, что отличается: имя бота Telegram даёт менять редко. Чужой токен (другой бот) — отказ. Токен стоит в
адресе запроса, поэтому адреса и тексты ошибок httpx не печатаются.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

USERNAME = "eSIM_AM_GE_TR_bot"
NAME = "eSIM: Грузия, Армения, Турция"
SHORT = "Мобильный интернет для поездок в Грузию, Армению и Турцию. Оплата через СБП или картой."
DESCRIPTION = """Мобильный интернет для поездок в Грузию, Армению и Турцию. Обычную SIM-карту менять не нужно.

1. Выберите страну и тариф.
2. Оплатите через СБП или картой.
3. Получите в этом чате QR-код и установите eSIM.

Нужен телефон с поддержкой eSIM. Есть вопрос? Напишите его сюда, ответит оператор."""
COMMANDS = [{"command": "start", "description": "Выбрать страну"}, {"command": "my", "description": "Мои eSIM"},
            {"command": "help", "description": "Справка"}, {"command": "operator", "description": "Написать оператору"}]
# Что показать, чем прочитать, чем изменить, поле, нужное значение. Имя последним: откажет Telegram — остальное уже стоит.
PROFILE = (
    ("описание", "getMyDescription", "setMyDescription", "description", DESCRIPTION),
    ("о боте", "getMyShortDescription", "setMyShortDescription", "short_description", SHORT),
    ("команды", "getMyCommands", "setMyCommands", "commands", COMMANDS),
    ("имя", "getMyName", "setMyName", "name", NAME),
)


class ApiError(Exception):
    """Без адреса запроса: в нём токен."""


def call(http: httpx.Client, method: str, **params: Any) -> Any:
    try:
        answer = http.post(method, json=params).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ApiError(f"{method}: нет ответа Telegram ({type(exc).__name__})") from None
    if not answer.get("ok"):
        raise ApiError(f"{method}: {answer.get('error_code')} {answer.get('description')}")
    return answer["result"]


def read(http: httpx.Client) -> dict[str, Any]:
    username = call(http, "getMe").get("username")
    if username != USERNAME:
        raise ApiError(f"это токен другого бота (@{username}), нужен @{USERNAME}")
    now = {}
    for _, getter, _, key, _ in PROFILE:
        result = call(http, getter)
        now[key] = [{k: c.get(k) for k in ("command", "description")} for c in result] if key == "commands" \
            else result.get(key) or ""
    return now


def update(http: httpx.Client) -> list[str]:
    """Названия изменённых полей; после записи всё читается ещё раз."""
    now = read(http)
    changed = []
    for title, _, setter, key, wanted in PROFILE:
        if now[key] != wanted:
            call(http, setter, **{key: wanted})
            changed.append(title)
    after = read(http) if changed else now
    wrong = [title for title, _, _, key, wanted in PROFILE if after[key] != wanted]
    if wrong:
        raise ApiError("Telegram показывает другое: " + ", ".join(wrong))
    return changed


def client(token: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return httpx.Client(base_url=f"https://api.telegram.org/bot{token}/", timeout=20, transport=transport)


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--env-file", type=Path)
    a = ap.parse_args(argv)
    token = ((dotenv_values(a.env_file) if a.env_file else os.environ).get("ESIMBOT_TOKEN") or "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        print("ESIMBOT_TOKEN не задан или не похож на токен бота")
        return 1
    with client(token, transport) as http:
        try:
            if a.show:
                now = read(http)
                for title, _, _, key, wanted in PROFILE:
                    print(f"== {title}{'' if now[key] == wanted else ' (отличается от нужного)'}\n{now[key]}\n")
            else:
                changed = update(http)
                print("изменено: " + ", ".join(changed) if changed else "всё уже так, как нужно")
        except ApiError as exc:
            print(f"ошибка: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
