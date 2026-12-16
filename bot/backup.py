"""Backup and restore of the bot database (T19).

A backup is taken with SQLite's own backup API, so it is consistent even while the
bot is writing (WAL mode). Each backup gets a SHA-256 sidecar file. A restore
checks the hash and PRAGMA integrity_check before touching the live database,
and refuses to overwrite a database unless told to.
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path


class BackupError(Exception):
    pass


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _integrity(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def backup(src_db, dest_dir, stamp: datetime):
    """Copy src_db to dest_dir/bot-YYYYMMDD-HHMMSS.db and write a .sha256 file beside it."""
    src = Path(src_db)
    if not src.exists():
        raise BackupError(f"no database at {src}")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"bot-{stamp.strftime('%Y%m%d-%H%M%S')}.db"
    if out.exists():
        raise BackupError(f"{out.name} already exists; wait a second and retry")
    source = sqlite3.connect(str(src))
    target = sqlite3.connect(str(out))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    if not _integrity(out):
        out.unlink()
        raise BackupError("the copy failed the integrity check and was removed")
    digest = _sha256(out)
    (out.parent / (out.name + ".sha256")).write_text(f"{digest}  {out.name}\n")
    return out


def verify(backup_file):
    """True when the backup's hash matches its sidecar and the database is intact."""
    p = Path(backup_file)
    side = p.parent / (p.name + ".sha256")
    if not p.exists() or not side.exists():
        return False
    recorded = side.read_text().split()[0]
    return recorded == _sha256(p) and _integrity(p)


def restore(backup_file, live_db, force=False):
    """Replace live_db with a verified backup. Refuses without force if live_db exists."""
    p = Path(backup_file)
    if not verify(p):
        raise BackupError("the backup failed verification (hash or integrity): not restored")
    live = Path(live_db)
    if live.exists() and not force:
        raise BackupError("the live database exists; pass force=True to replace it")
    for suffix in ("-wal", "-shm"):
        side = Path(str(live) + suffix)
        if side.exists():
            side.unlink()
    source = sqlite3.connect(str(p))
    target = sqlite3.connect(str(live))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    if not _integrity(live):
        raise BackupError("the restored database failed the integrity check")
    return live


def prune(dest_dir, now, keep_days=30):
    """Delete backups (and their sidecars) older than keep_days, by the time in their name.
    Files that do not match the backup name are left alone. Returns the names removed."""
    from datetime import timedelta
    dest = Path(dest_dir)
    if not dest.exists():
        return []
    removed = []
    cutoff = now - timedelta(days=keep_days)
    for f in sorted(dest.glob("bot-*.db")):
        try:
            stamp = datetime.strptime(f.stem[len("bot-"):], "%Y%m%d-%H%M%S").replace(tzinfo=cutoff.tzinfo)
        except ValueError:
            continue
        if stamp < cutoff:
            f.unlink()
            side = f.parent / (f.name + ".sha256")
            if side.exists():
                side.unlink()
            removed.append(f.name)
    return removed
