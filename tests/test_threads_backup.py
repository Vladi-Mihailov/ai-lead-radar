"""Резервная копия БД Threads: целостность, обнуление ссылок на публикации
(в рабочей БД они живут только у открытых карточек), отсутствие токена,
ротация с минимальным запасом. БД — временные."""

import gzip
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import threads_backup as tb  # noqa: E402

from reader.threads_monitor import operator_queue as oq  # noqa: E402
from reader.threads_monitor.storage import ThreadsRepository  # noqa: E402

NOW = datetime(2026, 12, 28, 3, 40, tzinfo=timezone.utc)


def _db_with_open_card(tmp_path) -> Path:
    path = tmp_path / "threads_monitor.db"
    repo = ThreadsRepository(path)
    store = oq.OperatorQueueStore(repo.conn, demo=True)
    item_id = store.enqueue(
        direction="medicine_tbilisi", post_fp="fp1", category="PURCHASE", geo="TBILISI_CONFIRMED",
        posted_at=NOW - timedelta(minutes=5), now=NOW, permalink="https://threads.demo.invalid/post/DEMO-001",
    )
    assert store.get(item_id).permalink
    repo.close()
    return path


def _restore(gz: Path, tmp_path) -> sqlite3.Connection:
    out = tmp_path / "restored.db"
    out.write_bytes(gzip.decompress(gz.read_bytes()))
    return sqlite3.connect(out)


def test_backup_is_valid_and_scrubs_links(tmp_path):
    db = _db_with_open_card(tmp_path)
    path, scrubbed = tb.make_backup(db, tmp_path / "bk", NOW)
    assert path.name == "threads_monitor-20261228-034000.db.gz" and scrubbed == 1
    conn = _restore(path, tmp_path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*), COUNT(permalink) FROM thr_opq_items").fetchone() == (1, 0)
        assert conn.execute("SELECT status FROM thr_opq_items").fetchone()[0] == "new"
    finally:
        conn.close()
    src = sqlite3.connect(db)  # рабочая БД не изменена
    assert src.execute("SELECT COUNT(permalink) FROM thr_opq_items").fetchone()[0] == 1
    src.close()
    assert not list((tmp_path / "bk").glob(".*"))  # временных файлов не осталось


def test_backup_without_queue_tables_and_missing_db(tmp_path):
    db = tmp_path / "threads_monitor.db"
    ThreadsRepository(db).close()
    path, scrubbed = tb.make_backup(db, tmp_path / "bk", NOW)
    assert scrubbed == 0 and path.exists()
    try:
        tb.make_backup(tmp_path / "nope.db", tmp_path / "bk", NOW)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("ожидалась ошибка: базы нет")


def test_prune_keeps_recent_and_minimum(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    for days in (40, 30, 20, 15, 2, 1):
        stamp = (NOW - timedelta(days=days)).strftime(tb.STAMP)
        (dest / f"{tb.PREFIX}{stamp}{tb.SUFFIX}").write_bytes(b"x")
    (dest / "other.txt").write_text("keep")
    removed = tb.prune(dest, NOW, 14)
    assert len(removed) == 3  # 40, 30, 20 дней; 15-дневная — в числе трёх последних
    left = [p.name for _, p in tb.backups(dest)]
    assert len(left) == 3 and (dest / "other.txt").exists()
    # даже если все копии старые, последние keep_min остаются
    removed = tb.prune(dest, NOW + timedelta(days=100), 14)
    assert len(tb.backups(dest)) == 3 and removed == []
