"""Refuse to start staging when the database path is missing, relative, or production."""

import os
from pathlib import Path

from core.phase1_foundation import is_production_database, production_database_path


class StagingDatabaseRefused(RuntimeError):
    """The staging process was pointed at an unsafe database path."""


def resolve_staging_database(db_path):
    """Return the absolute staging database path.

    A relative path is refused. The working directory is never treated as a
    database location, so ``store.db`` in the current folder cannot be selected
    by accident.
    """
    raw = str(db_path or "").strip()
    if not raw:
        raise StagingDatabaseRefused("STORE_DB_PATH is required and must be an absolute staging database path.")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise StagingDatabaseRefused("STORE_DB_PATH must be absolute. A working-directory path is not accepted.")
    resolved = candidate.resolve()
    production = production_database_path().resolve()
    if resolved == production or is_production_database(resolved):
        raise StagingDatabaseRefused("Refusing to start staging against the production database.")
    parent = resolved.parent
    if not parent.exists() or not parent.is_dir():
        raise StagingDatabaseRefused("The staging database directory does not exist.")
    return str(resolved)


def staging_database_from_environment():
    return resolve_staging_database(os.environ.get("STORE_DB_PATH"))
