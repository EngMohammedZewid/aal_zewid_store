"""Persistent cutover state for decimal inventory.

The operational state lives in ``cutover_control``, not in Python flags.
Development databases start at ``LEGACY_ACTIVE``. Production ``store.db`` never
receives this table and keeps the legacy stock writers.

States
------
LEGACY_ACTIVE
    Integer stock writers are allowed. Decimal sales, receipts, returns, and
    opening posts are rejected. Opening preparation is allowed and does not
    change either stock column.
CUTOVER_FROZEN
    Legacy stock writers are rejected. Approved opening balances may be posted.
    Decimal sales and receipts stay rejected.
DECIMAL_ACTIVE
    Decimal stock is the authoritative balance. Decimal posting also requires
    the feature flags to agree. Legacy stock writers stay rejected. Opening
    posts are rejected.

Fail closed when a development database has a missing or unreadable state.
"""

import os
import sqlite3

from core.phase1_foundation import is_production_database

CUTOVER_VERSION = 23
CUTOVER_DESCRIPTION = (
    "Cutover control state and opening preparation status. "
    "No stock, price, average, or invoice values were filled."
)
LEGACY_ACTIVE = "LEGACY_ACTIVE"
CUTOVER_FROZEN = "CUTOVER_FROZEN"
DECIMAL_ACTIVE = "DECIMAL_ACTIVE"
KNOWN_STATES = (LEGACY_ACTIVE, CUTOVER_FROZEN, DECIMAL_ACTIVE)
PREPARED = "PENDING"
APPROVED = "APPROVED"
STALE = "STALE"
POSTED = "POSTED"


