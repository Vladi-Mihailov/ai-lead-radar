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
    python -m reader.threads_monitor.oauth_cli access-check [--langs ru,ka,en]
        — запросы направления RU/KA/EN: «всего / свои / чужие» по сверке с
          GET /me/threads. Публичный поиск подтверждается только чужими
          публикациями в выдаче, не HTTP 200.

Секреты: THREADS_APP_ID, THREADS_APP_SECRET, THREADS_REDIRECT_URI — из .env.
Код авторизации передаётся файлом (не аргументом командной строки и не в
чат): он одноразовый и живёт 1 час.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
from dataclasses import dataclass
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
        first = json.loads(r.text, parse_int=str)        # user_id — число, теряющее точность в float
        short = first.get("access_token")
        owner = str(first.get("user_id") or "")
        r = await http.get(f"{cfg.api.base_url}/access_token", params={
            "grant_type": "th_exchange_token", "client_secret": secret, "access_token": short,
        })
        if r.status_code != 200:
            raise SystemExit(f"Обмен на долгоживущий токен не удался: HTTP {r.status_code}")
        data = r.json()
    now = datetime.now(timezone.utc)
    record = TokenRecord(str(data["access_token"]), now, now + timedelta(seconds=int(data["expires_in"])))
    store.save(record)
    save_owner(store, owner)
    return record


