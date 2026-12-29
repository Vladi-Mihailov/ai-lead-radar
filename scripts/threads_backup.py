"""Резервная копия БД направления Threads (data/threads_monitor.db).

Копия делается штатным backup API SQLite (безопасно при работающем мониторе в
режиме WAL), проверяется PRAGMA integrity_check и сжимается gzip. Копии
старше --keep-days удаляются.

Приватность. В копии ссылки на публикации обнуляются у ВСЕХ карточек
(thr_opq_items.permalink): в рабочей БД ссылка живёт, только пока карточка
открыта, а копия хранится дни — иначе ссылка пережила бы закрытие карточки.
После восстановления из копии у открытых карточек не будет кнопки
«🔗 Открыть публикацию» — карточку достаточно закрыть «❌ Неактуально».
Токен доступа в копию не попадает (он восстанавливается повторной
авторизацией владельца, docs/threads/META_APP_SETUP.md).

Запуск (на сервере — таймером deploy/threads/ai-lead-radar-threads-backup.timer):
    python scripts/threads_backup.py --dest /home/leadradar/backups/threads
Проверка без записи:
    python scripts/threads_backup.py --dest <каталог> --dry-run
Восстановление (монитор остановлен):
    gunzip -c <копия>.db.gz > data/threads_monitor.db
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PREFIX = "threads_monitor-"
SUFFIX = ".db.gz"
STAMP = "%Y%m%d-%H%M%S"


def _scrub(conn: sqlite3.Connection) -> int:
    has_queue = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thr_opq_items'",
    ).fetchone()
    if not has_queue:
        return 0
    cur = conn.execute("UPDATE thr_opq_items SET permalink = NULL WHERE permalink IS NOT NULL")
    conn.commit()
    return cur.rowcount


def make_backup(db: Path, dest: Path, now: datetime) -> tuple[Path, int]:
    """Копия → проверка → обнуление ссылок → gzip. Возвращает (файл, обнулено ссылок)."""
    if not db.exists():
        raise FileNotFoundError(f"нет базы {db}")
    dest.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(dest, 0o700)
    name = f"{PREFIX}{now.strftime(STAMP)}"
    raw = dest / f".{name}.db.tmp"
    final = dest / f"{name}{SUFFIX}"
    src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError(f"integrity_check: {check}")
            scrubbed = _scrub(dst)
            dst.execute("VACUUM")
        finally:
            dst.close()
    finally:
        src.close()
    tmp_gz = dest / f".{name}{SUFFIX}.tmp"
    try:
        with raw.open("rb") as fin, gzip.open(tmp_gz, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        if os.name != "nt":
            os.chmod(tmp_gz, 0o600)
        os.replace(tmp_gz, final)
    finally:
        raw.unlink(missing_ok=True)
        tmp_gz.unlink(missing_ok=True)
    return final, scrubbed


def backups(dest: Path) -> list[tuple[datetime, Path]]:
    found = []
    for path in dest.glob(f"{PREFIX}*{SUFFIX}"):
        stamp = path.name[len(PREFIX):-len(SUFFIX)]
        try:
            found.append((datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc), path))
        except ValueError:
            continue
    return sorted(found)


def prune(dest: Path, now: datetime, keep_days: int, *, keep_min: int = 3) -> list[Path]:
    """Удалить копии старше keep_days, но всегда оставить keep_min последних."""
    items = backups(dest)
    cutoff = now - timedelta(days=keep_days)
    removable = items[:-keep_min] if keep_min else items
    removed = []
    for when, path in removable:
        if when < cutoff:
            path.unlink(missing_ok=True)
            removed.append(path)
    return removed


def main(argv: list[str] | None = None) -> int:
    from reader.threads_monitor.config import load_threads_config

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config/threads_directions.yaml")
    parser.add_argument("--dest", required=True, help="каталог копий, например /home/leadradar/backups/threads")
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--dry-run", action="store_true", help="только показать, что будет сделано")
    args = parser.parse_args(argv)
    if not 1 <= args.keep_days <= 365:
        parser.error("--keep-days: от 1 до 365")
    cfg = load_threads_config(ROOT / args.config, root=ROOT)
    db = cfg.resolve(cfg.storage.db_file)
    dest = Path(args.dest)
    now = datetime.now(timezone.utc)
    if args.dry_run:
        print(f"база: {db} ({'есть' if db.exists() else 'НЕТ'}); копии: {dest}; хранить {args.keep_days} дн.")
        print(f"сейчас копий: {len(backups(dest)) if dest.exists() else 0}")
        return 0
    path, scrubbed = make_backup(db, dest, now)
    removed = prune(dest, now, args.keep_days)
    size_kb = path.stat().st_size // 1024
    print(f"копия {path.name}: {size_kb} КБ, ссылок обнулено {scrubbed}, удалено старых {len(removed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
