"""Prepare a temporary staging database. This module never receives the production path."""

import os
import sqlite3

from core.auth import seed_default_users
from core.cutover import current_cutover_state, freeze_legacy_stock, verify_cutover_backup
from core.db import init_db
from staging.guard import resolve_staging_database


def _backup_file(db_path):
    source = sqlite3.connect(db_path)
    backup_path = db_path + ".backup"
    target = sqlite3.connect(backup_path)
    try:
        with target:
            source.backup(target)
    finally:
        source.close()
        target.close()
    return backup_path


def _ensure_walk_in_customer(db_path):
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute("SELECT id FROM customers WHERE name LIKE ?", ("%عميل عام%",)).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO customers (name, phone, email, loyalty_points) VALUES (?, ?, ?, ?)",
                ("عميل عام (نقدي)", "غير محدد", "N/A", 0),
            )
            connection.commit()
    finally:
        connection.close()


def prepare_staging_database(db_path, mode):
    """Initialize development migrations and, when asked, move a temp database to one cutover state."""
    resolved = resolve_staging_database(db_path)
    requested = str(mode or "legacy").strip().lower()
    if requested == "existing" and not os.path.exists(resolved):
        raise RuntimeError("The existing staging database is missing.")
    init_db(resolved, seed_sample_data=False)
    seed_default_users(resolved)
    _ensure_walk_in_customer(resolved)
    if requested in {"existing", "legacy"}:
        return resolved
    backup = _backup_file(resolved)
    verified = verify_cutover_backup(resolved, backup, "staging")
    if not verified[0]:
        raise RuntimeError(verified[1])
    frozen = freeze_legacy_stock(resolved, "staging")
    if not frozen[0]:
        raise RuntimeError(frozen[1])
    if requested == "frozen":
        return resolved
    if requested != "decimal":
        raise RuntimeError("Staging bootstrap mode must be legacy, frozen, or decimal.")
    from core.cutover import activate_decimal_cutover

    activated = activate_decimal_cutover(resolved, "staging")
    if not activated[0] and current_cutover_state(resolved) != "DECIMAL_ACTIVE":
        raise RuntimeError(activated[1])
    return resolved


def bootstrap_from_environment():
    mode = os.environ.get("STAGING_BOOTSTRAP", "legacy")
    return prepare_staging_database(os.environ["STORE_DB_PATH"], mode)