def apply_cutover_control(cursor):
    """Add the cutover row and opening preparation columns. No balances are posted."""
    if not _table_exists(cursor, "schema_migrations"):
        return
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS cutover_control (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            backup_reference TEXT,
            backup_verified_at TEXT,
            state_changed_at TEXT NOT NULL,
            state_changed_by TEXT,
            notes TEXT
        )
        """
    )
    cursor.execute(
        """
        INSERT OR IGNORE INTO cutover_control (id, state, state_changed_at)
        VALUES (1, ?, datetime('now'))
        """,
        (LEGACY_ACTIVE,),
    )
    if _table_exists(cursor, "opening_balances"):
        _add_column(cursor, "opening_balances", "preparation_status", "TEXT")
        _add_column(cursor, "opening_balances", "legacy_stock_snapshot", "INTEGER")
        _add_column(cursor, "opening_balances", "approved_at", "TEXT")
        _add_column(cursor, "opening_balances", "posted_at", "TEXT")
        _add_column(cursor, "opening_balances", "prepare_posting_key", "TEXT")
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (CUTOVER_VERSION, CUTOVER_DESCRIPTION),
    )


def migrate_cutover_control(db_path):
    """Apply the cutover migration. A repository database is refused before the file is opened."""
    from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for cutover control.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_cutover_control(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def legacy_write_refusal(cursor, db_path):
    """Return an error when this transaction must not change legacy stock.

    Production has no cutover table and remains a legacy-only database.
    Any other missing or unreadable state fails closed.
    """
    if is_production_database(db_path):
        return None
    state, error = _locked_state(cursor)
    if error is not None:
        return error
    if state != LEGACY_ACTIVE:
        return "تحديث المخزون القديم متوقف لأن التحويل ليس في الوضع القديم."
    return None


def decimal_operation_block(cursor):
    """Return an error unless decimal stock is the committed authoritative state."""
    state, error = _locked_state(cursor)
    if error is not None:
        return error
    if state != DECIMAL_ACTIVE:
        return "الترحيل العشري متاح فقط بعد اعتماد الرصيد العشري."
    return None


def opening_post_block(cursor):
    """Opening quantities reach product stock only while legacy writers are frozen."""
    state, error = _locked_state(cursor)
    if error is not None:
        return error
    if state != CUTOVER_FROZEN:
        return "ترحيل الرصيد الافتتاحي متاح فقط أثناء تجميد المخزون القديم."
    return None


def preparation_block(cursor):
    """Preparation is allowed before activation and never changes product stock."""
    state, error = _locked_state(cursor)
    if error is not None:
        return error
    if state not in (LEGACY_ACTIVE, CUTOVER_FROZEN):
        return "تحضير الرصيد الافتتاحي غير متاح بعد اعتماد الرصيد العشري."
    return None


def verify_cutover_backup(db_path, backup_path, verified_by):
    """Record that a separate backup file exists. This does not change stock."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    verified_name = str(verified_by or "").strip()
    if not verified_name:
        return False, "اسم معتمد النسخة الاحتياطية مطلوب."
    if not backup_path or not os.path.isfile(backup_path) or os.path.getsize(backup_path) <= 0:
        return False, "ملف النسخة الاحتياطية غير موجود."
    if os.path.abspath(backup_path) == os.path.abspath(db_path):
        return False, "النسخة الاحتياطية يجب أن تكون ملفاً منفصلاً عن قاعدة البيانات."
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        state, error = _locked_state(cursor)
        if error is not None:
            connection.rollback()
            return False, error
        if state == DECIMAL_ACTIVE:
            connection.rollback()
            return False, "لا يمكن تسجيل النسخة الاحتياطية بعد اعتماد الرصيد العشري."
        cursor.execute(
            "UPDATE cutover_control SET backup_reference=?, backup_verified_at=?, state_changed_by=? WHERE id=1",
            (os.path.abspath(backup_path), _now_str(), verified_name),
        )
        connection.commit()
        return True, {"backup_reference": os.path.abspath(backup_path), "state": state}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def freeze_legacy_stock(db_path, frozen_by):
    """Stop legacy stock writers. BEGIN IMMEDIATE waits for an in-flight writer."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    actor = str(frozen_by or "").strip()
    if not actor:
        return False, "اسم منفذ التجميد مطلوب."
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        state, error = _locked_state(cursor)
        if error is not None:
            connection.rollback()
            return False, error
        if state == CUTOVER_FROZEN:
            connection.rollback()
            return True, {"state": CUTOVER_FROZEN, "idempotent": True}
        if state != LEGACY_ACTIVE:
            connection.rollback()
            return False, "لا يمكن تجميد المخزون إلا من الوضع القديم."
        cursor.execute("SELECT backup_verified_at, backup_reference FROM cutover_control WHERE id=1")
        backup = cursor.fetchone()
        if backup is None or not backup["backup_verified_at"] or not backup["backup_reference"]:
            connection.rollback()
            return False, "يلزم التحقق من النسخة الاحتياطية قبل التجميد."
        if not os.path.isfile(backup["backup_reference"]) or os.path.getsize(backup["backup_reference"]) <= 0:
            connection.rollback()
            return False, "ملف النسخة الاحتياطية لم يعد موجوداً."
        cursor.execute(
            "UPDATE cutover_control SET state=?, state_changed_at=?, state_changed_by=? WHERE id=1 AND state=?",
            (CUTOVER_FROZEN, _now_str(), actor, LEGACY_ACTIVE),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر تثبيت حالة التجميد."
        connection.commit()
        return True, {"state": CUTOVER_FROZEN, "idempotent": False}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def activate_decimal_cutover(db_path, activated_by):
    """Make decimal stock authoritative for every configured product, together."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    actor = str(activated_by or "").strip()
    if not actor:
        return False, "اسم منفذ الاعتماد مطلوب."
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        state, error = _locked_state(cursor)
        if error is not None:
            connection.rollback()
            return False, error
        if state == DECIMAL_ACTIVE:
            connection.rollback()
            return True, {"state": DECIMAL_ACTIVE, "idempotent": True}
        if state != CUTOVER_FROZEN:
            connection.rollback()
            return False, "اعتماد الرصيد العشري يبدأ من حالة التجميد فقط."
        from core.phase5_operations import activation_blockers

        missing = activation_blockers(cursor)
        if missing:
            connection.rollback()
            return False, {
                "missing_product_ids": [item["product_id"] for item in missing],
                "blocked_products": missing,
                "detail": "منتجات غير مكتملة التحويل.",
            }
        from core.phase4_sales import decimal_cutover_enabled

        if not decimal_cutover_enabled():
            connection.rollback()
            return False, "لا يمكن الاعتماد بينما مؤشرات التشغيل لا تسمح بالترحيل العشري. لن يُترك المتجر بلا كاتب مخزون."
        cursor.execute(
            "UPDATE cutover_control SET state=?, state_changed_at=?, state_changed_by=? WHERE id=1 AND state=?",
            (DECIMAL_ACTIVE, _now_str(), actor, CUTOVER_FROZEN),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر اعتماد الرصيد العشري."
        connection.commit()
        return True, {"state": DECIMAL_ACTIVE, "idempotent": False}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def current_cutover_state(db_path):
    """Read the committed state. Production is reported as legacy-only."""
    if is_production_database(db_path):
        return "LEGACY_ONLY"
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        state, error = _locked_state(cursor)
        if error is not None:
            return None
        return state
    finally:
        connection.close()


def _products_missing_posted_opening(cursor, cutover_id):
    if not _column_exists(cursor, "products", "base_unit_id"):
        return []
    cursor.execute("SELECT id FROM products WHERE base_unit_id IS NOT NULL ORDER BY id")
    eligible = [row["id"] for row in cursor.fetchall()]
    missing = []
    for product_id in eligible:
        cursor.execute(
            """
            SELECT preparation_status FROM opening_balances
            WHERE product_id=? AND cutover_id=?
            """,
            (product_id, cutover_id),
        )
        row = cursor.fetchone()
        if row is None or row["preparation_status"] != POSTED:
            missing.append(product_id)
    return missing


def _locked_state(cursor):
    if not _table_exists(cursor, "cutover_control"):
        return None, "حالة التحويل غير موجودة."
    cursor.execute("SELECT state FROM cutover_control WHERE id=1")
    row = cursor.fetchone()
    if row is None or row["state"] not in KNOWN_STATES:
        return None, "حالة التحويل غير مقروءة."
    return row["state"], None


def _table_exists(cursor, table_name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def _column_exists(cursor, table_name, column_name):
    if not _table_exists(cursor, table_name):
        return False
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


def _add_column(cursor, table_name, column_name, column_type):
    if _table_exists(cursor, table_name) and not _column_exists(cursor, table_name, column_name):
        cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
