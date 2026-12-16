"""Authorized schema-only deployment for versions 19 through 26.

``init_db`` does not call this module. ``migrate_database`` and the later
``migrate_*`` functions still refuse the production file and any other database
inside the repository. This entry point is the only path that may change the
production file, and only after a matching authorization phrase, a maintenance
acknowledgement, and a backup whose contents match the target.

The migration adds nullable columns and empty tables. It does not post opening
balances, enable decimal posting, or rewrite stock, cost, selling price, or
invoice lines. Products with no inventory origin are labeled LEGACY.
"""

import sqlite3
from pathlib import Path

from core.phase1_foundation import (
    is_production_database,
    migration_target_refused,
    production_database_path,
)

AUTHORIZATION_PHRASE = "AUTHORIZE-PRODUCTION-SCHEMA-19-26"
SCHEMA_VERSIONS = (19, 20, 21, 22, 23, 24, 25, 26)


class SchemaDeploymentRefused(RuntimeError):
    """The authorized schema deployment refused to open or change the target."""


def deploy_authorized_schema(db_path, backup_path, authorization, maintenance_window=False):
    """Apply missing schema versions 19-26. Startup must not call this."""
    if authorization != AUTHORIZATION_PHRASE:
        raise SchemaDeploymentRefused("Production schema deployment requires the explicit authorization phrase.")
    if maintenance_window is not True:
        raise SchemaDeploymentRefused("Production schema deployment requires an acknowledged maintenance window.")
    target = Path(db_path).expanduser().resolve()
    backup = Path(backup_path).expanduser().resolve()
    if migration_target_refused(target) and not is_production_database(target):
        raise SchemaDeploymentRefused("A renamed database inside the repository is not a migration target.")
    if not target.is_file():
        raise SchemaDeploymentRefused("The target database file does not exist.")
    if backup == target:
        raise SchemaDeploymentRefused("The backup must be a different file from the database being migrated.")
    if not backup.is_file():
        raise SchemaDeploymentRefused("The verified backup file does not exist.")
    _refuse_sidecars(target)
    _refuse_sidecars(backup)
    if _integrity(backup) != "ok":
        raise SchemaDeploymentRefused("The backup failed integrity_check.")
    if _integrity(target) != "ok":
        raise SchemaDeploymentRefused("The target database failed integrity_check.")
    before_identity = _business_identity(target)
    backup_identity = _business_identity(backup)
    if not _backup_matches(before_identity, backup_identity):
        raise SchemaDeploymentRefused("The backup does not match the target database.")
    before_versions = list(before_identity["versions"])
    connection = sqlite3.connect(target, timeout=1)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise SchemaDeploymentRefused("The database is locked. Stop the application before migrating.") from exc
        cursor = connection.cursor()
        present = _versions(cursor)
        _apply_missing(cursor, present)
        after_versions = _versions(cursor)
        _record_deployment(cursor, backup, before_versions, after_versions)
        after_identity = _business_identity_from_cursor(cursor)
        if _preserved(before_identity, after_identity) is False:
            connection.rollback()
            raise SchemaDeploymentRefused("The migration would have changed stock, prices, invoices, or accounts.")
        if _opening_rows(cursor) != before_identity["opening_rows"]:
            connection.rollback()
            raise SchemaDeploymentRefused("The migration would have created opening balances.")
        if _decimal_values_present(cursor):
            connection.rollback()
            raise SchemaDeploymentRefused("The migration would have stored decimal stock or average cost.")
        connection.commit()
    except SchemaDeploymentRefused:
        raise
    except Exception as exc:
        connection.rollback()
        raise SchemaDeploymentRefused("The schema deployment failed and was rolled back.") from exc
    finally:
        connection.close()
    if _integrity(target) != "ok":
        raise SchemaDeploymentRefused("The database failed integrity_check after migration.")
    return {
        "target": str(target),
        "backup": str(backup),
        "production_target": is_production_database(target),
        "versions_before": before_versions,
        "versions_after": _business_identity(target)["versions"],
        "applied_versions": [version for version in SCHEMA_VERSIONS if version not in before_versions],
        "cutover_state": _business_identity(target)["cutover_state"],
        "decimal_posting_enabled": False,
    }


def _apply_missing(cursor, present):
    from core.cutover import apply_cutover_control
    from core.phase1_foundation import apply_phase1
    from core.phase3_purchasing import apply_phase3
    from core.phase4_sales import apply_phase4
    from core.phase5_operations import apply_phase5
    from core.phase6_catalog import apply_phase6
    from core.phase8_configuration import apply_phase8

    if 19 not in present:
        apply_phase1(cursor)
    if 20 not in present or 21 not in present:
        apply_phase3(cursor)
    if 22 not in present:
        apply_phase4(cursor)
    if 23 not in present:
        apply_cutover_control(cursor)
    if 24 not in present:
        apply_phase5(cursor)
    if 25 not in present:
        apply_phase6(cursor)
    if 26 not in present:
        apply_phase8(cursor)