def save_owner(store: TokenStore, owner: str) -> None:
    """app-scoped id владельца токена — для сверки в callbacks отзыва
    (meta_callbacks): не персональные данные третьих лиц, только свой id."""
    path = store.path.parent / "token_owner"
    if not owner:
        path.unlink(missing_ok=True)
        return
    path.write_text(owner, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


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


@dataclass
class AccessRow:
    lang: str
    query: str
    search_type: str
    total: int = 0
    own: int = 0
    foreign: int = 0          # подтверждённо чужие: не ответ и нет в ПОЛНОМ списке своих
    unverified: int = 0       # нельзя отличить от своих (ответ или список своих неполный)
    usage_percent: float | None = None
    error: str = ""


def classify_hits(hits: list[tuple[str, bool | None]], own: set[str], own_complete: bool) -> tuple[int, int, int]:
    """(свои, чужие, не проверено). hits — (id, is_own): is_own получен
    сравнением owner.id со своим id (True — своя, в т.ч. свой ответ; False —
    чужая). Если он неизвестен, чужой считается только публикация, которой
    нет в ПОЛНОМ списке своих (/me/threads)."""
    mine = foreign = unverified = 0
    for post_id, is_own in hits:
        if is_own is True or (is_own is None and post_id in own):
            mine += 1
        elif is_own is False or (own_complete and post_id not in own):
            foreign += 1
        else:
            unverified += 1
    return mine, foreign, unverified


def access_verdict(rows: list[AccessRow], own_count: int, own_complete: bool = True) -> str:
    """Вывод по фактам выдачи, НЕ по HTTP 200: публичный поиск считается
    доступным, только если в выдаче есть подтверждённо чужие публикации."""
    if any(r.foreign for r in rows):
        n = sum(1 for r in rows if r.foreign)
        return f"🟢 Публичный поиск доступен: подтверждённо чужие публикации есть в {n} из {len(rows)} ответов."
    if not any(r.total for r in rows):
        ok = sum(1 for r in rows if not r.error)
        return (f"🟡 Публичный поиск НЕ подтверждён: {ok} успешных ответов, все пустые. До одобрения "
                f"threads_keyword_search Meta ищет только по своим публикациям (своих: {own_count}); пустой ответ "
                "может означать и чувствительное слово.")
    if any(r.unverified for r in rows):
        why = "список своих публикаций прочитан не полностью" if not own_complete else "в выдаче только ответы"
        return (f"🟡 Публичный поиск НЕ подтверждён: есть публикации, которые нельзя отличить от своих ({why}). "
                "Проверьте с другим запросом или после одобрения.")
    return ("🟡 Публичный поиск НЕ подтверждён: в выдаче только собственные публикации "
            "(ожидаемо до App Review).")


async def access_check(cfg, store: TokenStore, queries: list[tuple[str, str]], *,
                       search_types: tuple[str, ...] = ("RECENT", "TOP"), limit: int = 25):
    """Пробные keyword_search по запросам направления: запрашиваются только
    поля id и owner (owner.id лишь сравнивается со своим id; без текста и
    ссылок); наружу — только счётчики.
    Возвращает (свои id, список своих полный?, строки)."""
    from reader.threads_monitor.api_client import ThreadsRateLimited
    rows: list[AccessRow] = []
    async with httpx.AsyncClient() as http:
        client = ThreadsApiClient(http, cfg.api, store.current_token)
        try:
            own, own_complete = await client.own_posts_scan(max_pages=20)
        except ThreadsApiError as exc:
            raise SystemExit(f"Не удалось прочитать свои публикации (GET /me/threads): "
                             f"{type(exc).__name__} status={exc.status} code={exc.code}") from None
        for lang, query in queries:
            for st in search_types:
                row = AccessRow(lang, query, st)
                rows.append(row)
                try:
                    hits, usage = await client.search_ids(query, search_type=st, limit=limit)
                except ThreadsRateLimited as exc:
                    row.error = f"rate limit (retry_after={exc.retry_after})"
                    return own, own_complete, rows
                except ThreadsApiError as exc:
                    row.error = f"{type(exc).__name__} status={exc.status} code={exc.code}"
                    continue
                unique = list(dict(hits).items())
                row.total = len(unique)
                row.own, row.foreign, row.unverified = classify_hits(unique, own, own_complete)
                row.usage_percent = usage
    return own, own_complete, rows


def direction_queries(cfg, direction_id: str) -> list[tuple[str, str]]:
    from reader.threads_monitor.lexicon import load_lexicon
    from reader.threads_monitor.planner import product_query_texts
    d = cfg.direction(direction_id)
    if d is None:
        raise SystemExit(f"Направление {direction_id} не найдено")
    items = list(d.all_priority_queries()) + list(d.all_queries())
    if d.include_product_queries and d.lexicon_file:
        items += product_query_texts(load_lexicon(cfg.resolve(d.lexicon_file)))
    seen, out = set(), []
    for lang, text in items:
        if text.casefold() not in seen:
            seen.add(text.casefold())
            out.append((lang, text))
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth-url")
    ex = sub.add_parser("exchange")
    ex.add_argument("--code-file", required=True)
    sub.add_parser("status")
    rf = sub.add_parser("refresh")
    rf.add_argument("--if-due", action="store_true",
                    help="только если до истечения ≤ api.token.refresh_when_days_left (запасной таймер)")
    pr = sub.add_parser("probe")
    pr.add_argument("query")
    ac = sub.add_parser("access-check", help="есть ли поиск по чужим публичным публикациям (только счётчики)")
    ac.add_argument("--direction", default="medicine_tbilisi")
    ac.add_argument("--langs", default="ru,ka,en")
    ac.add_argument("--max-queries", type=int, default=12, help="запросов на язык (каждый = 1–2 вызова API)")
    ac.add_argument("--types", default="RECENT,TOP")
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
        code_path = Path(args.code_file).resolve()
        if code_path == (store.path.parent / "oauth_code.txt").resolve():
            code_path.unlink(missing_ok=True)          # файл создал /threads/oauth/callback
        else:
            print(f"Код одноразовый и больше не нужен — удалите файл {args.code_file}.")
    elif args.cmd == "status":
        record = store.load(now)
        print("Токен не настроен" if record is None else record.describe(now))
    elif args.cmd == "refresh":
        record = store.load(now)
        if (getattr(args, "if_due", False) and record is not None and not record.expired(now)
                and record.days_left(now) > cfg.api.token.refresh_when_days_left):
            print(f"Продление не требуется: {record.describe(now)}")
            return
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
    elif args.cmd == "access-check":
        langs = [x.strip() for x in args.langs.split(",") if x.strip()]
        picked: list[tuple[str, str]] = []
        for lang in langs:
            picked += [q for q in direction_queries(cfg, args.direction) if q[0] == lang][:args.max_queries]
        types = tuple(t.strip().upper() for t in args.types.split(",") if t.strip())
        own, own_complete, rows = asyncio.run(access_check(cfg, store, picked, search_types=types))
        print(f"Своих публикаций верхнего уровня (GET /me/threads): {len(own)}"
              + ("" if own_complete else " — список НЕ полный (>2000)"))
        print("язык | тип | всего | свои | чужие | не проверено | usage% | запрос")
        for r in rows:
            usage = "—" if r.usage_percent is None else f"{r.usage_percent:g}"
            tail = f"  ⚠️ {r.error}" if r.error else ""
            print(f"{r.lang} | {r.search_type} | {r.total} | {r.own} | {r.foreign} | {r.unverified} | {usage} | "
                  f"{r.query}{tail}")
        print(access_verdict(rows, len(own), own_complete))
        print(f"Вызовов keyword_search: {sum(1 for r in rows if not r.error)} (лимит Meta 2200 за 24 ч; "
              "пустые ответы не считаются).")


if __name__ == "__main__":
    main()
