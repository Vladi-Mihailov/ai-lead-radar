"""OAuth-помощник Threads (запускается вручную администратором).

    python -m reader.threads_monitor.oauth_cli auth-url
        — ссылка авторизации (threads_basic, threads_keyword_search);
    python -m reader.threads_monitor.oauth_cli exchange --code-file PATH
        — код из redirect → короткоживущий токен → долгоживущий (60 дней) →
          data/threads/token.json (chmod 600);
    python -m reader.threads_monitor.oauth_cli status
        — срок действия токена (сам токен не печатается);
    python -m reader.threads_monitor.oauth_cli refresh
        — принудительный refresh (токену должно быть ≥ 24 ч);
    python -m reader.threads_monitor.oauth_cli probe "запрос"
        — один пробный keyword_search RECENT: печатает только число
          результатов и типы медиа (тексты не печатаются).

Секреты: THREADS_APP_ID, THREADS_APP_SECRET, THREADS_REDIRECT_URI — из .env.
Код авторизации передаётся файлом (не аргументом командной строки и не в
чат): он одноразовый и живёт 1 час.
"""

import argparse
import asyncio
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from reader.threads_monitor.api_client import ThreadsApiClient, ThreadsApiError  # noqa: E402
from reader.threads_monitor.config import load_threads_config  # noqa: E402
from reader.threads_monitor.token_store import TokenRecord, TokenStore  # noqa: E402

AUTHORIZE_URL = "https://threads.com/oauth/authorize"
SCOPES = ("threads_basic", "threads_keyword_search")


def _env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"{name} не задан в .env")
    return value


def build_auth_url(app_id: str, redirect_uri: str, state: str) -> str:
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": app_id, "redirect_uri": redirect_uri, "scope": ",".join(SCOPES),
        "response_type": "code", "state": state,
    })


def read_code(path: Path, *, expected_state: str | None = None) -> str:
    """Файл с redirect-URL целиком (или только с кодом). Если в URL есть
    state, он должен совпасть с сохранённым при auth-url (защита от
    подмены ответа авторизации)."""
    raw = path.read_text(encoding="utf-8").strip()
    if "error=" in raw and "code=" not in raw:
        reason = raw.split("error=", 1)[1].split("&", 1)[0].split("#", 1)[0]
        raise SystemExit(f"Авторизация не выдана (error={reason}): доступ отклонён в окне Threads — "
                         "получите ссылку заново (auth-url), если это было случайно")
    if "state=" in raw and expected_state is not None:
        state = raw.split("state=", 1)[1].split("&", 1)[0].split("#", 1)[0]
        if state != expected_state:
            raise SystemExit("state в redirect-URL не совпадает с выданным auth-url — получите ссылку заново")
    if "code=" in raw:
        raw = raw.split("code=", 1)[1].split("&", 1)[0]
    return raw.removesuffix("#_").strip()


def _state_path(store: TokenStore) -> Path:
    return store.path.parent / "oauth_state"


def save_state(store: TokenStore, state: str) -> None:
    path = _state_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_state(store: TokenStore) -> str | None:
    path = _state_path(store)
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


async def exchange(cfg, store: TokenStore, code: str) -> TokenRecord:
    app_id, secret, redirect = _env("THREADS_APP_ID"), _env("THREADS_APP_SECRET"), _env("THREADS_REDIRECT_URI")
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(f"{cfg.api.base_url}/oauth/access_token", data={
            "client_id": app_id, "client_secret": secret, "code": code,
            "grant_type": "authorization_code", "redirect_uri": redirect,
        })
        if r.status_code != 200:
            raise SystemExit(f"Обмен кода не удался: HTTP {r.status_code} (код одноразовый и живёт 1 час)")
        short = r.json().get("access_token")
        r = await http.get(f"{cfg.api.base_url}/access_token", params={
            "grant_type": "th_exchange_token", "client_secret": secret, "access_token": short,
        })
        if r.status_code != 200:
            raise SystemExit(f"Обмен на долгоживущий токен не удался: HTTP {r.status_code}")
        data = r.json()
    now = datetime.now(timezone.utc)
    record = TokenRecord(str(data["access_token"]), now, now + timedelta(seconds=int(data["expires_in"])))
    store.save(record)
    return record


async def probe(cfg, store: TokenStore, query: str) -> None:
    async with httpx.AsyncClient() as http:
        client = ThreadsApiClient(http, cfg.api, store.current_token)
        try:
            result = await client.keyword_search(query, search_type="RECENT", limit=25)
        except ThreadsApiError as exc:
            print(f"Ошибка: {type(exc).__name__} status={exc.status} code={exc.code}")
            return
    kinds: dict[str, int] = {}
    for post in result.posts:
        kinds[post.media_type or "?"] = kinds.get(post.media_type or "?", 0) + 1
    newest = max((p.timestamp for p in result.posts), default=None)
    oldest = min((p.timestamp for p in result.posts), default=None)
    print(f"Результатов: {len(result.posts)} (сырых {result.raw_items}, пропущено {result.skipped}); "
          f"типы: {kinds}; пагинация в ответе: {'да' if result.paging_seen else 'нет'}; "
          f"диапазон: {oldest} — {newest}")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth-url")
    ex = sub.add_parser("exchange")
    ex.add_argument("--code-file", required=True)
    sub.add_parser("status")
    sub.add_parser("refresh")
    pr = sub.add_parser("probe")
    pr.add_argument("query")
    args = parser.parse_args()
    load_dotenv()
    cfg = load_threads_config(PROJECT_ROOT / "config" / "threads_directions.yaml", root=PROJECT_ROOT)
    store = TokenStore(cfg.resolve(cfg.api.token.file), env_var=cfg.api.token.env_var,
                       expires_env_var=cfg.api.token.expires_at_env_var)
    now = datetime.now(timezone.utc)
    if args.cmd == "auth-url":
        state = secrets.token_urlsafe(16)
        save_state(store, state)
        print(build_auth_url(_env("THREADS_APP_ID"), _env("THREADS_REDIRECT_URI"), state))
    elif args.cmd == "exchange":
        code = read_code(Path(args.code_file), expected_state=load_state(store))
        record = asyncio.run(exchange(cfg, store, code))
        _state_path(store).unlink(missing_ok=True)
        print("Токен сохранён:", record.describe(now))
        print(f"Код одноразовый и больше не нужен — удалите файл {args.code_file}.")
    elif args.cmd == "status":
        record = store.load(now)
        print("Токен не настроен" if record is None else record.describe(now))
    elif args.cmd == "refresh":
        record = store.load(now)
        if record is None or not record.can_refresh(now):
            raise SystemExit("Refresh невозможен: токена нет, он истёк или ему меньше 24 ч")

        async def _refresh():
            async with httpx.AsyncClient() as http:
                return await ThreadsApiClient(http, cfg.api, store.current_token).refresh_long_lived_token(record.access_token)
        token, expires_in = asyncio.run(_refresh())
        store.save(TokenRecord(token, now, now + timedelta(seconds=expires_in)))
        print("Обновлён:", store.load().describe(now))
    elif args.cmd == "probe":
        asyncio.run(probe(cfg, store, args.query))


if __name__ == "__main__":
    main()