def _record_deployment(cursor, backup, before_versions, after_versions):
    if not _table_exists(cursor, "cutover_control"):
        return
    note = (
        f"Schema versions {list(before_versions)} -> {list(after_versions)}. "
        "Decimal posting was not enabled and no opening balance was posted."
    )
    cursor.execute(
        """
        UPDATE cutover_control
        SET backup_reference=?, backup_verified_at=datetime('now'), notes=?
        WHERE id=1 AND state='LEGACY_ACTIVE'
        """,
        (str(backup), note),
    )


def _refuse_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(path) + suffix).exists():
            raise SchemaDeploymentRefused(f"SQLite sidecar files are present for {path.name}. Stop the application first.")


def _integrity(path):
    connection = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return row[0] if row else ""
    except sqlite3.DatabaseError:
        return "not a database"
    finally:
        connection.close()


def _readonly_uri(path):
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _business_identity(path):
    connection = sqlite3.connect(_readonly_uri(path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return _business_identity_from_cursor(connection.cursor())
    finally:
        connection.close()


def _business_identity_from_cursor(cursor):
    identity = {
        "versions": _versions(cursor),
        "products": _rows(
            cursor,
            "products",
            "SELECT id, sku, name, category_id, cost_price, selling_price, stock_quantity FROM products ORDER BY id",
        ),
        "categories": _rows(cursor, "categories", "SELECT id, name, description FROM categories ORDER BY id"),
        "sales": _rows(cursor, "sales", "SELECT id, customer_id, total_amount, discount, tax_amount FROM sales ORDER BY id"),
        "sale_items": _rows(
            cursor,
            "sale_items",
            "SELECT id, sale_id, product_id, quantity, unit_price, subtotal FROM sale_items ORDER BY id",
        ),
        "sale_returns": _rows(cursor, "sale_returns", "SELECT id, original_sale_id, refund_method FROM sale_returns ORDER BY id"),
        "sale_return_items": _rows(
            cursor,
            "sale_return_items",
            "SELECT id, return_id, product_id, quantity, unit_price, subtotal FROM sale_return_items ORDER BY id",
        ),
        "purchase_orders": _rows(
            cursor,
            "purchase_orders",
            "SELECT id, supplier_id, total_cost, status FROM purchase_orders ORDER BY id",
        ),
        "purchase_order_items": _rows(
            cursor,
            "purchase_order_items",
            "SELECT id, po_id, product_id, quantity, unit_cost FROM purchase_order_items ORDER BY id",
        ),
        "users": _rows(cursor, "users", "SELECT id, username, password_hash, role, is_active FROM users ORDER BY id"),
        "sessions": _count(cursor, "auth_sessions"),
        "opening_rows": _count(cursor, "opening_balances"),
        "cutover_state": _cutover_state(cursor),
    }
    return identity


def _preserved(before, after):
    for key in (
        "products",
        "categories",
        "sales",
        "sale_items",
        "sale_returns",
        "sale_return_items",
        "purchase_orders",
        "purchase_order_items",
        "users",
        "sessions",
    ):
        if before[key] != after[key]:
            return False
    return True


def _backup_matches(target_identity, backup_identity):
    """The backup must carry the same business rows. Its schema may be older."""
    if not _preserved(backup_identity, target_identity):
        return False
    return set(backup_identity["versions"]).issubset(set(target_identity["versions"]))


def _versions(cursor):
    if not _table_exists(cursor, "schema_migrations"):
        return []
    cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
    return [row[0] for row in cursor.fetchall()]


def _rows(cursor, table_name, sql):
    if not _table_exists(cursor, table_name):
        return []
    return [tuple(row) for row in cursor.execute(sql)]


def _count(cursor, table_name):
    if not _table_exists(cursor, table_name):
        return 0
    return cursor.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]


def _cutover_state(cursor):
    if not _table_exists(cursor, "cutover_control"):
        return None
    row = cursor.execute("SELECT state FROM cutover_control WHERE id=1").fetchone()
    return row[0] if row else None


def _opening_rows(cursor):
    return _count(cursor, "opening_balances")


def _decimal_values_present(cursor):
    if not _table_exists(cursor, "products"):
        return False
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(products)")}
    if "stock_quantity_decimal" not in columns or "average_cost" not in columns:
        return False
    row = cursor.execute(
        "SELECT 1 FROM products WHERE stock_quantity_decimal IS NOT NULL OR average_cost IS NOT NULL LIMIT 1"
    ).fetchone()
    return row is not None


def _table_exists(cursor, table_name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def production_path_for_reports():
    return production_database_path()
