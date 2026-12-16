"""Additive category codes and category SKU allocation.

Migration 25 adds ``categories.code`` only. Existing category rows and product
SKUs are left unchanged. A blank SKU is allocated inside the caller's
``BEGIN IMMEDIATE`` transaction, so two creators cannot receive the same code.
"""

import re

PHASE6_VERSION = 25
PHASE6_DESCRIPTION = "Added optional categories.code for category SKU allocation."
CODE_PATTERN = re.compile(r"[A-Z]{1,10}")
SEQUENCE_WIDTH = 4


def apply_phase6(cursor):
    from core.db import _column_exists, _table_exists

    if not _table_exists(cursor, "categories"):
        return
    if not _column_exists(cursor, "categories", "code"):
        cursor.execute("ALTER TABLE categories ADD COLUMN code TEXT")
    cursor.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_code
        ON categories(code)
        WHERE code IS NOT NULL AND code != ''
        """
    )
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (PHASE6_VERSION, PHASE6_DESCRIPTION),
    )


def migrate_phase6(db_path):
    """Apply migration 25. Production is refused before the file is opened."""
    from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for category codes.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_phase6(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def normalize_category_code(code):
    text = str(code or "").strip().upper()
    if not CODE_PATTERN.fullmatch(text):
        return None
    return text


def highest_category_sequences(cursor, codes):
    """Return ``{code: highest CODE#### number}`` for the given codes, 0 when unused."""
    highest = {code: 0 for code in codes if code}
    if not highest:
        return highest
    cursor.execute("SELECT sku FROM products")
    for row in cursor.fetchall():
        sku = str(row["sku"] or "")
        for code in highest:
            suffix = sku[len(code):]
            if sku.startswith(code) and len(suffix) == SEQUENCE_WIDTH and suffix.isdigit():
                highest[code] = max(highest[code], int(suffix))
    return highest


def next_sku_for_code(code, highest):
    number = highest + 1
    if number > 10**SEQUENCE_WIDTH - 1:
        return None
    return f"{code}{number:0{SEQUENCE_WIDTH}d}"


def allocate_category_sku(cursor, category_id):
    """Return the next ``CODE0001`` SKU. The caller must already hold the write lock."""
    from core.db import _column_exists

    if not category_id:
        return None, "التصنيف مطلوب لتوليد SKU."
    if not _column_exists(cursor, "categories", "code"):
        return None, "رمز التصنيف غير متاح في قاعدة البيانات هذه."
    cursor.execute("SELECT code FROM categories WHERE id=?", (category_id,))
    row = cursor.fetchone()
    code = normalize_category_code(row["code"] if row is not None else None)
    if code is None:
        return None, "أدخل SKU يدوياً أو اختر تصنيفاً له رمز حروف."
    sku = next_sku_for_code(code, highest_category_sequences(cursor, [code])[code])
    if sku is None:
        return None, "تسلسل هذا التصنيف اكتمل."
    return sku, None


def preview_category_sku(category_id, db_path):
    """Show the next SKU without reserving it. Creation repeats the allocation under a lock."""
    from core.phase1_foundation import is_production_database

    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        sku, error = allocate_category_sku(cursor, category_id)
        if error is not None:
            return False, error
        return True, {"sku": sku, "reserved": False}
    finally:
        connection.close()
