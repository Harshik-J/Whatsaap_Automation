"""Verified SQLite snapshots. Manual snapshots and migration copies are retained."""
import os
import sqlite3
from contextlib import closing
from uuid import uuid4

import store


def backup(automatic=False):
    folder = store.ROOT / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    prefix = "daily" if automatic else "shop"
    suffix = "" if automatic else "-" + uuid4().hex[:8]
    path = folder / f"{prefix}-{store.today()}{suffix}.sqlite3"
    temp = folder / f".{uuid4().hex}.partial"
    try:
        with store.database() as db, closing(sqlite3.connect(temp)) as dest:
            db.backup(dest, pages=256)
            if dest.execute("pragma integrity_check").fetchone()[0] != "ok":
                raise ValueError("Backup failed its database integrity check.")
            if dest.execute("pragma foreign_key_check").fetchone():
                raise ValueError("Backup contains inconsistent references.")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    if automatic:
        snapshots = sorted(folder.glob("daily-????-??-??.sqlite3"))
        for previous in snapshots[:-7]:
            previous.unlink()
    return path
