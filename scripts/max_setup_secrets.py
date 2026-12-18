"""Безопасная установка токена MAX-бота на сервере (см. docs/max-bots.md).
Запускает владелец, от root, на production-сервере:

    /home/leadradar/.venv/bin/python scripts/max_setup_secrets.py tr \\
        --webhook-url https://<хост>/max/tr/webhook \\
        --ca-cert /root/russian_trusted_root_ca.pem

Что делает:
  1. Сертификат Минцифры (Russian Trusted Root CA, файл скачан владельцем с
     официальной страницы Госуслуг): показывает его SHA-256 — владелец
     сверяет отпечаток с официальным и подтверждает. Сертификат копируется в
     /etc/ai-lead-radar/max-ca-bundle.pem и используется ТОЛЬКО для TLS MAX
     API (MAX_CA_BUNDLE); системное хранилище сертификатов не меняется.
  2. Токен — скрытым вводом (на экране и в истории команд его нет).
     Проверка: GET /me — печатается только имя бота.
  3. Секрет webhook — генерируется здесь (64 hex-символа).
  4. Пишет /etc/ai-lead-radar/max-<bot>.env (root, 0600): токен, секрет,
     адрес webhook, путь к сертификату и MAX_<bot>_ENABLED=off — бот
     остаётся выключенным. Включение, подключение файла к процессу бота и
     регистрация webhook — отдельные согласованные шаги.

Токен и секрет никуда не выводятся и не передаются, кроме запроса /me к
platform-api2.max.ru.
"""

import argparse
import asyncio
import getpass
import hashlib
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.max_bot.api import DEFAULT_BASE_URL, MaxApi, MaxApiError  # noqa: E402

SECRETS_DIR = Path("/etc/ai-lead-radar")
CA_BUNDLE_PATH = SECRETS_DIR / "max-ca-bundle.pem"
_PORTS = {"tr": 8782, "ge": 8781}


def _fingerprint(pem_text: str) -> str:
    der = ssl.PEM_cert_to_DER_cert(pem_text)
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _subject(path: Path) -> str:
    try:
        out = subprocess.run(
            ["openssl", "x509", "-noout", "-subject", "-issuer", "-enddate", "-in", str(path)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "(openssl недоступен — субъект не показан)"


def _install_ca(ca_cert: Path) -> None:
    pem = ca_cert.read_text(encoding="ascii")
    if pem.count("BEGIN CERTIFICATE") != 1:
        sys.exit("В файле сертификата должен быть ровно один сертификат (PEM).")
    print(_subject(ca_cert))
    print(f"SHA-256: {_fingerprint(pem)}")
    answer = input("Отпечаток совпадает с официальным отпечатком Russian Trusted Root CA? (yes/no): ")
    if answer.strip().lower() != "yes":
        sys.exit("Сертификат не подтверждён — ничего не изменено.")
    if CA_BUNDLE_PATH.exists() and CA_BUNDLE_PATH.read_text(encoding="ascii") == pem:
        print(f"{CA_BUNDLE_PATH} уже содержит этот сертификат.")
        return
    tmp = CA_BUNDLE_PATH.with_suffix(".tmp")
    tmp.write_text(pem, encoding="ascii")
    os.chmod(tmp, 0o644)
    os.replace(tmp, CA_BUNDLE_PATH)
    print(f"Сертификат записан: {CA_BUNDLE_PATH} (только для MAX API).")


async def _check_token(token: str) -> str:
    api = MaxApi(token, base_url=DEFAULT_BASE_URL, verify=str(CA_BUNDLE_PATH))
    try:
        me = await api.get_me()
    finally:
        await api.close()
    return f"@{me.get('username')} ({me.get('first_name')})"


def _write_env(bot: str, *, token: str, secret: str, webhook_url: str) -> Path:
    prefix = f"MAX_{bot.upper()}_"
    path = SECRETS_DIR / f"max-{bot}.env"
    lines = [
        "# MAX-бот: создан scripts/max_setup_secrets.py. Не копировать и не пересылать.",
        f"{prefix}ENABLED=off",
        f"{prefix}BOT_TOKEN={token}",
        f"{prefix}WEBHOOK_SECRET={secret}",
        f"{prefix}WEBHOOK_URL={webhook_url}",
        f"{prefix}WEBHOOK_HOST=127.0.0.1",
        f"{prefix}WEBHOOK_PORT={_PORTS[bot]}",
        f"{prefix}ACCESS=allowlist",
        f"MAX_CA_BUNDLE={CA_BUNDLE_PATH}",
        "",
    ]
    old_umask = os.umask(0o077)
    try:
        fd, tmp_name = tempfile.mkstemp(dir=SECRETS_DIR, prefix=f".max-{bot}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        os.chmod(tmp_name, 0o600)
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".prev"))
            os.chmod(path.with_name(path.name + ".prev"), 0o600)
        os.replace(tmp_name, path)
    finally:
        os.umask(old_umask)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bot", choices=["tr", "ge"])
    parser.add_argument("--webhook-url", required=True)
    parser.add_argument("--ca-cert", required=True, type=Path, help="PEM Russian Trusted Root CA")
    args = parser.parse_args()
    if getattr(os, "geteuid", lambda: -1)() != 0:
        sys.exit("Запускать от root: файл секретов доступен только root.")
    if not args.webhook_url.startswith("https://") or not args.webhook_url.endswith(f"/max/{args.bot}/webhook"):
        sys.exit(f"Адрес webhook: https://<хост>/max/{args.bot}/webhook")
    SECRETS_DIR.mkdir(mode=0o755, exist_ok=True)

    _install_ca(args.ca_cert)
    token = getpass.getpass("Токен MAX-бота (ввод скрыт): ").strip()
    if not token:
        sys.exit("Токен пуст — ничего не записано.")
    try:
        name = asyncio.run(_check_token(token))
    except MaxApiError as exc:
        sys.exit(f"MAX не принял токен или недоступен: status={exc.status} code={exc.code} — ничего не записано.")
    print(f"Токен принят MAX: бот {name}")
    path = _write_env(args.bot, token=token, secret=secrets.token_hex(32), webhook_url=args.webhook_url)
    print(f"Записано: {path} (root, 0600). MAX-бот пока ВЫКЛЮЧЕН (MAX_{args.bot.upper()}_ENABLED=off).")


if __name__ == "__main__":
    main()
