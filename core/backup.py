"""Automatic database backups.

One file is kept per day. It is refreshed at startup, every hour, and at a
clean shutdown, so a power cut loses at most the last hour. A copy that fails
SQLite's integrity check never replaces a good one.
"""

import logging
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

KEEP_DAYS = 30
INTERVAL_SECONDS = 3600
_DAILY_NAME = re.compile(r"store_\d{4}-\d{2}-\d{2}\.db")
_lock = threading.Lock()
_last_error = {}
logger = logging.getLogger("store.backup")


def backup_directory(db_path):
    """Return the backup folder, or None when automatic backups are off."""
    configured = os.environ.get("STORE_BACKUP_DIR", "").strip()
    if configured:
        return Path(configured)
    if os.environ.get("STORE_RUNTIME") == "local-production":
        return Path(db_path).resolve().parent / "backups"
    return None


def extra_directory():
    configured = os.environ.get("STORE_BACKUP_EXTRA_DIR", "").strip()
    return Path(configured) if configured else None


def copy_database(source, target):
    """Copy a live database, check the copy, then put it in place."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        origin = sqlite3.connect(f"{Path(source).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        copy = sqlite3.connect(partial)
        try:
            origin.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
            result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            copy.close()
            origin.close()
        if result != "ok":
            raise sqlite3.DatabaseError(f"backup integrity check: {result}")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def _daily_files(directory):
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if _DAILY_NAME.fullmatch(path.name))


def _prune(directory):
    for path in _daily_files(directory)[:-KEEP_DAYS]:
        path.unlink(missing_ok=True)


def run_backup(db_path):
    """Refresh today's backup. Returns (ok, status) and never raises to the caller."""
    directory = backup_directory(db_path)
    if directory is None:
        return False, backup_status(db_path)
    key = str(db_path)
    with _lock:
        try:
            target = copy_database(db_path, directory / f"store_{datetime.now():%Y-%m-%d}.db")
            _prune(directory)
            _last_error.pop(key, None)
        except (OSError, sqlite3.Error) as error:
            logger.error("Backup failed: %s", error)
            _last_error[key] = "تعذر إنشاء النسخة الاحتياطية. راجع المساحة على القرص."
            return False, backup_status(db_path)
        extra = extra_directory()
        if extra is not None:
            try:
                extra.mkdir(parents=True, exist_ok=True)
                partial = extra / (target.name + ".partial")
                shutil.copyfile(target, partial)
                os.replace(partial, extra / target.name)
                _prune(extra)
            except OSError as error:
                logger.warning("Second backup copy failed: %s", error)
                _last_error[key] = "النسخة الأساسية تمت، لكن النسخة الثانية فشلت. تأكد أن الفلاشة موصلة."
    return True, backup_status(db_path)


def backup_status(db_path):
    directory = backup_directory(db_path)
    if directory is None:
        return {"enabled": False, "directory": None, "extra_directory": None, "last_backup_at": None, "count": 0, "error": None}
    files = _daily_files(directory)
    extra = extra_directory()
    return {
        "enabled": True,
        "directory": str(directory),
        "extra_directory": str(extra) if extra else None,
        "last_backup_at": f"{datetime.fromtimestamp(files[-1].stat().st_mtime):%Y-%m-%d %H:%M}" if files else None,
        "count": len(files),
        "error": _last_error.get(str(db_path)),
    }


class BackupSchedule:
    """Back up now, then hourly, until stopped. Stopping takes one last backup."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="store-backup", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        run_backup(self.db_path)
        while not self._stop.wait(INTERVAL_SECONDS):
            run_backup(self.db_path)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=60)
        run_backup(self.db_path)
