import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from core.decimals import (
    FRACTIONAL_POSTING_ENABLED,
    WEIGHTED_AVERAGE_COST_ENABLED,
    DecimalInputError,
    accept_quantity,
    calculated_unit_cost,
    decimal_to_text,
)
from core.phase1_foundation import apply_phase1, is_production_database, migration_target_refused
from core.phase3_purchasing import apply_phase3
from core.cutover import apply_cutover_control
from core.phase4_sales import apply_phase4

DEFAULT_DB_PATH = "store.db"
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
TAX_RATE = Decimal("0.08")

PAYMENT_BUCKET_CASH = "cash"
PAYMENT_BUCKET_CARD = "card"
PAYMENT_BUCKET_ELECTRONIC = "electronic"
PAYMENT_BUCKET_OTHER = "other"


def get_connection(db_path=DEFAULT_DB_PATH):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _now_str():
    return datetime.now().strftime(TIMESTAMP_FORMAT)


def round_amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        amount = Decimal("0")
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _to_decimal(value):
    return Decimal(str(round_amount(value)))


def _normalize_text(value):
    return str(value or "").strip().lower()


def is_cash_payment(payment_method):
    normalized = _normalize_text(payment_method)
    return normalized == "كاش" or "نقد" in normalized or normalized == "cash"


def classify_payment_method(payment_method):
    normalized = _normalize_text(payment_method)
    if is_cash_payment(normalized):
        return PAYMENT_BUCKET_CASH
    if "بطاق" in normalized or "credit" in normalized or "debit" in normalized:
        return PAYMENT_BUCKET_CARD
    if "إلكتر" in normalized or "مدى" in normalized or "تحويل" in normalized or "electronic" in normalized:
        return PAYMENT_BUCKET_ELECTRONIC
    return PAYMENT_BUCKET_OTHER


def calculate_tax(subtotal, rate=TAX_RATE):
    return round_amount(_to_decimal(subtotal) * rate)


def calculate_loyalty_points(amount):
    return int(round_amount(amount) // 10)


def _is_generic_customer_row(customer_row):
    if not customer_row:
        return False
    if isinstance(customer_row, sqlite3.Row):
        name = _normalize_text(customer_row["name"])
        phone = _normalize_text(customer_row["phone"])
    else:
        name = _normalize_text(customer_row.get("name"))
        phone = _normalize_text(customer_row.get("phone"))
    return "عميل عام" in name or phone in {"غير محدد", "n/a", "na"}


def _get_generic_customer_id(cursor):
    cursor.execute("SELECT id, name, phone FROM customers ORDER BY id")
    for row in cursor.fetchall():
        if _is_generic_customer_row(row):
            return row["id"]
    return None


def _ensure_non_negative_amount(value, allow_zero=True):
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise ValueError("invalid_amount")
    amount = float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if amount < 0 or (not allow_zero and amount <= 0):
        raise ValueError("invalid_amount")
    return amount


def calculate_base_quantity(quantity, pieces_per_unit):
    try:
        qty = float(quantity)
        pieces = float(pieces_per_unit)
    except (TypeError, ValueError):
        raise ValueError("invalid_quantity")
    if qty <= 0 or pieces <= 0:
        raise ValueError("invalid_quantity")
    return round_amount(qty * pieces)


def validate_unit_stock(product_id, quantity, pieces_per_unit, db_path=DEFAULT_DB_PATH):
    try:
        required_base_quantity = calculate_base_quantity(quantity, pieces_per_unit)
    except ValueError:
        return False, "كمية الوحدة غير صحيحة"

    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT stock_quantity FROM products WHERE id=?", (product_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return False, "المنتج غير موجود"
    if row["stock_quantity"] < required_base_quantity:
        return False, "الكمية المطلوبة غير متوفرة في المخزون"
    return True, required_base_quantity


def _get_or_create_unit(cursor, unit_name):
    unit_name = (unit_name or "").strip()
    if not unit_name:
        raise ValueError("unit_name_required")
    cursor.execute("SELECT id FROM units WHERE name = ?", (unit_name,))
    row = cursor.fetchone()
    if row:
        return row["id"]
    cursor.execute("INSERT INTO units (name, created_at, is_active) VALUES (?, ?, 1)", (unit_name, _now_str()))
    return cursor.lastrowid


def ensure_product_unit(product_id, unit_name, pieces_per_unit, cost_price=None, selling_price=None, is_default=False, is_active=True, db_path=DEFAULT_DB_PATH, existing_connection=None):
    try:
        pieces_per_unit = float(pieces_per_unit)
    except (TypeError, ValueError):
        return False, "مقدار القطع داخل الوحدة غير صحيح"
    if pieces_per_unit <= 0:
        return False, "يجب أن يكون عدد القطع داخل الوحدة أكبر من صفر"

    owns_connection = existing_connection is None
    conn = existing_connection or get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, cost_price, selling_price FROM products WHERE id=?", (product_id,))
        product_row = cursor.fetchone()
        if not product_row:
            return False, "المنتج غير موجود"

        unit_id = _get_or_create_unit(cursor, unit_name)

        if cost_price is None:
            cost_price = product_row["cost_price"]
        if selling_price is None:
            selling_price = product_row["selling_price"]

        try:
            cost_price = _ensure_non_negative_amount(cost_price)
            selling_price = _ensure_non_negative_amount(selling_price)
        except ValueError:
            return False, "يجب أن تكون أسعار التكلفة والسعر النهائي غير سلبية"

        cursor.execute(
            "SELECT id, is_default FROM product_units WHERE product_id=? AND unit_id=?",
            (product_id, unit_id),
        )
        row = cursor.fetchone()
        if row:
            cursor.execute(
                """
                UPDATE product_units
                SET pieces_per_unit=?, cost_price=?, selling_price=?, is_default=?, is_active=?, updated_at=?
                WHERE id=?
                """,
                (pieces_per_unit, cost_price, selling_price, 1 if is_default else row["is_default"], 1 if is_active else 0, _now_str(), row["id"]),
            )
        else:
            cursor.execute(
                """
                INSERT INTO product_units (product_id, unit_id, pieces_per_unit, cost_price, selling_price, is_default, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (product_id, unit_id, pieces_per_unit, cost_price, selling_price, 1 if is_default else 0, 1 if is_active else 0, _now_str(), _now_str()),
            )

        if is_default:
            cursor.execute("UPDATE product_units SET is_default = 0 WHERE product_id=? AND id != ?", (product_id, cursor.lastrowid if row is None else row["id"]))

        if owns_connection:
            conn.commit()
        return True, "تم حفظ الوحدة بنجاح"
    except Exception:
        if owns_connection:
            conn.rollback()
        return False, "حدث خطأ أثناء حفظ الوحدة"
    finally:
        if owns_connection:
            conn.close()


def get_product_units(product_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT id, cost_price, selling_price FROM products WHERE id=?", (product_id,))
    product_row = cursor.fetchone()
    if product_row:
        cursor.execute("SELECT id FROM product_units WHERE product_id=?", (product_id,))
        if cursor.fetchone() is None:
            ensure_product_unit(product_id, "Piece", 1, cost_price=product_row["cost_price"], selling_price=product_row["selling_price"], is_default=True, db_path=db_path)
    cursor.execute(
        """
        SELECT pu.*, u.name AS unit_name, u.id AS unit_id
        FROM product_units pu
        JOIN units u ON pu.unit_id = u.id
        WHERE pu.product_id = ? AND pu.is_active = 1
        ORDER BY pu.is_default DESC, u.name ASC
        """,
        (product_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_product_unit(product_id, unit_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT pu.*, u.name AS unit_name
        FROM product_units pu
        JOIN units u ON pu.unit_id = u.id
        WHERE pu.product_id=? AND pu.unit_id=? AND pu.is_active=1
        LIMIT 1
        """,
        (product_id, unit_id),
    )
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_default_product_unit(product_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT pu.*, u.name AS unit_name
        FROM product_units pu
        JOIN units u ON pu.unit_id = u.id
        WHERE pu.product_id = ? AND pu.is_active = 1
        ORDER BY pu.is_default DESC, pu.id ASC
        LIMIT 1
        """,
        (product_id,),
    )
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_unit_price(product_id, unit_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT pu.selling_price, pu.pieces_per_unit, u.name AS unit_name FROM product_units pu JOIN units u ON pu.unit_id = u.id WHERE pu.product_id=? AND pu.unit_id=? AND pu.is_active=1 LIMIT 1",
        (product_id, unit_id),
    )
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def _phase1_column_ready(cursor, table_name, column_name):
    return _table_exists(cursor, table_name) and _column_exists(cursor, table_name, column_name)


def set_product_base_unit(product_id, unit_name, db_path=DEFAULT_DB_PATH):
    """Assign one product's base unit without changing stock, price, or cost.

    A posted opening, receipt, sale, return, adjustment, or nonzero decimal
    quantity makes the base unit permanent. Historical snapshots are not rewritten.
    """
    unit_name = (unit_name or "").strip()
    if not unit_name:
        return False, "يرجى اختيار الوحدة الأساسية."
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        if not _phase1_column_ready(cursor, "products", "base_unit_id"):
            conn.rollback()
            return False, "إعداد الوحدة الأساسية غير متاح في قاعدة البيانات هذه."
        cursor.execute(
            "SELECT id, base_unit_id, stock_quantity_decimal FROM products WHERE id=?",
            (product_id,),
        )
        product = cursor.fetchone()
        if product is None:
            conn.rollback()
            return False, "المنتج غير موجود"
        unit_id = _get_or_create_unit(cursor, unit_name)
        if product["base_unit_id"] == unit_id:
            conn.rollback()
            return True, {"product_id": product_id, "base_unit_id": unit_id, "base_unit_name": unit_name, "idempotent": True}
        if _base_unit_is_locked(cursor, product):
            conn.rollback()
            return False, "لا يمكن تغيير الوحدة الأساسية بعد ترحيل مخزون أو حركة مالية. التصحيح يحتاج إجراء تسوية منفصل."
        cursor.execute("UPDATE products SET base_unit_id=? WHERE id=? AND base_unit_id IS ?", (unit_id, product_id, product["base_unit_id"]))
        if cursor.rowcount != 1:
            conn.rollback()
            return False, "تعذر حفظ الوحدة الأساسية."
        conn.commit()
        return True, {"product_id": product_id, "base_unit_id": unit_id, "base_unit_name": unit_name, "idempotent": False}
    except Exception:
        conn.rollback()
        return False, "تعذر حفظ الوحدة الأساسية."
    finally:
        conn.close()


def set_unit_conversion_factor(product_unit_id, conversion_factor, db_path=DEFAULT_DB_PATH):
    """Store a decimal conversion without changing the legacy conversion or costs."""
    try:
        parsed = accept_quantity(conversion_factor)
    except DecimalInputError:
        return False, "معامل التحويل غير صالح أو يتجاوز 4 خانات عشرية."
    if parsed <= 0:
        return False, "معامل التحويل يجب أن يكون أكبر من صفر."
    stored = decimal_to_text(parsed)
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        if not _phase1_column_ready(cursor, "product_units", "conversion_factor_decimal"):
            return False, "إعداد التحويل العشري غير متاح في قاعدة البيانات هذه."
        cursor.execute("SELECT id FROM product_units WHERE id=?", (product_unit_id,))
        if cursor.fetchone() is None:
            return False, "وحدة المنتج غير موجودة"
        cursor.execute(
            "UPDATE product_units SET conversion_factor_decimal=? WHERE id=?",
            (stored, product_unit_id),
        )
        conn.commit()
        return True, {"product_unit_id": product_unit_id, "conversion_factor": stored}
    except Exception:
        conn.rollback()
        return False, "تعذر حفظ معامل التحويل."
    finally:
        conn.close()


def get_unit_configuration(product_id, db_path=DEFAULT_DB_PATH):
    """Return base-unit configuration. Does not create units or assign defaults."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT id, cost_price, selling_price, stock_quantity FROM products WHERE id=?", (product_id,))
    product = cursor.fetchone()
    if product is None:
        conn.close()
        return False, "المنتج غير موجود"
    has_base_unit = _phase1_column_ready(cursor, "products", "base_unit_id")
    has_average_cost = _phase1_column_ready(cursor, "products", "average_cost")
    has_conversion = _phase1_column_ready(cursor, "product_units", "conversion_factor_decimal")
    base_unit_id = None
    base_unit_name = None
    average_cost = None
    if has_base_unit or has_average_cost:
        columns = []
        if has_base_unit:
            columns.append("base_unit_id")
        if has_average_cost:
            columns.append("average_cost")
        cursor.execute(f"SELECT {', '.join(columns)} FROM products WHERE id=?", (product_id,))
        extra = cursor.fetchone()
        if has_base_unit:
            base_unit_id = extra["base_unit_id"]
        if has_average_cost:
            average_cost = extra["average_cost"]
    if base_unit_id is not None:
        cursor.execute("SELECT name FROM units WHERE id=?", (base_unit_id,))
        unit_row = cursor.fetchone()
        base_unit_name = unit_row["name"] if unit_row else None
    conversion_sql = "pu.conversion_factor_decimal" if has_conversion else "NULL"
    cursor.execute(
        f"""
        SELECT pu.id, pu.pieces_per_unit, pu.cost_price, pu.selling_price, pu.is_default,
               u.name AS unit_name, {conversion_sql} AS conversion_factor
        FROM product_units pu
        JOIN units u ON u.id = pu.unit_id
        WHERE pu.product_id = ? AND pu.is_active = 1
        ORDER BY pu.is_default DESC, pu.id ASC
        """,
        (product_id,),
    )
    units = []
    for row in cursor.fetchall():
        conversion = row["conversion_factor"]
        cost = calculated_unit_cost(average_cost, conversion)
        units.append(
            {
                "id": row["id"],
                "unit_name": row["unit_name"],
                "legacy_conversion": row["pieces_per_unit"],
                "legacy_unit_cost": row["cost_price"],
                "selling_price": row["selling_price"],
                "is_default": row["is_default"],
                "conversion_factor": conversion,
                "calculated_unit_cost": decimal_to_text(cost) if cost is not None else None,
                "costing_verified": cost is not None,
            }
        )
    conn.close()
    return True, {
        "product_id": product["id"],
        "stock_quantity": product["stock_quantity"],
        "cost_price": product["cost_price"],
        "selling_price": product["selling_price"],
        "base_unit_id": base_unit_id,
        "base_unit_name": base_unit_name,
        "fractional_posting_enabled": FRACTIONAL_POSTING_ENABLED,
        "weighted_average_cost_enabled": WEIGHTED_AVERAGE_COST_ENABLED,
        "units": units,
    }


def _seed_default_product_units(cursor):
    cursor.execute("SELECT id, cost_price, selling_price FROM products")
    for row in cursor.fetchall():
        cursor.execute("SELECT id FROM units WHERE name = ?", ("Piece",))
        unit_row = cursor.fetchone()
        if not unit_row:
            cursor.execute("INSERT INTO units (name, created_at, is_active) VALUES (?, ?, 1)", ("Piece", _now_str()))
            unit_id = cursor.lastrowid
        else:
            unit_id = unit_row["id"]

        cursor.execute(
            "SELECT id FROM product_units WHERE product_id=? AND unit_id=?",
            (row["id"], unit_id),
        )
        if cursor.fetchone() is None:
            cursor.execute(
                """
                INSERT INTO product_units (product_id, unit_id, pieces_per_unit, cost_price, selling_price, is_default, is_active, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?, 1, 1, ?, ?)
                """,
                (row["id"], unit_id, row["cost_price"], row["selling_price"], _now_str(), _now_str()),
            )


def _create_schema(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            description TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            description TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS suppliers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            contact_person TEXT,
            phone TEXT,
            email TEXT,
            address TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sku TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            category_id INTEGER,
            cost_price REAL NOT NULL,
            selling_price REAL NOT NULL,
            stock_quantity INTEGER NOT NULL DEFAULT 0,
            reorder_level INTEGER NOT NULL DEFAULT 5,
            supplier_id INTEGER,
            FOREIGN KEY (category_id) REFERENCES categories (id) ON DELETE SET NULL,
            FOREIGN KEY (supplier_id) REFERENCES suppliers (id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS units (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS product_units (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            unit_id INTEGER NOT NULL,
            pieces_per_unit REAL NOT NULL CHECK (pieces_per_unit > 0),
            cost_price REAL NOT NULL CHECK (cost_price >= 0),
            selling_price REAL NOT NULL CHECK (selling_price >= 0),
            is_default INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(product_id, unit_id),
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
            FOREIGN KEY (unit_id) REFERENCES units(id) ON DELETE RESTRICT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT UNIQUE,
            email TEXT,
            loyalty_points INTEGER DEFAULT 0
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('manager', 'cashier')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS pos_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            opening_balance REAL NOT NULL DEFAULT 0 CHECK (opening_balance >= 0),
            expected_closing_balance REAL,
            actual_closing_balance REAL,
            balance_difference REAL,
            status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
            opening_notes TEXT,
            closing_notes TEXT,
            opened_by_user_id INTEGER,
            closed_by_user_id INTEGER,
            FOREIGN KEY (opened_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
            FOREIGN KEY (closed_by_user_id) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_date TEXT NOT NULL,
            customer_id INTEGER,
            total_amount REAL NOT NULL,
            discount REAL DEFAULT 0,
            tax_amount REAL DEFAULT 0,
            payment_method TEXT NOT NULL,
            session_id INTEGER,
            user_id INTEGER,
            FOREIGN KEY (customer_id) REFERENCES customers (id) ON DELETE SET NULL,
            FOREIGN KEY (session_id) REFERENCES pos_sessions (id) ON DELETE RESTRICT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sale_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            product_unit_id INTEGER,
            unit_name TEXT,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            pieces_per_unit REAL DEFAULT 1,
            base_quantity REAL DEFAULT 0,
            subtotal REAL NOT NULL,
            FOREIGN KEY (sale_id) REFERENCES sales (id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products (id) ON DELETE RESTRICT,
            FOREIGN KEY (product_unit_id) REFERENCES product_units(id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sale_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_sale_id INTEGER NOT NULL,
            session_id INTEGER NOT NULL,
            return_date TEXT NOT NULL,
            total_amount REAL NOT NULL CHECK (total_amount >= 0),
            refund_method TEXT NOT NULL,
            reason TEXT,
            notes TEXT,
            user_id INTEGER,
            FOREIGN KEY (original_sale_id) REFERENCES sales(id) ON DELETE RESTRICT,
            FOREIGN KEY (session_id) REFERENCES pos_sessions(id) ON DELETE RESTRICT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sale_return_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            return_id INTEGER NOT NULL,
            original_sale_item_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            unit_price REAL NOT NULL CHECK (unit_price >= 0),
            subtotal REAL NOT NULL CHECK (subtotal >= 0),
            tax_amount REAL NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
            discount_amount REAL NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
            line_total REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0),
            FOREIGN KEY (return_id) REFERENCES sale_returns(id) ON DELETE CASCADE,
            FOREIGN KEY (original_sale_item_id) REFERENCES sale_items(id) ON DELETE RESTRICT,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            expense_date TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            amount REAL NOT NULL CHECK (amount > 0),
            payment_method TEXT NOT NULL DEFAULT 'كاش',
            reference_number TEXT,
            notes TEXT,
            user_id INTEGER,
            FOREIGN KEY (session_id) REFERENCES pos_sessions(id) ON DELETE RESTRICT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS purchase_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            po_date TEXT NOT NULL,
            supplier_id INTEGER NOT NULL,
            total_cost REAL NOT NULL,
            status TEXT NOT NULL,
            FOREIGN KEY (supplier_id) REFERENCES suppliers (id) ON DELETE RESTRICT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS purchase_order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            po_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            unit_cost REAL NOT NULL,
            FOREIGN KEY (po_id) REFERENCES purchase_orders (id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products (id) ON DELETE RESTRICT
        )
        """
    )

def _create_indexes(cursor):
    statements = [
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_pos_sessions_single_open ON pos_sessions(status) WHERE status = 'OPEN'",
        "CREATE INDEX IF NOT EXISTS idx_pos_sessions_status ON pos_sessions(status)",
        "CREATE INDEX IF NOT EXISTS idx_pos_sessions_opened_at ON pos_sessions(opened_at)",
        "CREATE INDEX IF NOT EXISTS idx_pos_sessions_closed_at ON pos_sessions(closed_at)",
        "CREATE INDEX IF NOT EXISTS idx_sales_session_id ON sales(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_sales_sale_date ON sales(sale_date)",
        "CREATE INDEX IF NOT EXISTS idx_sale_returns_original_sale ON sale_returns(original_sale_id)",
        "CREATE INDEX IF NOT EXISTS idx_sale_returns_session_id ON sale_returns(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_sale_returns_return_date ON sale_returns(return_date)",
        "CREATE INDEX IF NOT EXISTS idx_sale_return_items_return_id ON sale_return_items(return_id)",
        "CREATE INDEX IF NOT EXISTS idx_sale_return_items_sale_item_id ON sale_return_items(original_sale_item_id)",
        "CREATE INDEX IF NOT EXISTS idx_sale_return_items_product_id ON sale_return_items(product_id)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_session_id ON expenses(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_expense_date ON expenses(expense_date)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)",
    ]
    for statement in statements:
        cursor.execute(statement)


def _table_exists(cursor, table_name):
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def _column_exists(cursor, table_name, column_name):
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


def _record_migration(cursor, version, description):
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
        (version, _now_str(), description),
    )


def _database_requires_migration(cursor):
    if not _table_exists(cursor, "units"):
        return True
    if not _table_exists(cursor, "product_units"):
        return True
    if not _table_exists(cursor, "pos_sessions"):
        return True
    if not _table_exists(cursor, "expenses"):
        return True
    if not _table_exists(cursor, "sale_returns"):
        return True
    if not _table_exists(cursor, "sale_return_items"):
        return True
    if not _column_exists(cursor, "sales", "session_id"):
        return True
    if not _column_exists(cursor, "sale_items", "product_unit_id"):
        return True
    if not _column_exists(cursor, "sale_items", "pieces_per_unit"):
        return True
    if not _column_exists(cursor, "sale_items", "base_quantity"):
        return True
    if not _table_exists(cursor, "users"):
        return True
    if not _table_exists(cursor, "auth_sessions"):
        return True
    if not _column_exists(cursor, "pos_sessions", "opened_by_user_id"):
        return True
    if not _column_exists(cursor, "pos_sessions", "closed_by_user_id"):
        return True
    if not _column_exists(cursor, "sales", "user_id"):
        return True
    if not _column_exists(cursor, "sale_returns", "user_id"):
        return True
    if not _column_exists(cursor, "expenses", "user_id"):
        return True
    return False


def _backup_database_if_needed(db_path):
    if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return None
    backup_name = f"{os.path.splitext(db_path)[0]}_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    shutil.copy2(db_path, backup_name)
    return backup_name


def phase_migrations_enabled(db_path):
    """Versions 19-26 stay off for the production file and the local production runtime.

    Ordinary tests still receive those versions on an isolated database. The
    local production process sets STORE_RUNTIME=local-production so startup
    cannot apply them.
    """
    if os.environ.get("STORE_RUNTIME") == "local-production":
        return False
    return not is_production_database(db_path) and not migration_target_refused(db_path)


def _run_migrations(cursor, db_path=DEFAULT_DB_PATH):
    if not _table_exists(cursor, "units"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        _record_migration(cursor, 1, "Created units table")

    if not _table_exists(cursor, "product_units"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS product_units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                unit_id INTEGER NOT NULL,
                pieces_per_unit REAL NOT NULL CHECK (pieces_per_unit > 0),
                cost_price REAL NOT NULL CHECK (cost_price >= 0),
                selling_price REAL NOT NULL CHECK (selling_price >= 0),
                is_default INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(product_id, unit_id),
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                FOREIGN KEY (unit_id) REFERENCES units(id) ON DELETE RESTRICT
            )
            """
        )
        _record_migration(cursor, 2, "Created product_units table")

    if not _column_exists(cursor, "sales", "session_id"):
        cursor.execute("ALTER TABLE sales ADD COLUMN session_id INTEGER REFERENCES pos_sessions(id) ON DELETE RESTRICT")
        _record_migration(cursor, 3, "Added sales.session_id column")

    if not _column_exists(cursor, "sale_items", "product_unit_id"):
        cursor.execute("ALTER TABLE sale_items ADD COLUMN product_unit_id INTEGER REFERENCES product_units(id) ON DELETE SET NULL")
        _record_migration(cursor, 4, "Added sale_items.product_unit_id column")
    if not _column_exists(cursor, "sale_items", "unit_name"):
        cursor.execute("ALTER TABLE sale_items ADD COLUMN unit_name TEXT")
        _record_migration(cursor, 5, "Added sale_items.unit_name column")
    if not _column_exists(cursor, "sale_items", "pieces_per_unit"):
        cursor.execute("ALTER TABLE sale_items ADD COLUMN pieces_per_unit REAL DEFAULT 1")
        _record_migration(cursor, 6, "Added sale_items.pieces_per_unit column")
    if not _column_exists(cursor, "sale_items", "base_quantity"):
        cursor.execute("ALTER TABLE sale_items ADD COLUMN base_quantity REAL DEFAULT 0")
        _record_migration(cursor, 7, "Added sale_items.base_quantity column")

    if not _table_exists(cursor, "pos_sessions"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS pos_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_at TEXT NOT NULL,
                closed_at TEXT,
                opening_balance REAL NOT NULL DEFAULT 0 CHECK (opening_balance >= 0),
                expected_closing_balance REAL,
                actual_closing_balance REAL,
                balance_difference REAL,
                status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
                opening_notes TEXT,
                closing_notes TEXT
            )
            """
        )
        _record_migration(cursor, 2, "Created pos_sessions table")

    if not _table_exists(cursor, "expenses"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                payment_method TEXT NOT NULL DEFAULT 'كاش',
                reference_number TEXT,
                notes TEXT,
                FOREIGN KEY (session_id) REFERENCES pos_sessions(id) ON DELETE RESTRICT
            )
            """
        )
        _record_migration(cursor, 8, "Created expenses table")

    if not _table_exists(cursor, "sale_returns"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS sale_returns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_sale_id INTEGER NOT NULL,
                session_id INTEGER NOT NULL,
                return_date TEXT NOT NULL,
                total_amount REAL NOT NULL CHECK (total_amount >= 0),
                refund_method TEXT NOT NULL,
                reason TEXT,
                notes TEXT,
                FOREIGN KEY (original_sale_id) REFERENCES sales(id) ON DELETE RESTRICT,
                FOREIGN KEY (session_id) REFERENCES pos_sessions(id) ON DELETE RESTRICT
            )
            """
        )
        _record_migration(cursor, 9, "Created sale_returns table")

    if not _table_exists(cursor, "sale_return_items"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS sale_return_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                return_id INTEGER NOT NULL,
                original_sale_item_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price REAL NOT NULL CHECK (unit_price >= 0),
                subtotal REAL NOT NULL CHECK (subtotal >= 0),
                tax_amount REAL NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
                discount_amount REAL NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
                line_total REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0),
                FOREIGN KEY (return_id) REFERENCES sale_returns(id) ON DELETE CASCADE,
                FOREIGN KEY (original_sale_item_id) REFERENCES sale_items(id) ON DELETE RESTRICT,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
            )
            """
        )
        _record_migration(cursor, 10, "Created sale_return_items table")

    if not _table_exists(cursor, "users"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('manager', 'cashier')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        _record_migration(cursor, 11, "Created users table")

    if not _table_exists(cursor, "auth_sessions"):
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        _record_migration(cursor, 12, "Created auth_sessions table")

    if _table_exists(cursor, "pos_sessions") and not _column_exists(cursor, "pos_sessions", "opened_by_user_id"):
        cursor.execute("ALTER TABLE pos_sessions ADD COLUMN opened_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _record_migration(cursor, 13, "Added pos_sessions.opened_by_user_id")
    if _table_exists(cursor, "pos_sessions") and not _column_exists(cursor, "pos_sessions", "closed_by_user_id"):
        cursor.execute("ALTER TABLE pos_sessions ADD COLUMN closed_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _record_migration(cursor, 14, "Added pos_sessions.closed_by_user_id")
    if _table_exists(cursor, "sales") and not _column_exists(cursor, "sales", "user_id"):
        cursor.execute("ALTER TABLE sales ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _record_migration(cursor, 15, "Added sales.user_id")
    if _table_exists(cursor, "sale_returns") and not _column_exists(cursor, "sale_returns", "user_id"):
        cursor.execute("ALTER TABLE sale_returns ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _record_migration(cursor, 16, "Added sale_returns.user_id")
    if _table_exists(cursor, "expenses") and not _column_exists(cursor, "expenses", "user_id"):
        cursor.execute("ALTER TABLE expenses ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _record_migration(cursor, 17, "Added expenses.user_id")

    if phase_migrations_enabled(db_path):
        apply_phase1(cursor)
        apply_phase3(cursor)
        apply_phase4(cursor)
        apply_cutover_control(cursor)
        from core.phase5_operations import apply_phase5
        from core.phase6_catalog import apply_phase6

        apply_phase5(cursor)
        apply_phase6(cursor)
        from core.phase8_configuration import apply_phase8

        apply_phase8(cursor)

    _create_indexes(cursor)


def _create_business_tables(cursor):
    """Sections, investors, saved sale costs and drawer control. New tables only, so any database can take them."""
    from core import investors, pos_sessions, sections

    sections.create_tables(cursor)
    investors.create_tables(cursor)
    pos_sessions.create_tables(cursor)


def init_db(db_path=DEFAULT_DB_PATH, seed_sample_data=True):
    db_exists_before_init = os.path.exists(db_path)
    conn = get_connection(db_path)
    cursor = conn.cursor()
    needs_backup = db_exists_before_init and _database_requires_migration(cursor)
    conn.close()

    if needs_backup:
        try:
            _backup_database_if_needed(db_path)
        except OSError as exc:
            raise RuntimeError("تعذر إنشاء نسخة احتياطية قبل الترقية.") from exc

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        _create_schema(cursor)
        _run_migrations(cursor, db_path)
        _create_business_tables(cursor)
        _seed_default_product_units(cursor)
        conn.commit()

        if seed_sample_data and not db_exists_before_init:
            cursor.execute("SELECT COUNT(*) FROM categories")
            if cursor.fetchone()[0] == 0:
                _insert_sample_data(cursor)
                conn.commit()
        if not is_production_database(db_path) and _column_exists(cursor, "products", "inventory_origin"):
            cursor.execute("UPDATE products SET inventory_origin='LEGACY' WHERE inventory_origin IS NULL")
            conn.commit()
    finally:
        conn.close()


def reset_db(db_path=DEFAULT_DB_PATH):
    """Drop all tables and recreate an empty schema (without seed data)."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("PRAGMA foreign_keys = OFF")
    cursor.executescript(
        """
        DROP TABLE IF EXISTS inventory_configuration_events;
        DROP TABLE IF EXISTS inventory_configuration_unit_lines;
        DROP TABLE IF EXISTS inventory_configuration_revisions;
        DROP TABLE IF EXISTS purchase_returns;
        DROP TABLE IF EXISTS inventory_adjustments;
        DROP TABLE IF EXISTS opening_balances;
        DROP TABLE IF EXISTS posting_keys;
        DROP TABLE IF EXISTS auth_sessions;
        DROP TABLE IF EXISTS sale_return_items;
        DROP TABLE IF EXISTS sale_returns;
        DROP TABLE IF EXISTS cancelled_expenses;
        DROP TABLE IF EXISTS drawer_counts;
        DROP TABLE IF EXISTS cash_movements;
        DROP TABLE IF EXISTS expenses;
        DROP TABLE IF EXISTS sale_items;
        DROP TABLE IF EXISTS sales;
        DROP TABLE IF EXISTS pos_sessions;
        DROP TABLE IF EXISTS purchase_order_items;
        DROP TABLE IF EXISTS purchase_orders;
        DROP TABLE IF EXISTS product_units;
        DROP TABLE IF EXISTS units;
        DROP TABLE IF EXISTS products;
        DROP TABLE IF EXISTS customers;
        DROP TABLE IF EXISTS suppliers;
        DROP TABLE IF EXISTS categories;
        DROP TABLE IF EXISTS users;
        DROP TABLE IF EXISTS sale_item_costs;
        DROP TABLE IF EXISTS investor_stock_entries;
        DROP TABLE IF EXISTS product_extras;
        DROP TABLE IF EXISTS investor_entries;
        DROP TABLE IF EXISTS investors;
        DROP TABLE IF EXISTS category_sections;
        DROP TABLE IF EXISTS sections;
        DROP TABLE IF EXISTS app_settings;
        DROP TABLE IF EXISTS schema_migrations;
        """
    )
    _create_schema(cursor)
    _create_business_tables(cursor)
    if phase_migrations_enabled(db_path):
        apply_phase1(cursor)
        from core.phase5_operations import apply_phase5
        from core.phase6_catalog import apply_phase6

        apply_phase5(cursor)
        apply_phase6(cursor)
        from core.phase8_configuration import apply_phase8

        apply_phase8(cursor)
    _create_indexes(cursor)
    cursor.execute("PRAGMA foreign_keys = ON")
    conn.commit()
    conn.close()


def _insert_sample_data(cursor):
    try:
        print("إعداد قاعدة البيانات بالبيانات الافتراضية الأولية...")
    except UnicodeEncodeError:
        print("Seeding initial sample data...")
    categories = [
        ("ملابس وأزياء", "ملابس وإكسسوارات عصرية"),
        ("إلكترونيات", "أجهزة ذكية، هواتف، وكابلات تقنية"),
        ("أدوات منزلية ومطبخ", "أواني طهي، ديكورات ومستلزمات المنزل"),
        ("مشروبات", "مشروبات غازية، قهوة متخصصة، وشاي فاخر"),
    ]
    cursor.executemany("INSERT INTO categories (name, description) VALUES (?, ?)", categories)

    suppliers = [
        ("شركة التوريدات التقنية", "أحمد عبدالله", "0501234567", "support@techsupply.com", "الرياض, المنطقة الصناعية"),
        ("المركز العالمي للأزياء", "خالد الفارسي", "0502345678", "orders@fashionhub.com", "جدة, شارع التحلية"),
        ("مؤسسة الأواني الممتازة", "نورة السالم", "0503456789", "sales@primekitchen.com", "الدمام, حي السوق"),
        ("موزعو المشروبات النقية", "سعد المري", "0504567890", "info@purebev.com", "القاهرة, مدينة نصر"),
    ]
    cursor.executemany(
        "INSERT INTO suppliers (name, contact_person, phone, email, address) VALUES (?, ?, ?, ?, ?)",
        suppliers,
    )

    products = [
        ("SKU1001", "تيشيرت قطن فاخر", 1, 25.0, 75.0, 45, 10, 2),
        ("SKU1002", "بنطلون جينز كلاسيك", 1, 60.0, 150.0, 25, 8, 2),
        ("SKU1003", "سماعات أذن لاسلكية برو", 2, 100.0, 299.0, 15, 5, 1),
        ("SKU1004", "بنك طاقة سريع الشحن", 2, 45.0, 120.0, 30, 10, 1),
        ("SKU1005", "زجاجة مياه ستانلس ستيل", 3, 20.0, 55.0, 60, 15, 3),
        ("SKU1006", "مقلاة طهي غير لاصقة", 3, 40.0, 95.0, 20, 5, 3),
        ("SKU1007", "شاي أخضر عضوي (50 كيس)", 4, 12.0, 35.0, 100, 20, 4),
        ("SKU1008", "قهوة كولد برو الحرفية", 4, 8.0, 22.0, 80, 25, 4),
        ("SKU1009", "كابل HDMI فائق الدقة", 2, 10.0, 35.0, 4, 10, 1),
    ]
    cursor.executemany(
        """
        INSERT INTO products (sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        products,
    )

    customers = [
        ("عميل عام (نقدي)", "غير محدد", "N/A", 0),
        ("فاطمة أحمد", "0551000101", "fatima@example.com", 120),
        ("محمد محمود", "0551000102", "mohamed@example.com", 45),
        ("مريم عبدالرحمن", "0551000103", "maryam@example.com", 210),
    ]
    cursor.executemany("INSERT INTO customers (name, phone, email, loyalty_points) VALUES (?, ?, ?, ?)", customers)

    now = datetime.now()
    sample_sales = [
        (now - timedelta(days=5), 2, 449.0, 0.0, 31.43, "بطاقة ائتمان"),
        (now - timedelta(days=3), 1, 120.0, 0.0, 8.40, "كاش (نقدي)"),
        (now - timedelta(days=1), 4, 150.0, 10.0, 9.80, "دفع إلكتروني (مدى)"),
        (now, 3, 70.0, 0.0, 4.90, "كاش (نقدي)"),
    ]
    for index, sale_data in enumerate(sample_sales):
        cursor.execute(
            """
            INSERT INTO sales (sale_date, customer_id, total_amount, discount, tax_amount, payment_method, session_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sale_data[0].strftime(TIMESTAMP_FORMAT), sale_data[1], sale_data[2], sale_data[3], sale_data[4], sale_data[5], None),
        )
        sale_id = cursor.lastrowid
        if index == 0:
            cursor.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)", (sale_id, 3, 1, 299.0, 299.0))
            cursor.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)", (sale_id, 2, 1, 150.0, 150.0))
        elif index == 1:
            cursor.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)", (sale_id, 4, 1, 120.0, 120.0))
        elif index == 2:
            cursor.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)", (sale_id, 2, 1, 150.0, 150.0))
        elif index == 3:
            cursor.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal) VALUES (?, ?, ?, ?, ?)", (sale_id, 9, 2, 35.0, 70.0))

    po_date_str = (now - timedelta(days=10)).strftime(TIMESTAMP_FORMAT)
    cursor.execute("INSERT INTO purchase_orders (po_date, supplier_id, total_cost, status) VALUES (?, ?, ?, ?)", (po_date_str, 1, 1000.0, "تم الاستلام"))
    po_id = cursor.lastrowid
    cursor.execute("INSERT INTO purchase_order_items (po_id, product_id, quantity, unit_cost) VALUES (?, ?, ?, ?)", (po_id, 3, 10, 100.0))


def get_all_products(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT p.*, c.name AS category_name, s.name AS supplier_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        LEFT JOIN suppliers s ON p.supplier_id = s.id
        ORDER BY p.name
        """
    )
    rows = cursor.fetchall()
    conn.close()
    return _present_products([dict(row) for row in rows], db_path)


def get_low_stock_products(db_path=DEFAULT_DB_PATH):
    from core.phase5_operations import operational_status
    from decimal import Decimal

    authority = operational_status(db_path)["inventory_authority"]
    if authority == "frozen":
        return []
    if authority == "decimal":
        low = []
        for row in get_all_products(db_path):
            quantity = row.get("on_hand_quantity")
            if quantity in (None, ""):
                continue
            if Decimal(str(quantity)) <= Decimal(str(row["reorder_level"])):
                low.append(row)
        return low
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT p.*, c.name AS category_name, s.name AS supplier_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        LEFT JOIN suppliers s ON p.supplier_id = s.id
        WHERE p.stock_quantity <= p.reorder_level
          AND NOT EXISTS (SELECT 1 FROM product_extras e WHERE e.product_id = p.id AND e.is_service = 1)
        ORDER BY p.stock_quantity ASC
        """
    )
    rows = cursor.fetchall()
    conn.close()
    return _present_products([dict(row) for row in rows], db_path)


def search_products(query, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    q = f"%{query}%"
    cursor.execute(
        """
        SELECT p.*, c.name AS category_name, s.name AS supplier_name
        FROM products p
        LEFT JOIN categories c ON p.category_id = c.id
        LEFT JOIN suppliers s ON p.supplier_id = s.id
        WHERE p.name LIKE ? OR p.sku LIKE ? OR c.name LIKE ?
        ORDER BY p.name
        """,
        (q, q, q),
    )
    rows = cursor.fetchall()
    conn.close()
    return _present_products([dict(row) for row in rows], db_path)


def _present_products(rows, db_path):
    from core.investors import attach_product_extras
    from core.phase5_operations import apply_inventory_view

    rows = attach_product_extras(rows, db_path)

    return apply_inventory_view(rows, db_path)


def _begin_legacy_stock_write(cursor, db_path):
    """Lock the database and refuse the write when cutover is not legacy-active."""
    from core.cutover import legacy_write_refusal

    cursor.execute("BEGIN IMMEDIATE")
    refusal = legacy_write_refusal(cursor, db_path)
    if refusal is not None:
        return False, refusal
    return None


PRODUCT_NAME_MAX_LENGTH = 120
PRODUCT_SKU_MAX_LENGTH = 40
PRODUCT_PRICE_MAX = 10_000_000
PRODUCT_QUANTITY_MAX = 10_000_000


def _parse_money_field(value, label):
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None, f"قيمة {label} غير صحيحة."
    if not amount.is_finite():
        return None, f"قيمة {label} غير صحيحة."
    if amount < 0:
        return None, f"لا يمكن أن تكون قيمة {label} سالبة."
    if amount > PRODUCT_PRICE_MAX:
        return None, f"قيمة {label} أكبر من الحد المسموح."
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)), None


def _parse_count_field(value, label):
    try:
        number = Decimal(str(value if value not in (None, "") else 0).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None, f"قيمة {label} غير صحيحة."
    if not number.is_finite() or number != number.to_integral_value():
        return None, f"قيمة {label} يجب أن تكون رقماً صحيحاً."
    if number < 0:
        return None, f"لا يمكن أن تكون قيمة {label} سالبة."
    if number > PRODUCT_QUANTITY_MAX:
        return None, f"قيمة {label} أكبر من الحد المسموح."
    return int(number), None


def _validate_product_input(cursor, product_id, sku, name, category_id, supplier_id, cost_price, selling_price, stock_quantity, reorder_level, sku_required):
    """Return cleaned product fields, or an Arabic message naming the first invalid field."""
    clean_name = " ".join(str(name or "").split())
    if not clean_name:
        return None, "اسم المنتج مطلوب."
    if len(clean_name) > PRODUCT_NAME_MAX_LENGTH:
        return None, f"اسم المنتج أطول من {PRODUCT_NAME_MAX_LENGTH} حرفاً."
    clean_sku = str(sku or "").strip()
    if not clean_sku and sku_required:
        return None, "SKU مطلوب."
    if clean_sku:
        if any(character.isspace() for character in clean_sku):
            return None, "SKU لا يجب أن يحتوي على مسافات."
        if len(clean_sku) > PRODUCT_SKU_MAX_LENGTH:
            return None, f"SKU أطول من {PRODUCT_SKU_MAX_LENGTH} حرفاً."
        cursor.execute(
            "SELECT id, name FROM products WHERE lower(sku) = lower(?) AND id IS NOT ?",
            (clean_sku, product_id),
        )
        clash = cursor.fetchone()
        if clash is not None:
            return None, f"SKU «{clean_sku}» مستخدم للمنتج «{clash['name']}»."
    if category_id is not None:
        cursor.execute("SELECT 1 FROM categories WHERE id=?", (category_id,))
        if cursor.fetchone() is None:
            return None, "التصنيف المختار غير موجود."
    if supplier_id is not None:
        cursor.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier_id,))
        if cursor.fetchone() is None:
            return None, "المورّد المختار غير موجود."
    cost, error = _parse_money_field(cost_price, "سعر التكلفة")
    if error:
        return None, error
    selling, error = _parse_money_field(selling_price, "سعر البيع")
    if error:
        return None, error
    stock, error = _parse_count_field(stock_quantity, "الكمية")
    if error:
        return None, error
    reorder, error = _parse_count_field(reorder_level, "حد التنبيه")
    if error:
        return None, error
    return {
        "sku": clean_sku,
        "name": clean_name,
        "cost_price": cost,
        "selling_price": selling,
        "stock_quantity": stock,
        "reorder_level": reorder,
    }, None


def _normalize_unit_rows(units):
    """Validate the unit rows sent with a product. Blank prices are left for the caller."""
    if units is None:
        return None, None
    rows = []
    seen = set()
    for unit in units:
        unit_name = str(unit.get("unit_name") or "").strip()
        if not unit_name:
            return None, "اختر اسم الوحدة."
        if unit_name in seen:
            return None, "لا يمكن تكرار نفس الوحدة في المنتج."
        seen.add(unit_name)
        try:
            pieces = float(unit.get("pieces_per_unit"))
        except (TypeError, ValueError):
            return None, "عدد القطع داخل الوحدة غير صحيح."
        if not pieces > 0:
            return None, "عدد القطع داخل الوحدة يجب أن يكون أكبر من صفر."
        prices = {}
        for key, label in (("cost_price", "تكلفة الوحدة"), ("selling_price", "سعر بيع الوحدة")):
            value = unit.get(key)
            if value in (None, ""):
                prices[key] = None
                continue
            prices[key], error = _parse_money_field(value, label)
            if error:
                return None, error
        rows.append({"unit_name": unit_name, "pieces_per_unit": pieces, "is_default": bool(unit.get("is_default")), **prices})
    if rows and sum(1 for row in rows if row["is_default"]) != 1:
        return None, "اختر وحدة افتراضية واحدة."
    return rows, None


def _save_unit_rows(cursor, conn, product_id, rows, base_cost, base_selling, db_path):
    """Save unit rows inside the caller's transaction. A blank unit price is the base price times the unit size."""
    for row in rows or []:
        pieces = Decimal(str(row["pieces_per_unit"]))
        cost = row["cost_price"] if row["cost_price"] is not None else round_amount(Decimal(str(base_cost)) * pieces)
        selling = row["selling_price"] if row["selling_price"] is not None else round_amount(Decimal(str(base_selling)) * pieces)
        saved, message = ensure_product_unit(
            product_id,
            row["unit_name"],
            row["pieces_per_unit"],
            cost_price=cost,
            selling_price=selling,
            is_default=row["is_default"],
            db_path=db_path,
            existing_connection=conn,
        )
        if not saved:
            return message
    return None


def _integrity_message(error):
    text = str(error).lower()
    if "unique" in text and "sku" in text:
        return "SKU مستخدم لمنتج آخر."
    if "foreign key" in text:
        return "التصنيف أو المورّد المختار غير موجود."
    return "تعذر حفظ المنتج بسبب تعارض في البيانات."


def insert_product(conn, cursor, blocked, sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id, db_path=DEFAULT_DB_PATH, base_unit_name=None, units=None, seed_units=True, extras=None):
    """Insert a product inside the caller's transaction. On failure the caller must roll back."""
    fields, error = _validate_product_input(
        cursor, None, sku, name, category_id, supplier_id, cost_price, selling_price, stock_quantity, reorder_level, sku_required=False
    )
    if error:
        return False, error
    unit_rows, error = _normalize_unit_rows(units)
    if error:
        return False, error
    requested_stock = fields["stock_quantity"]
    if blocked is not None and requested_stock != 0:
        return blocked
    base_name = str(base_unit_name or "").strip()
    if blocked is not None and not base_name:
        return False, "الوحدة الأساسية مطلوبة عند إنشاء منتج بعد بدء التحويل."
    sku_text = fields["sku"]
    if not sku_text:
        from core.phase6_catalog import allocate_category_sku

        sku_text, sku_error = allocate_category_sku(cursor, category_id)
        if sku_error is not None:
            return False, sku_error
    cost, selling = fields["cost_price"], fields["selling_price"]
    columns = "sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id"
    values = [sku_text, fields["name"], category_id, cost, selling, requested_stock, fields["reorder_level"], supplier_id]
    if _column_exists(cursor, "products", "inventory_origin"):
        from core.decimals import quantity_to_storage
        from core.phase5_operations import ORIGIN_LEGACY, ORIGIN_POST_CUTOVER

        columns += ", inventory_origin"
        if blocked is None:
            values.append(ORIGIN_LEGACY)
        else:
            columns += ", stock_quantity_decimal"
            values.extend([ORIGIN_POST_CUTOVER, quantity_to_storage(Decimal("0"))])
    placeholders = ", ".join("?" for _ in values)
    cursor.execute(
        f"INSERT INTO products ({columns}) VALUES ({placeholders})",
        values,
    )
    product_id = cursor.lastrowid
    if seed_units:
        _seed_default_product_units(cursor)
    if blocked is not None:
        unit_id = _get_or_create_unit(cursor, base_name)
        cursor.execute("UPDATE products SET base_unit_id=? WHERE id=? AND base_unit_id IS NULL", (unit_id, product_id))
    base_is_default = not unit_rows or not any(row["is_default"] for row in unit_rows if row["unit_name"] != (base_name or "Piece"))
    saved, unit_message = ensure_product_unit(product_id, base_name or "Piece", 1, cost_price=cost, selling_price=selling, is_default=base_is_default, db_path=db_path, existing_connection=conn)
    if not saved:
        return False, unit_message
    unit_error = _save_unit_rows(cursor, conn, product_id, unit_rows, cost, selling, db_path)
    if unit_error:
        return False, unit_error
    if extras and any(extras.values()):
        from core.investors import apply_product_change

        if blocked is not None:
            return False, "الخدمات والممولين متاحين في نظام المخزون الحالي بس."
        extras_error = apply_product_change(cursor, product_id, {"stock": 0, "cost": cost}, extras)
        if extras_error:
            return False, extras_error
    return True, {"message": "تمت إضافة المنتج.", "sku": sku_text, "id": product_id}


def add_product(sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id, db_path=DEFAULT_DB_PATH, base_unit_name=None, units=None, extras=None):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        saved, payload = insert_product(
            conn, cursor, blocked, sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id,
            db_path=db_path, base_unit_name=base_unit_name, units=units, extras=extras,
        )
        if not saved:
            conn.rollback()
            return False, payload
        conn.commit()
        return True, payload
    except sqlite3.IntegrityError as error:
        conn.rollback()
        return False, _integrity_message(error)
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def update_product(product_id, sku, name, category_id, cost_price, selling_price, stock_quantity, reorder_level, supplier_id, db_path=DEFAULT_DB_PATH, units=None, extras=None):
    from core.investors import apply_product_change, product_state

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        cursor.execute("SELECT stock_quantity, cost_price FROM products WHERE id=?", (product_id,))
        current = cursor.fetchone()
        if current is None:
            conn.rollback()
            return False, "المنتج غير موجود"
        current_stock = int(current["stock_quantity"] or 0)
        if blocked is not None:
            cost_price = current["cost_price"]
            if stock_quantity in (None, ""):
                stock_quantity = current_stock
        fields, error = _validate_product_input(
            cursor, product_id, sku, name, category_id, supplier_id, cost_price, selling_price, stock_quantity, reorder_level, sku_required=True
        )
        if error:
            conn.rollback()
            return False, error
        unit_rows, error = _normalize_unit_rows(units)
        if error:
            conn.rollback()
            return False, error
        if blocked is not None and fields["stock_quantity"] != current_stock:
            conn.rollback()
            return blocked
        before = product_state(cursor, product_id)
        stored_cost = fields["cost_price"]
        stored_selling = fields["selling_price"]
        cursor.execute(
            """
            UPDATE products
            SET sku=?, name=?, category_id=?, cost_price=?, selling_price=?, stock_quantity=?, reorder_level=?, supplier_id=?
            WHERE id=?
            """,
            (fields["sku"], fields["name"], category_id, stored_cost, stored_selling, fields["stock_quantity"], fields["reorder_level"], supplier_id, product_id),
        )
        cursor.execute("SELECT id FROM product_units WHERE product_id=? AND is_active=1 LIMIT 1", (product_id,))
        if cursor.fetchone() is None:
            saved, unit_message = ensure_product_unit(product_id, "Piece", 1, cost_price=stored_cost, selling_price=stored_selling, is_default=True, db_path=db_path, existing_connection=conn)
            if not saved:
                conn.rollback()
                return False, unit_message
        else:
            # Product prices are per base unit, so only the base unit row follows them.
            # A carton keeps its own price instead of taking the piece price.
            base_unit_id = None
            if _column_exists(cursor, "products", "base_unit_id"):
                cursor.execute("SELECT base_unit_id FROM products WHERE id=?", (product_id,))
                base_unit_id = cursor.fetchone()["base_unit_id"]
            if base_unit_id is not None:
                cursor.execute(
                    "UPDATE product_units SET cost_price=?, selling_price=?, updated_at=? WHERE product_id=? AND unit_id=?",
                    (stored_cost, stored_selling, _now_str(), product_id, base_unit_id),
                )
            else:
                cursor.execute(
                    "UPDATE product_units SET cost_price=?, selling_price=?, updated_at=? WHERE product_id=? AND pieces_per_unit=1",
                    (stored_cost, stored_selling, _now_str(), product_id),
                )
        unit_error = _save_unit_rows(cursor, conn, product_id, unit_rows, stored_cost, stored_selling, db_path)
        if unit_error:
            conn.rollback()
            return False, unit_error
        if blocked is None:
            extras_error = apply_product_change(cursor, product_id, before, extras)
        else:
            extras_error = "الخدمات والممولين متاحين في نظام المخزون الحالي بس." if extras and any(extras.values()) else None
        if extras_error:
            conn.rollback()
            return False, extras_error
        conn.commit()
        return True, "تم حفظ المنتج."
    except sqlite3.IntegrityError as error:
        conn.rollback()
        return False, _integrity_message(error)
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def delete_product(product_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT id, stock_quantity_decimal FROM products WHERE id=?", (product_id,))
        product = cursor.fetchone()
        if product is None:
            conn.rollback()
            return False, "المنتج غير موجود"
        if _product_has_financial_history(cursor, product):
            conn.rollback()
            return False, "لا يمكن حذف منتج له مخزون عشري أو حركة شراء أو بيع أو مرتجع أو تسوية أو رصيد افتتاحي."
        cursor.execute("DELETE FROM products WHERE id=?", (product_id,))
        conn.commit()
        return True, "تم حذف المنتج بنجاح!"
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "خطأ: لا يمكن حذف المنتج لارتباطه بعمليات بيع أو فواتير سابقة."
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def _base_unit_is_locked(cursor, product):
    from core.phase3_purchasing import PHASE3_CUTOVER_ID
    from core.phase5_operations import _has_posted_opening, _is_exact_zero

    if _has_posted_opening(cursor, product["id"], PHASE3_CUTOVER_ID):
        return True
    if product["stock_quantity_decimal"] not in (None, "") and not _is_exact_zero(product["stock_quantity_decimal"]):
        return True
    return _product_movement_exists(cursor, product["id"])


def _product_has_financial_history(cursor, product):
    from core.phase5_operations import _is_exact_zero

    if product["stock_quantity_decimal"] not in (None, "") and not _is_exact_zero(product["stock_quantity_decimal"]):
        return True
    return _product_movement_exists(cursor, product["id"])


def _product_movement_exists(cursor, product_id):
    checks = (
        ("sale_items", "product_id"),
        ("sale_return_items", "product_id"),
        ("purchase_returns", "product_id"),
        ("inventory_adjustments", "product_id"),
        ("phase4_sale_lines", "product_id"),
        ("phase4_customer_return_lines", "product_id"),
        ("opening_balances", "product_id"),
    )
    for table_name, column_name in checks:
        if not _table_exists(cursor, table_name) or not _column_exists(cursor, table_name, column_name):
            continue
        cursor.execute(f"SELECT 1 FROM {table_name} WHERE {column_name}=? LIMIT 1", (product_id,))
        if cursor.fetchone() is not None:
            return True
    if _table_exists(cursor, "purchase_order_items") and _table_exists(cursor, "purchase_orders"):
        cursor.execute(
            """
            SELECT 1 FROM purchase_order_items poi
            JOIN purchase_orders po ON po.id = poi.po_id
            WHERE poi.product_id=? AND po.status=?
            LIMIT 1
            """,
            (product_id, "تم الاستلام"),
        )
        if cursor.fetchone() is not None:
            return True
    return False


def adjust_stock(product_id, new_quantity, db_path=DEFAULT_DB_PATH):
    from core.investors import apply_product_change, product_state

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            conn.rollback()
            return blocked
        cursor.execute("SELECT 1 FROM products WHERE id=?", (product_id,))
        if cursor.fetchone() is None:
            conn.rollback()
            return False, "المنتج غير موجود"
        before = product_state(cursor, product_id)
        cursor.execute("UPDATE products SET stock_quantity=? WHERE id=?", (new_quantity, product_id))
        error = apply_product_change(cursor, product_id, before)
        if error:
            conn.rollback()
            return False, error
        conn.commit()
        return True, "تم تعديل كمية المخزون بنجاح."
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


CATEGORY_NAME_MAX_LENGTH = 80
CATEGORY_DESCRIPTION_MAX_LENGTH = 200
_ARABIC_DIACRITICS = re.compile(r"[ً-ْٰـ]")
_ARABIC_LETTER_VARIANTS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه"})


def _clean_category_text(value):
    return " ".join(str(value or "").split())


def category_name_key(name):
    """Comparison key so spelling variants such as أدوات / ادوات count as one name."""
    text = _ARABIC_DIACRITICS.sub("", _clean_category_text(name))
    return text.translate(_ARABIC_LETTER_VARIANTS).casefold()


def _validate_category_fields(name, description, code):
    from core.phase6_catalog import normalize_category_code

    clean_name = _clean_category_text(name)
    clean_description = _clean_category_text(description)
    if not clean_name:
        return None, "اسم التصنيف مطلوب."
    if len(clean_name) > CATEGORY_NAME_MAX_LENGTH:
        return None, f"اسم التصنيف أطول من {CATEGORY_NAME_MAX_LENGTH} حرفاً."
    if len(clean_description) > CATEGORY_DESCRIPTION_MAX_LENGTH:
        return None, f"الوصف أطول من {CATEGORY_DESCRIPTION_MAX_LENGTH} حرفاً."
    stored_code = None
    if str(code or "").strip():
        stored_code = normalize_category_code(code)
        if stored_code is None:
            return None, "رمز التصنيف يجب أن يكون حروفاً إنجليزية من 1 إلى 10."
    return (clean_name, clean_description, stored_code), None


def _category_conflict(cursor, name, code, exclude_id=None):
    key = category_name_key(name)
    has_code = _column_exists(cursor, "categories", "code")
    columns = "id, name, code" if has_code else "id, name, NULL AS code"
    cursor.execute(f"SELECT {columns} FROM categories")
    for row in cursor.fetchall():
        if exclude_id is not None and row["id"] == exclude_id:
            continue
        if category_name_key(row["name"]) == key:
            return f"يوجد تصنيف بنفس الاسم: «{row['name']}»."
        if code and row["code"] == code:
            return f"الرمز «{code}» مستخدم في تصنيف «{row['name']}»."
    return None


def get_all_categories(db_path=DEFAULT_DB_PATH):
    """Categories with their product count and, for coded ones, the next SKU."""
    from core.phase6_catalog import highest_category_sequences, next_sku_for_code

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT c.*, COUNT(p.id) AS product_count
            FROM categories c
            LEFT JOIN products p ON p.category_id = c.id
            GROUP BY c.id
            ORDER BY c.name
            """
        )
        rows = [dict(row) for row in cursor.fetchall()]
        codes = [row.get("code") for row in rows if row.get("code")]
        highest = highest_category_sequences(cursor, codes)
    finally:
        conn.close()
    for row in rows:
        code = row.get("code") or None
        row["code"] = code
        row["next_sku"] = next_sku_for_code(code, highest[code]) if code else None
        row["code_locked"] = bool(code and highest[code] > 0)
    return rows


def add_category(name, description, db_path=DEFAULT_DB_PATH, code=None):
    fields, error = _validate_category_fields(name, description, code)
    if error:
        return False, error
    clean_name, clean_description, stored_code = fields
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        has_code = _column_exists(cursor, "categories", "code")
        if stored_code is not None and not has_code:
            conn.rollback()
            return False, "رمز التصنيف غير متاح في قاعدة البيانات هذه."
        conflict = _category_conflict(cursor, clean_name, stored_code)
        if conflict:
            conn.rollback()
            return False, conflict
        if has_code:
            cursor.execute(
                "INSERT INTO categories (code, name, description) VALUES (?, ?, ?)",
                (stored_code, clean_name, clean_description),
            )
        else:
            cursor.execute("INSERT INTO categories (name, description) VALUES (?, ?)", (clean_name, clean_description))
        category_id = cursor.lastrowid
        conn.commit()
        return True, {"message": "تمت إضافة التصنيف.", "id": category_id, "code": stored_code}
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "هذا التصنيف أو رمزه موجود مسبقاً."
    finally:
        conn.close()


def update_category(category_id, name, description, code=None, db_path=DEFAULT_DB_PATH):
    """Rename a category or set its code. A code already used for SKUs cannot change."""
    from core.phase6_catalog import highest_category_sequences

    fields, error = _validate_category_fields(name, description, code)
    if error:
        return False, error
    clean_name, clean_description, stored_code = fields
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        has_code = _column_exists(cursor, "categories", "code")
        columns = "id, code" if has_code else "id, NULL AS code"
        cursor.execute(f"SELECT {columns} FROM categories WHERE id=?", (category_id,))
        current = cursor.fetchone()
        if current is None:
            conn.rollback()
            return False, {"status_code": 404, "detail": "التصنيف غير موجود."}
        if stored_code is not None and not has_code:
            conn.rollback()
            return False, "رمز التصنيف غير متاح في قاعدة البيانات هذه."
        old_code = current["code"] or None
        if old_code and old_code != stored_code and highest_category_sequences(cursor, [old_code])[old_code] > 0:
            conn.rollback()
            return False, f"لا يمكن تغيير الرمز «{old_code}» لأن منتجات لها SKU مولّد منه."
        conflict = _category_conflict(cursor, clean_name, stored_code, exclude_id=category_id)
        if conflict:
            conn.rollback()
            return False, conflict
        if has_code:
            cursor.execute(
                "UPDATE categories SET name=?, description=?, code=? WHERE id=?",
                (clean_name, clean_description, stored_code, category_id),
            )
        else:
            cursor.execute("UPDATE categories SET name=?, description=? WHERE id=?", (clean_name, clean_description, category_id))
        conn.commit()
        return True, {"message": "تم حفظ التصنيف.", "id": category_id, "code": stored_code}
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "هذا التصنيف أو رمزه موجود مسبقاً."
    finally:
        conn.close()


def delete_category(category_id, db_path=DEFAULT_DB_PATH):
    """Delete an empty category. A category that still has products is refused."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT name FROM categories WHERE id=?", (category_id,))
        row = cursor.fetchone()
        if row is None:
            conn.rollback()
            return False, {"status_code": 404, "detail": "التصنيف غير موجود."}
        cursor.execute("SELECT COUNT(*) FROM products WHERE category_id=?", (category_id,))
        count = cursor.fetchone()[0]
        if count:
            conn.rollback()
            return False, f"لا يمكن حذف «{row['name']}» لأن فيه {count} منتج. انقل المنتجات لتصنيف آخر أولاً."
        cursor.execute("DELETE FROM categories WHERE id=?", (category_id,))
        conn.commit()
        return True, {"message": "تم حذف التصنيف.", "id": category_id}
    finally:
        conn.close()


def get_all_customers(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM customers ORDER BY name")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_generic_customer_id(db_path=DEFAULT_DB_PATH):
    """Return the generic walk-in customer id when such a record exists."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    customer_id = _get_generic_customer_id(cursor)
    conn.close()
    return customer_id


def add_customer(name, phone, email, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO customers (name, phone, email) VALUES (?, ?, ?)", (name, phone, email))
        conn.commit()
        return True, "تم تسجيل العميل بنجاح."
    except sqlite3.IntegrityError:
        return False, "يوجد عميل مسجل بنفس رقم الهاتف."
    finally:
        conn.close()


def update_customer(cust_id, name, phone, email, points, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE customers SET name=?, phone=?, email=?, loyalty_points=? WHERE id=?", (name, phone, email, points, cust_id))
        conn.commit()
        return True, "تم تحديث بيانات العميل بنجاح."
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_customer_sales(customer_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM sales WHERE customer_id = ? ORDER BY sale_date DESC", (customer_id,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def delete_customer(cust_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT id, name, phone FROM customers WHERE id=?", (cust_id,))
    customer = cursor.fetchone()
    if _is_generic_customer_row(customer):
        conn.close()
        return False, "لا يمكن حذف العميل الافتراضي العام."
    try:
        cursor.execute("DELETE FROM customers WHERE id=?", (cust_id,))
        conn.commit()
        return True, "تم حذف العميل بنجاح."
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_all_suppliers(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM suppliers ORDER BY name")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def add_supplier(name, contact, phone, email, address, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO suppliers (name, contact_person, phone, email, address) VALUES (?, ?, ?, ?, ?)", (name, contact, phone, email, address))
        conn.commit()
        return True, "تمت إضافة المورّد بنجاح."
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_all_purchase_orders(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT po.*, s.name AS supplier_name
        FROM purchase_orders po
        JOIN suppliers s ON po.supplier_id = s.id
        ORDER BY po.po_date DESC
        """
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_po_items(po_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT poi.*, p.name AS product_name, p.sku
        FROM purchase_order_items poi
        JOIN products p ON poi.product_id = p.id
        WHERE poi.po_id = ?
        """,
        (po_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def create_purchase_order(supplier_id, items, total_cost, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO purchase_orders (po_date, supplier_id, total_cost, status) VALUES (?, ?, ?, ?)", (_now_str(), supplier_id, round_amount(total_cost), "قيد الانتظار"))
        po_id = cursor.lastrowid
        for product_id, quantity, unit_cost in items:
            cursor.execute("INSERT INTO purchase_order_items (po_id, product_id, quantity, unit_cost) VALUES (?, ?, ?, ?)", (po_id, product_id, quantity, round_amount(unit_cost)))
        conn.commit()
        return True, "تم إنشاء أمر الشراء بنجاح!"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def _apply_last_purchase_cost(cursor, item):
    """Make the received price the product cost. Selling prices are not changed."""
    piece_cost = float(Decimal(item["base_unit_cost"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    now = _now_str()
    cursor.execute("UPDATE products SET cost_price=? WHERE id=?", (piece_cost, item["product_id"]))
    cursor.execute(
        "UPDATE product_units SET cost_price=?, updated_at=? WHERE product_id=? AND pieces_per_unit=1",
        (piece_cost, now, item["product_id"]),
    )
    cursor.execute(
        "UPDATE product_units SET cost_price=?, updated_at=? WHERE id=? AND product_id=? AND pieces_per_unit<>1",
        (float(item["purchase_unit_cost_decimal"]), now, item["purchase_unit_id"], item["product_id"]),
    )


def mark_po_received(po_id, db_path=DEFAULT_DB_PATH):
    """Receive an order into the legacy stock, counted in base pieces."""
    from core.investors import get_extras, record_purchase

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            conn.rollback()
            return blocked
        cursor.execute("SELECT status FROM purchase_orders WHERE id=?", (po_id,))
        row = cursor.fetchone()
        if not row:
            return False, "أمر الشراء غير موجود."
        if row["status"] == "تم الاستلام":
            return False, "أمر الشراء مسجل كـ 'تم الاستلام' مسبقاً."

        cursor.execute("UPDATE purchase_orders SET status='تم الاستلام' WHERE id=?", (po_id,))
        cursor.execute("SELECT * FROM purchase_order_items WHERE po_id=? ORDER BY id", (po_id,))
        for item in cursor.fetchall():
            if get_extras(cursor, item["product_id"])["is_service"]:
                conn.rollback()
                return False, "أمر الشراء فيه خدمة، والخدمات مالهاش مخزون."
            if "base_quantity_decimal" not in item.keys() or item["base_quantity_decimal"] is None:
                cursor.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id=?", (item["quantity"], item["product_id"]))
                record_purchase(cursor, item["product_id"], item["quantity"], item["quantity"] * item["unit_cost"])
                continue
            pieces = Decimal(item["base_quantity_decimal"])
            if pieces != pieces.to_integral_value():
                conn.rollback()
                return False, "كمية الاستلام بالقطعة يجب أن تكون رقماً صحيحاً. راجع الكمية وعدد القطع في الوحدة."
            cursor.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id=?", (int(pieces), item["product_id"]))
            _apply_last_purchase_cost(cursor, item)
            record_purchase(cursor, item["product_id"], pieces, Decimal(item["quantity_decimal"]) * Decimal(item["purchase_unit_cost_decimal"]))
        conn.commit()
        return True, "تم استلام أمر الشراء وإضافة الكميات إلى المخزون بنجاح!"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_active_pos_session(db_path=DEFAULT_DB_PATH):
    """Return the currently open POS session, if any."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM pos_sessions WHERE status='OPEN' ORDER BY opened_at DESC LIMIT 1")
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_pos_session(session_id, db_path=DEFAULT_DB_PATH):
    """Return a POS session by its id."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM pos_sessions WHERE id=?", (session_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_pos_sessions(limit=None, db_path=DEFAULT_DB_PATH):
    """Return POS session history ordered from newest to oldest."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    sql = "SELECT * FROM pos_sessions ORDER BY opened_at DESC"
    params = ()
    if limit:
        sql += " LIMIT ?"
        params = (limit,)
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def open_pos_session(opening_balance, notes=None, db_path=DEFAULT_DB_PATH, opened_by_user_id=None):
    """Open a new cashier session if no other session is currently open."""
    try:
        opening_balance = _ensure_non_negative_amount(opening_balance)
    except ValueError:
        return False, "الرصيد الافتتاحي غير صحيح"
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM pos_sessions WHERE status='OPEN' LIMIT 1")
        if cursor.fetchone():
            return False, "يوجد بالفعل جلسة مفتوحة"
        cursor.execute(
            "INSERT INTO pos_sessions (opened_at, opening_balance, status, opening_notes, opened_by_user_id) VALUES (?, ?, 'OPEN', ?, ?)",
            (_now_str(), opening_balance, (notes or "").strip() or None, opened_by_user_id),
        )
        session_id = cursor.lastrowid
        conn.commit()
        return True, session_id
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "يوجد بالفعل جلسة مفتوحة"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def _get_open_session_or_error(cursor, session_id):
    cursor.execute("SELECT * FROM pos_sessions WHERE id=?", (session_id,))
    session = cursor.fetchone()
    if not session:
        return None, "لا توجد جلسة بيع مفتوحة"
    if session["status"] != "OPEN":
        return None, "لا يمكن تسجيل عملية على جلسة مغلقة"
    return session, None


def _aggregate_payment_totals(rows, amount_key, method_key):
    totals = {
        PAYMENT_BUCKET_CASH: 0.0,
        PAYMENT_BUCKET_CARD: 0.0,
        PAYMENT_BUCKET_ELECTRONIC: 0.0,
        PAYMENT_BUCKET_OTHER: 0.0,
        "total": 0.0,
    }
    for row in rows:
        amount = round_amount(row[amount_key] or 0.0)
        bucket = classify_payment_method(row[method_key])
        totals[bucket] += amount
        totals["total"] += amount
    for key in list(totals.keys()):
        totals[key] = round_amount(totals[key])
    return totals


def get_session_expenses(session_id, db_path=DEFAULT_DB_PATH):
    """Return all expenses for the selected POS session."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM expenses WHERE session_id=? ORDER BY expense_date DESC, id DESC", (session_id,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_expense(expense_id, db_path=DEFAULT_DB_PATH):
    """Return a single expense record."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM expenses WHERE id=?", (expense_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_expenses_summary(session_id, db_path=DEFAULT_DB_PATH):
    """Return total and categorized expense metrics for a session."""
    expenses = get_session_expenses(session_id, db_path=db_path)
    totals = _aggregate_payment_totals(expenses, "amount", "payment_method")
    by_category = {}
    for expense in expenses:
        category = expense["category"]
        by_category[category] = round_amount(by_category.get(category, 0.0) + expense["amount"])
    return {
        "expense_count": len(expenses),
        "total_expenses": totals["total"],
        "cash_expenses": totals[PAYMENT_BUCKET_CASH],
        "non_cash_expenses": round_amount(totals[PAYMENT_BUCKET_CARD] + totals[PAYMENT_BUCKET_ELECTRONIC] + totals[PAYMENT_BUCKET_OTHER]),
        "card_expenses": totals[PAYMENT_BUCKET_CARD],
        "electronic_expenses": totals[PAYMENT_BUCKET_ELECTRONIC],
        "other_expenses": totals[PAYMENT_BUCKET_OTHER],
        "expenses_by_category": by_category,
    }


def add_expense(session_id, category, description, amount, payment_method="كاش", reference_number=None, notes=None, db_path=DEFAULT_DB_PATH, user_id=None):
    """Add a new session expense after validating the active session."""
    category = (category or "").strip()
    description = (description or "").strip()
    payment_method = (payment_method or "").strip()
    reference_number = (reference_number or "").strip() or None
    notes = (notes or "").strip() or None
    if not category:
        return False, "نوع المصروف مطلوب"
    if not description:
        return False, "الوصف مطلوب"
    if not payment_method:
        return False, "طريقة الدفع مطلوبة"
    try:
        amount = _ensure_non_negative_amount(amount, allow_zero=False)
    except ValueError:
        return False, "يجب أن يكون مبلغ المصروف أكبر من صفر"

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        _, error_message = _get_open_session_or_error(cursor, session_id)
        if error_message:
            return False, "لا توجد جلسة كاشير مفتوحة"
        cursor.execute(
            """
            INSERT INTO expenses (session_id, expense_date, category, description, amount, payment_method, reference_number, notes, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, _now_str(), category, description, amount, payment_method, reference_number, notes, user_id),
        )
        expense_id = cursor.lastrowid
        conn.commit()
        return True, expense_id
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def delete_expense(expense_id, db_path=DEFAULT_DB_PATH, user_id=None):
    """Cancel an expense while its session is open. A copy stays in ``cancelled_expenses``."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT e.id, s.status
            FROM expenses e
            JOIN pos_sessions s ON e.session_id = s.id
            WHERE e.id=?
            """,
            (expense_id,),
        )
        row = cursor.fetchone()
        if not row:
            return False, "المصروف غير موجود"
        if row["status"] != "OPEN":
            return False, "لا يمكن تعديل عملية مالية بعد إغلاق الجلسة"
        cursor.execute(
            """
            INSERT INTO cancelled_expenses (expense_id, session_id, expense_date, category, description, amount, payment_method, user_id, cancelled_by_user_id, cancelled_at)
            SELECT id, session_id, expense_date, category, description, amount, payment_method, user_id, ?, ? FROM expenses WHERE id=?
            """,
            (user_id, _now_str(), expense_id),
        )
        cursor.execute("DELETE FROM expenses WHERE id=?", (expense_id,))
        conn.commit()
        return True, "تم حذف المصروف بنجاح"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def record_sale(customer_id, items, total_amount, discount, tax_amount, payment_method, session_id=None, db_path=DEFAULT_DB_PATH, user_id=None):
    """Record a sale atomically. items is a list of product, quantity, price, and subtotal."""
    from core.investors import get_extras, record_sold_line

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            conn.rollback()
            return blocked
        total_amount = _ensure_non_negative_amount(total_amount)
        discount = _ensure_non_negative_amount(discount)
        tax_amount = _ensure_non_negative_amount(tax_amount)
        if not items:
            return False, "سلة المشتريات فارغة"

        if session_id is not None:
            _, error_message = _get_open_session_or_error(cursor, session_id)
            if error_message:
                return False, error_message

        cursor.execute(
            """
            INSERT INTO sales (sale_date, customer_id, total_amount, discount, tax_amount, payment_method, session_id, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_now_str(), customer_id, total_amount, discount, tax_amount, payment_method, session_id, user_id),
        )
        sale_id = cursor.lastrowid

        for item in items:
            product_id = item["product_id"]
            quantity = int(item["quantity"])
            unit_price = round_amount(item.get("unit_price", 0.0))
            subtotal = round_amount(item.get("subtotal", 0.0))
            if quantity <= 0:
                raise ValueError("invalid_quantity")

            cursor.execute("SELECT stock_quantity, selling_price FROM products WHERE id=?", (product_id,))
            product_row = cursor.fetchone()
            if not product_row:
                return False, "أحد المنتجات لم يعد موجودًا"

            product_unit_id = item.get("product_unit_id")
            unit_name = item.get("unit_name")
            pieces_per_unit = item.get("pieces_per_unit")
            if product_unit_id is not None:
                cursor.execute(
                    "SELECT pu.pieces_per_unit, pu.selling_price, u.name AS unit_name FROM product_units pu JOIN units u ON u.id = pu.unit_id WHERE pu.id=? AND pu.product_id=? AND pu.is_active=1",
                    (product_unit_id, product_id),
                )
                unit_row = cursor.fetchone()
                if unit_row:
                    pieces_per_unit = unit_row["pieces_per_unit"]
                    unit_name = unit_name or unit_row["unit_name"]
                    if unit_price == 0:
                        unit_price = round_amount(unit_row["selling_price"])
            elif pieces_per_unit is None:
                cursor.execute(
                    """
                    SELECT pu.pieces_per_unit, u.name AS unit_name
                    FROM product_units pu
                    JOIN units u ON pu.unit_id = u.id
                    WHERE pu.product_id=? AND pu.is_active=1
                    ORDER BY pu.is_default DESC, pu.id ASC
                    LIMIT 1
                    """,
                    (product_id,),
                )
                default_unit = cursor.fetchone()
                if default_unit:
                    pieces_per_unit = default_unit["pieces_per_unit"]
                    unit_name = unit_name or default_unit["unit_name"]
                else:
                    pieces_per_unit = 1
                    unit_name = unit_name or "Piece"

            if pieces_per_unit is None:
                pieces_per_unit = 1

            required_base_quantity = calculate_base_quantity(quantity, pieces_per_unit)
            extras = get_extras(cursor, product_id)
            if not extras["is_service"] and product_row["stock_quantity"] < required_base_quantity:
                return False, "الكمية المطلوبة غير متوفرة في المخزون"

            if unit_price <= 0 and product_row["selling_price"] > 0:
                unit_price = round_amount(product_row["selling_price"])

            if subtotal <= 0:
                subtotal = round_amount(quantity * unit_price)

            cursor.execute(
                """
                INSERT INTO sale_items (sale_id, product_id, product_unit_id, unit_name, quantity, unit_price, pieces_per_unit, base_quantity, subtotal)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sale_id, product_id, product_unit_id, unit_name, quantity, unit_price, pieces_per_unit, required_base_quantity, subtotal),
            )
            record_sold_line(cursor, cursor.lastrowid, product_id, required_base_quantity, extras)
            if not extras["is_service"]:
                cursor.execute("UPDATE products SET stock_quantity = stock_quantity - ? WHERE id=?", (required_base_quantity, product_id))

        generic_customer_id = _get_generic_customer_id(cursor)
        if customer_id and customer_id != generic_customer_id:
            points_earned = calculate_loyalty_points(total_amount)
            if points_earned > 0:
                cursor.execute("UPDATE customers SET loyalty_points = loyalty_points + ? WHERE id=?", (points_earned, customer_id))

        conn.commit()
        return True, sale_id
    except ValueError:
        conn.rollback()
        return False, "بيانات البيع غير صحيحة"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_recent_sales(limit=50, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT s.*, c.name AS customer_name
        FROM sales s
        LEFT JOIN customers c ON s.customer_id = c.id
        ORDER BY s.sale_date DESC
        LIMIT ?
        """,
        (limit,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_sale_details(sale_id, db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    from core.phase4_sales import decimal_invoice_lines

    decimal_lines = decimal_invoice_lines(cursor, sale_id)
    if decimal_lines:
        conn.close()
        return decimal_lines
    cursor.execute(
        """
        SELECT si.*, p.name AS product_name, p.sku
        FROM sale_items si
        JOIN products p ON si.product_id = p.id
        WHERE si.sale_id = ?
        ORDER BY si.id
        """,
        (sale_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_sale_for_return(sale_id, db_path=DEFAULT_DB_PATH):
    """Return sale header details enriched with return totals for refund workflows."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT s.*, c.name AS customer_name,
               COALESCE(SUM(si.subtotal), 0) AS subtotal_amount,
               COALESCE((SELECT SUM(sr.total_amount) FROM sale_returns sr WHERE sr.original_sale_id = s.id), 0) AS returned_total
        FROM sales s
        LEFT JOIN customers c ON s.customer_id = c.id
        LEFT JOIN sale_items si ON si.sale_id = s.id
        WHERE s.id = ?
        GROUP BY s.id, c.name
        """,
        (sale_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        return None
    from core.phase4_sales import decimal_invoice_lines, decimal_returned_cash

    decimal_lines = decimal_invoice_lines(cursor, sale_id)
    decimal_cash = decimal_returned_cash(cursor, sale_id)
    conn.close()
    sale = dict(row)
    if decimal_lines:
        sale["subtotal_amount"] = round_amount(sum((Decimal(str(line["subtotal"])) for line in decimal_lines), Decimal("0")))
        sale["line_source"] = "decimal"
    sale["subtotal_amount"] = round_amount(sale["subtotal_amount"])
    sale["returned_total"] = round_amount(Decimal(str(sale["returned_total"])) + decimal_cash)
    sale["remaining_returnable_amount"] = round_amount(max(Decimal("0"), Decimal(str(sale["total_amount"])) - Decimal(str(sale["returned_total"]))))
    return sale


SALES_PAGE_SIZE_MAX = 200
_SALES_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_sales_date(value, label):
    if value in (None, ""):
        return True, None
    text = str(value).strip()
    if not _SALES_DATE_PATTERN.match(text):
        return False, f"{label} يجب أن يكون بالشكل YYYY-MM-DD."
    try:
        return True, datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return False, f"{label} غير صحيح."


def _sales_returned_sql(cursor):
    """SQL expression for the amount returned against sale ``s`` in both storage modes."""
    expression = "COALESCE((SELECT SUM(sr.total_amount) FROM sale_returns sr WHERE sr.original_sale_id = s.id), 0)"
    if _table_exists(cursor, "phase4_customer_returns"):
        expression += " + COALESCE((SELECT SUM(CAST(pr.total_amount AS REAL)) FROM phase4_customer_returns pr WHERE pr.original_sale_id = s.id), 0)"
    return f"({expression})"


def _sales_line_count_sql(cursor):
    expression = "(SELECT COUNT(*) FROM sale_items si WHERE si.sale_id = s.id)"
    if _table_exists(cursor, "phase4_sale_lines"):
        expression = f"({expression} + (SELECT COUNT(*) FROM phase4_sale_lines pl WHERE pl.sale_id = s.id))"
    return expression


def search_sales(
    query=None,
    date_from=None,
    date_to=None,
    payment_method=None,
    returns=None,
    page=1,
    page_size=50,
    db_path=DEFAULT_DB_PATH,
):
    """Search sale invoices for the invoices screen.

    ``query`` matches the invoice number exactly, or the customer name/phone,
    product name or SKU. ``returns`` is ``"with"``, ``"without"`` or empty.
    Dates are inclusive calendar days. The summary covers every matching
    invoice, not just the current page.
    """
    ok, start = _parse_sales_date(date_from, "تاريخ البداية")
    if not ok:
        return False, start
    ok, end = _parse_sales_date(date_to, "تاريخ النهاية")
    if not ok:
        return False, end
    if start and end and start > end:
        return False, "تاريخ البداية بعد تاريخ النهاية."
    if returns not in (None, "", "with", "without"):
        return False, "فلتر المرتجعات غير صحيح."
    try:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), SALES_PAGE_SIZE_MAX))
    except (TypeError, ValueError):
        return False, "رقم الصفحة غير صحيح."

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        returned_sql = _sales_returned_sql(cursor)
        filters = []
        parameters = []
        if start:
            filters.append("s.sale_date >= ?")
            parameters.append(start.strftime("%Y-%m-%d"))
        if end:
            filters.append("s.sale_date < ?")
            parameters.append((end + timedelta(days=1)).strftime("%Y-%m-%d"))
        method = (payment_method or "").strip()
        if method:
            filters.append("s.payment_method = ?")
            parameters.append(method)
        text = re.sub(r"\s+", " ", str(query or "")).strip().lstrip("#")
        if text:
            like = f"%{text.lower()}%"
            product_match = (
                "EXISTS (SELECT 1 FROM sale_items si JOIN products p ON p.id = si.product_id "
                "WHERE si.sale_id = s.id AND (lower(p.name) LIKE ? OR lower(p.sku) LIKE ?))"
            )
            product_parameters = [like, like]
            if _table_exists(cursor, "phase4_sale_lines"):
                product_match = (
                    f"({product_match} OR EXISTS (SELECT 1 FROM phase4_sale_lines pl JOIN products p ON p.id = pl.product_id "
                    "WHERE pl.sale_id = s.id AND (lower(p.name) LIKE ? OR lower(p.sku) LIKE ?)))"
                )
                product_parameters += [like, like]
            clauses = ["lower(COALESCE(c.name, '')) LIKE ?", "COALESCE(c.phone, '') LIKE ?", product_match]
            clause_parameters = [like, f"%{text}%", *product_parameters]
            if text.isdigit():
                clauses.insert(0, "s.id = ?")
                clause_parameters.insert(0, int(text))
            filters.append(f"({' OR '.join(clauses)})")
            parameters.extend(clause_parameters)
        if returns == "with":
            filters.append(f"{returned_sql} > 0")
        elif returns == "without":
            filters.append(f"{returned_sql} = 0")
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        base = f"FROM sales s LEFT JOIN customers c ON c.id = s.customer_id LEFT JOIN users u ON u.id = s.user_id {where}"

        cursor.execute(
            f"SELECT COUNT(*) AS count, COALESCE(SUM(s.total_amount), 0) AS total, COALESCE(SUM({returned_sql}), 0) AS returned {base}",
            parameters,
        )
        totals = cursor.fetchone()
        cursor.execute(
            f"""
            SELECT s.id, s.sale_date, s.total_amount, s.discount, s.tax_amount, s.payment_method, s.session_id,
                   c.name AS customer_name, c.phone AS customer_phone, u.username AS cashier_name,
                   {_sales_line_count_sql(cursor)} AS line_count,
                   {returned_sql} AS returned_amount
            {base}
            ORDER BY s.sale_date DESC, s.id DESC
            LIMIT ? OFFSET ?
            """,
            [*parameters, page_size, (page - 1) * page_size],
        )
        items = []
        for row in cursor.fetchall():
            item = dict(row)
            total = Decimal(str(item["total_amount"] or 0))
            returned = Decimal(str(item["returned_amount"] or 0))
            item["total_amount"] = round_amount(total)
            item["returned_amount"] = round_amount(returned)
            item["net_amount"] = round_amount(max(Decimal("0"), total - returned))
            item["return_status"] = "none" if returned <= 0 else "full" if returned >= total else "partial"
            items.append(item)
        cursor.execute("SELECT DISTINCT payment_method FROM sales WHERE payment_method IS NOT NULL AND payment_method <> '' ORDER BY payment_method")
        methods = [row[0] for row in cursor.fetchall()]
    finally:
        conn.close()

    count = totals["count"]
    total_amount = Decimal(str(totals["total"] or 0))
    returned_amount = Decimal(str(totals["returned"] or 0))
    return True, {
        "items": items,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (count + page_size - 1) // page_size),
        "payment_methods": methods,
        "summary": {
            "count": count,
            "total_amount": round_amount(total_amount),
            "returned_amount": round_amount(returned_amount),
            "net_amount": round_amount(total_amount - returned_amount),
        },
    }


def get_sale_return_history(sale_id, db_path=DEFAULT_DB_PATH):
    """Return documents issued against one sale, from both storage modes, oldest first."""
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sr.id, sr.return_date, sr.total_amount, sr.refund_method, sr.reason, u.username AS user_name
            FROM sale_returns sr
            LEFT JOIN users u ON u.id = sr.user_id
            WHERE sr.original_sale_id = ?
            """,
            (sale_id,),
        )
        rows = [{**dict(row), "source": "legacy"} for row in cursor.fetchall()]
        if _table_exists(cursor, "phase4_customer_returns"):
            cursor.execute(
                "SELECT id, return_date, total_amount, refund_method, reason FROM phase4_customer_returns WHERE original_sale_id = ?",
                (sale_id,),
            )
            rows += [{**dict(row), "user_name": None, "source": "decimal"} for row in cursor.fetchall()]
        cursor.execute("SELECT u.username FROM sales s LEFT JOIN users u ON u.id = s.user_id WHERE s.id = ?", (sale_id,))
        found = cursor.fetchone()
        cashier = found["username"] if found else None
    finally:
        conn.close()
    for row in rows:
        row["total_amount"] = round_amount(Decimal(str(row["total_amount"] or 0)))
    rows.sort(key=lambda row: (row["return_date"] or "", row["id"]))
    return {"cashier_name": cashier, "returns": rows}


def get_previously_returned_quantity(sale_item_id, db_path=DEFAULT_DB_PATH):
    """Return how many units have already been returned for a sale line."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COALESCE(SUM(quantity), 0) FROM sale_return_items WHERE original_sale_item_id=?", (sale_item_id,))
    value = cursor.fetchone()[0] or 0
    conn.close()
    return value


def get_returnable_sale_items(sale_id, db_path=DEFAULT_DB_PATH):
    """Return original sale lines with returned and remaining quantities."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    from core.phase4_sales import decimal_invoice_lines

    decimal_lines = decimal_invoice_lines(cursor, sale_id)
    if decimal_lines:
        conn.close()
        return decimal_lines
    cursor.execute(
        """
        SELECT si.id,
               si.sale_id,
               si.product_id,
               si.quantity,
               si.unit_price,
               si.subtotal,
               p.name AS product_name,
               p.sku,
               COALESCE((SELECT SUM(sri.quantity) FROM sale_return_items sri WHERE sri.original_sale_item_id = si.id), 0) AS returned_quantity
        FROM sale_items si
        JOIN products p ON p.id = si.product_id
        WHERE si.sale_id = ?
        ORDER BY si.id
        """,
        (sale_id,),
    )
    rows = cursor.fetchall()
    conn.close()
    items = []
    for row in rows:
        item = dict(row)
        item["available_return_quantity"] = max(0, item["quantity"] - item["returned_quantity"])
        item["line_source"] = "legacy"
        items.append(item)
    return items


def _allocate_header_amounts(original_items, total_tax, total_discount):
    allocations = {}
    subtotal = sum(_to_decimal(item["subtotal"]) for item in original_items)
    running_tax = Decimal("0.00")
    running_discount = Decimal("0.00")
    total_tax_dec = _to_decimal(total_tax)
    total_discount_dec = _to_decimal(total_discount)
    for index, item in enumerate(original_items):
        line_key = item["id"]
        line_subtotal = _to_decimal(item["subtotal"])
        if subtotal > 0:
            tax_share_raw = total_tax_dec * line_subtotal / subtotal
            discount_share_raw = total_discount_dec * line_subtotal / subtotal
        else:
            tax_share_raw = Decimal("0.00")
            discount_share_raw = Decimal("0.00")
        if index == len(original_items) - 1:
            line_tax = max(Decimal("0.00"), total_tax_dec - running_tax)
            line_discount = max(Decimal("0.00"), total_discount_dec - running_discount)
        else:
            line_tax = Decimal(str(round_amount(tax_share_raw)))
            line_discount = Decimal(str(round_amount(discount_share_raw)))
            running_tax += line_tax
            running_discount += line_discount
        allocations[line_key] = {
            "tax_total": round_amount(line_tax),
            "discount_total": round_amount(line_discount),
        }
    return allocations


def _get_returned_line_amounts(cursor, sale_item_id):
    cursor.execute(
        """
        SELECT COALESCE(SUM(quantity), 0) AS returned_qty,
               COALESCE(SUM(tax_amount), 0) AS returned_tax,
               COALESCE(SUM(discount_amount), 0) AS returned_discount,
               COALESCE(SUM(line_total), 0) AS returned_total
        FROM sale_return_items
        WHERE original_sale_item_id = ?
        """,
        (sale_item_id,),
    )
    row = cursor.fetchone()
    return {
        "returned_qty": row["returned_qty"] or 0,
        "returned_tax": round_amount(row["returned_tax"] or 0.0),
        "returned_discount": round_amount(row["returned_discount"] or 0.0),
        "returned_total": round_amount(row["returned_total"] or 0.0),
    }


def _return_base_quantity(original_item, returned_quantity):
    """Base pieces to restock for a legacy return: returned units x the sold line's pieces per unit."""
    sold_quantity = Decimal(str(original_item.get("quantity") or 0))
    sold_base = Decimal(str(original_item.get("base_quantity") or 0))
    if sold_quantity > 0 and sold_base > 0:
        pieces_per_unit = sold_base / sold_quantity
    else:
        pieces_per_unit = Decimal(str(original_item.get("pieces_per_unit") or 1))
    pieces = Decimal(returned_quantity) * pieces_per_unit
    return int(pieces) if pieces == pieces.to_integral_value() else float(pieces)


def _build_return_payload(cursor, original_sale_id, requested_map, refund_method):
    cursor.execute(
        """
        SELECT s.*, c.name AS customer_name, c.phone AS customer_phone
        FROM sales s
        LEFT JOIN customers c ON s.customer_id = c.id
        WHERE s.id=?
        """,
        (original_sale_id,),
    )
    sale_row = cursor.fetchone()
    if not sale_row:
        return None, None, None, "رقم الفاتورة غير موجود"

    cursor.execute(
        """
        SELECT si.*, p.sku, p.name AS product_name
        FROM sale_items si
        JOIN products p ON p.id = si.product_id
        WHERE si.sale_id=?
        ORDER BY si.id
        """,
        (original_sale_id,),
    )
    original_items = [dict(row) for row in cursor.fetchall()]
    if not original_items:
        return None, None, None, "لا توجد عناصر قابلة للاسترجاع في هذه الفاتورة"

    allocations = _allocate_header_amounts(original_items, sale_row["tax_amount"], sale_row["discount"])
    original_item_map = {item["id"]: item for item in original_items}
    return_lines = []
    total_return_amount = 0.0
    total_return_subtotal = 0.0
    total_return_tax = 0.0
    total_return_discount = 0.0

    for sale_item_id, quantity in requested_map.items():
        original_item = original_item_map.get(sale_item_id)
        if not original_item:
            return None, None, None, "المنتج غير موجود في الفاتورة الأصلية"

        returned_state = _get_returned_line_amounts(cursor, sale_item_id)
        available_quantity = original_item["quantity"] - returned_state["returned_qty"]
        if available_quantity <= 0:
            return None, None, None, "لا توجد كميات متاحة للاسترجاع"
        if quantity > available_quantity:
            return None, None, None, "الكمية المرتجعة أكبر من الكمية المتاحة"

        allocated_tax_total = allocations[sale_item_id]["tax_total"]
        allocated_discount_total = allocations[sale_item_id]["discount_total"]
        remaining_tax = round_amount(max(0.0, allocated_tax_total - returned_state["returned_tax"]))
        remaining_discount = round_amount(max(0.0, allocated_discount_total - returned_state["returned_discount"]))
        return_subtotal = round_amount(quantity * original_item["unit_price"])

        if original_item["quantity"] > 0:
            return_ratio = Decimal(quantity) / Decimal(original_item["quantity"])
        else:
            return_ratio = Decimal("0")

        if quantity == available_quantity:
            return_tax = remaining_tax
            return_discount = remaining_discount
        else:
            return_tax = round_amount(Decimal(str(allocated_tax_total)) * return_ratio)
            return_discount = round_amount(Decimal(str(allocated_discount_total)) * return_ratio)
            return_tax = min(return_tax, remaining_tax)
            return_discount = min(return_discount, remaining_discount)

        line_total = round_amount(max(0.0, return_subtotal + return_tax - return_discount))
        line = {
            "original_sale_item_id": sale_item_id,
            "product_id": original_item["product_id"],
            "product_name": original_item["product_name"],
            "sku": original_item["sku"],
            "quantity": quantity,
            "unit_price": round_amount(original_item["unit_price"]),
            "subtotal": return_subtotal,
            "tax_amount": return_tax,
            "discount_amount": return_discount,
            "line_total": line_total,
            "sold_quantity": original_item["quantity"],
            "returned_quantity": returned_state["returned_qty"],
            "available_return_quantity": available_quantity,
            "base_quantity": _return_base_quantity(original_item, quantity),
        }
        return_lines.append(line)
        total_return_amount = round_amount(total_return_amount + line_total)
        total_return_subtotal = round_amount(total_return_subtotal + return_subtotal)
        total_return_tax = round_amount(total_return_tax + return_tax)
        total_return_discount = round_amount(total_return_discount + return_discount)

    if total_return_amount > round_amount(sale_row["total_amount"]):
        return None, None, None, "إجمالي الاسترجاع أكبر من قيمة الفاتورة الأصلية"

    resolved_refund_method = sale_row["payment_method"] if refund_method == "نفس طريقة الدفع الأصلية" else refund_method
    resolved_refund_method = (resolved_refund_method or "").strip()
    if not resolved_refund_method:
        return None, None, None, "طريقة الاسترجاع مطلوبة"

    payload = {
        "return_lines": return_lines,
        "totals": {
            "subtotal": total_return_subtotal,
            "tax_amount": total_return_tax,
            "discount_amount": total_return_discount,
            "total_amount": total_return_amount,
        },
    }
    return sale_row, resolved_refund_method, payload, None


def preview_sale_return(original_sale_id, items, refund_method="نفس طريقة الدفع الأصلية", db_path=DEFAULT_DB_PATH):
    """Return an exact refund preview using the same calculation rules as commit-time returns."""
    if not items:
        return False, "اختر منتجًا واحدًا على الأقل للاسترجاع"
    requested_map = {}
    for item in items:
        try:
            sale_item_id = int(item["original_sale_item_id"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            return False, "بيانات الاسترجاع غير صحيحة"
        if quantity <= 0:
            return False, "لا توجد كميات متاحة للاسترجاع"
        if sale_item_id in requested_map:
            return False, "لا يمكن تكرار نفس الصنف في فاتورة الاسترجاع"
        requested_map[sale_item_id] = quantity

    conn = get_connection(db_path)
    cursor = conn.cursor()
    sale_row, resolved_refund_method, payload, error_message = _build_return_payload(
        cursor, original_sale_id, requested_map, refund_method
    )
    conn.close()
    if error_message:
        return False, error_message

    return True, {
        "sale": dict(sale_row),
        "refund_method": resolved_refund_method,
        "items": payload["return_lines"],
        "totals": payload["totals"],
    }


def record_sale_return(original_sale_id, session_id, items, refund_method, reason=None, notes=None, db_path=DEFAULT_DB_PATH, user_id=None):
    """Create a full or partial return linked to an original sale in one transaction."""
    from core.investors import record_returned_line

    if not items:
        return False, "اختر منتجًا واحدًا على الأقل للاسترجاع"
    requested_map = {}
    for item in items:
        try:
            sale_item_id = int(item["original_sale_item_id"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            return False, "بيانات الاسترجاع غير صحيحة"
        if quantity <= 0:
            return False, "لا توجد كميات متاحة للاسترجاع"
        if sale_item_id in requested_map:
            return False, "لا يمكن تكرار نفس الصنف في فاتورة الاسترجاع"
        requested_map[sale_item_id] = quantity

    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            conn.rollback()
            return blocked
        _, error_message = _get_open_session_or_error(cursor, session_id)
        if error_message:
            return False, "لا توجد جلسة كاشير مفتوحة" if "لا توجد" in error_message else error_message

        sale_row, resolved_refund_method, payload, error_message = _build_return_payload(
            cursor, original_sale_id, requested_map, refund_method
        )
        if error_message:
            return False, error_message
        return_lines = payload["return_lines"]
        total_return_amount = payload["totals"]["total_amount"]

        cursor.execute(
            """
            INSERT INTO sale_returns (original_sale_id, session_id, return_date, total_amount, refund_method, reason, notes, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (original_sale_id, session_id, _now_str(), total_return_amount, resolved_refund_method, (reason or "").strip() or None, (notes or "").strip() or None, user_id),
        )
        return_id = cursor.lastrowid

        for line in return_lines:
            cursor.execute(
                """
                INSERT INTO sale_return_items (
                    return_id, original_sale_item_id, product_id, quantity,
                    unit_price, subtotal, tax_amount, discount_amount, line_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (line["return_id"] if "return_id" in line else return_id, line["original_sale_item_id"], line["product_id"], line["quantity"], line["unit_price"], line["subtotal"], line["tax_amount"], line["discount_amount"], line["line_total"]),
            )
            if record_returned_line(cursor, line["original_sale_item_id"], line["product_id"], line["quantity"], line["base_quantity"]):
                cursor.execute("UPDATE products SET stock_quantity = stock_quantity + ? WHERE id=?", (line["base_quantity"], line["product_id"]))

        generic_customer_id = _get_generic_customer_id(cursor)
        if sale_row["customer_id"] and sale_row["customer_id"] != generic_customer_id:
            points_to_deduct = calculate_loyalty_points(total_return_amount)
            if points_to_deduct > 0:
                cursor.execute(
                    """
                    UPDATE customers
                    SET loyalty_points = CASE
                        WHEN loyalty_points >= ? THEN loyalty_points - ?
                        ELSE 0
                    END
                    WHERE id=?
                    """,
                    (points_to_deduct, points_to_deduct, sale_row["customer_id"]),
                )

        conn.commit()
        return True, return_id
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_sale_returns(sale_id=None, session_id=None, db_path=DEFAULT_DB_PATH):
    """Return sales return documents filtered by sale or session."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    conditions = []
    params = []
    if sale_id is not None:
        conditions.append("sr.original_sale_id = ?")
        params.append(sale_id)
    if session_id is not None:
        conditions.append("sr.session_id = ?")
        params.append(session_id)
    sql = "SELECT sr.*, s.customer_id, c.name AS customer_name FROM sale_returns sr JOIN sales s ON s.id = sr.original_sale_id LEFT JOIN customers c ON c.id = s.customer_id"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY sr.return_date DESC, sr.id DESC"
    cursor.execute(sql, tuple(params))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_return_details(return_id, db_path=DEFAULT_DB_PATH):
    """Return a return header and all of its line items."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT sr.*, s.sale_date, s.payment_method AS original_payment_method,
               s.customer_id, c.name AS customer_name,
               ps.opened_at AS session_opened_at
        FROM sale_returns sr
        JOIN sales s ON s.id = sr.original_sale_id
        LEFT JOIN customers c ON c.id = s.customer_id
        JOIN pos_sessions ps ON ps.id = sr.session_id
        WHERE sr.id=?
        """,
        (return_id,),
    )
    header = cursor.fetchone()
    if not header:
        conn.close()
        return None
    cursor.execute(
        """
        SELECT sri.*, p.name AS product_name, p.sku
        FROM sale_return_items sri
        JOIN products p ON p.id = sri.product_id
        WHERE sri.return_id = ?
        ORDER BY sri.id
        """,
        (return_id,),
    )
    items = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"header": dict(header), "items": items}


def calculate_session_summary(session_id, db_path=DEFAULT_DB_PATH):
    """Calculate sales, returns, expenses, and reconciliation figures for a session."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM pos_sessions WHERE id=?", (session_id,))
    session = cursor.fetchone()
    if not session:
        conn.close()
        return None

    cursor.execute("SELECT id, total_amount, payment_method FROM sales WHERE session_id=?", (session_id,))
    sales_rows = [dict(row) for row in cursor.fetchall()]
    cursor.execute("SELECT id, total_amount, refund_method FROM sale_returns WHERE session_id=?", (session_id,))
    return_rows = [dict(row) for row in cursor.fetchall()]
    from core.phase4_sales import decimal_refund_rows

    return_rows.extend(decimal_refund_rows(cursor, session_id=session_id))
    cursor.execute("SELECT id, amount, payment_method, category FROM expenses WHERE session_id=?", (session_id,))
    expense_rows = [dict(row) for row in cursor.fetchall()]

    sales_totals = _aggregate_payment_totals(sales_rows, "total_amount", "payment_method")
    return_totals = _aggregate_payment_totals(return_rows, "total_amount", "refund_method")
    expense_totals = _aggregate_payment_totals(expense_rows, "amount", "payment_method")

    expense_categories = {}
    for row in expense_rows:
        expense_categories[row["category"]] = round_amount(expense_categories.get(row["category"], 0.0) + row["amount"])

    cursor.execute("SELECT kind, SUM(amount) AS total FROM cash_movements WHERE session_id=? GROUP BY kind", (session_id,))
    moved = {row["kind"]: row["total"] for row in cursor.fetchall()}
    deposits, withdrawals = round_amount(moved.get("deposit", 0.0)), round_amount(moved.get("withdrawal", 0.0))
    expected_cash = round_amount(
        session["opening_balance"] + sales_totals[PAYMENT_BUCKET_CASH] - return_totals[PAYMENT_BUCKET_CASH] - expense_totals[PAYMENT_BUCKET_CASH] + deposits - withdrawals
    )
    difference = None
    if session["actual_closing_balance"] is not None:
        difference = round_amount(session["actual_closing_balance"] - expected_cash)

    conn.close()
    return {
        "session_id": session["id"],
        "opened_at": session["opened_at"],
        "closed_at": session["closed_at"],
        "opening_balance": round_amount(session["opening_balance"]),
        "opening_notes": session["opening_notes"],
        "closing_notes": session["closing_notes"],
        "sales_count": len(sales_rows),
        "total_sales": sales_totals["total"],
        "cash_sales": sales_totals[PAYMENT_BUCKET_CASH],
        "card_sales": sales_totals[PAYMENT_BUCKET_CARD],
        "electronic_sales": sales_totals[PAYMENT_BUCKET_ELECTRONIC],
        "other_sales": sales_totals[PAYMENT_BUCKET_OTHER],
        "returns_count": len(return_rows),
        "total_returns": return_totals["total"],
        "cash_returns": return_totals[PAYMENT_BUCKET_CASH],
        "card_returns": return_totals[PAYMENT_BUCKET_CARD],
        "electronic_returns": return_totals[PAYMENT_BUCKET_ELECTRONIC],
        "other_returns": return_totals[PAYMENT_BUCKET_OTHER],
        "expenses_count": len(expense_rows),
        "total_expenses": expense_totals["total"],
        "cash_expenses": expense_totals[PAYMENT_BUCKET_CASH],
        "card_expenses": expense_totals[PAYMENT_BUCKET_CARD],
        "electronic_expenses": expense_totals[PAYMENT_BUCKET_ELECTRONIC],
        "other_expenses": expense_totals[PAYMENT_BUCKET_OTHER],
        "non_cash_expenses": round_amount(expense_totals[PAYMENT_BUCKET_CARD] + expense_totals[PAYMENT_BUCKET_ELECTRONIC] + expense_totals[PAYMENT_BUCKET_OTHER]),
        "cash_deposits": deposits,
        "cash_withdrawals": withdrawals,
        "expected_cash_balance": expected_cash,
        "actual_closing_balance": round_amount(session["actual_closing_balance"]) if session["actual_closing_balance"] is not None else None,
        "difference": difference if difference is not None else (round_amount(session["balance_difference"]) if session["balance_difference"] is not None else None),
        "status": session["status"],
        "expenses_by_category": expense_categories,
        "expected_closing_balance": round_amount(session["expected_closing_balance"]) if session["expected_closing_balance"] is not None else expected_cash,
        "balance_difference": difference if difference is not None else (round_amount(session["balance_difference"]) if session["balance_difference"] is not None else None),
    }


def close_pos_session(session_id, actual_balance, notes=None, db_path=DEFAULT_DB_PATH, closed_by_user_id=None):
    """Close an open session after recalculating reconciliation totals."""
    try:
        actual_balance = _ensure_non_negative_amount(actual_balance)
    except ValueError:
        return False, "أدخل الرصيد الفعلي الموجود في الدرج"
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        _, error_message = _get_open_session_or_error(cursor, session_id)
        if error_message:
            return False, "لا توجد جلسة كاشير مفتوحة" if "لا توجد" in error_message else error_message
        summary = calculate_session_summary(session_id, db_path=db_path)
        expected_balance = round_amount(summary["expected_cash_balance"])
        difference = round_amount(actual_balance - expected_balance)
        cursor.execute(
            """
            UPDATE pos_sessions
            SET closed_at=?,
                expected_closing_balance=?,
                actual_closing_balance=?,
                balance_difference=?,
                closing_notes=?,
                status='CLOSED',
                closed_by_user_id=?
            WHERE id=? AND status='OPEN'
            """,
            (_now_str(), expected_balance, actual_balance, difference, (notes or "").strip() or None, closed_by_user_id, session_id),
        )
        if cursor.rowcount == 0:
            return False, "لا يمكن إغلاق جلسة مغلقة بالفعل"
        conn.commit()
        return True, session_id
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()


def get_dashboard_summary(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) AS total_items, SUM(cost_price * stock_quantity) AS total_val FROM products")
    product_row = cursor.fetchone()
    total_products = product_row["total_items"] or 0
    inventory_value = round_amount(product_row["total_val"] or 0.0)
    cursor.execute("SELECT COUNT(*) FROM products p WHERE stock_quantity <= reorder_level AND NOT EXISTS (SELECT 1 FROM product_extras e WHERE e.product_id = p.id AND e.is_service = 1)")
    low_stock = cursor.fetchone()[0]
    from core.phase5_operations import inventory_dashboard_figures

    figures = inventory_dashboard_figures(db_path)
    inventory_status = "legacy"
    inventory_available = True
    if figures is not None:
        inventory_value = figures["inventory_value"]
        low_stock = figures["low_stock"]
        inventory_status = figures["inventory_status"]
        inventory_available = figures["inventory_available"]

    today_str = datetime.now().strftime("%Y-%m-%d")
    cursor.execute("SELECT COALESCE(SUM(total_amount), 0) FROM sales WHERE sale_date LIKE ?", (f"{today_str}%",))
    sales_today = round_amount(cursor.fetchone()[0] or 0.0)
    cursor.execute("SELECT COALESCE(SUM(total_amount), 0) FROM sale_returns WHERE return_date LIKE ?", (f"{today_str}%",))
    returns_today = round_amount(cursor.fetchone()[0] or 0.0)
    from core.phase4_sales import decimal_refund_rows

    for refund in decimal_refund_rows(cursor, date_prefix=today_str):
        returns_today = round_amount(returns_today + round_amount(refund["total_amount"]))
    cursor.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE expense_date LIKE ?", (f"{today_str}%",))
    expenses_today = round_amount(cursor.fetchone()[0] or 0.0)
    conn.close()

    active_session = get_active_pos_session(db_path=db_path)
    session_summary = calculate_session_summary(active_session["id"], db_path=db_path) if active_session else None
    return {
        "total_products": total_products,
        "inventory_value": inventory_value,
        "low_stock": low_stock,
        "inventory_status": inventory_status,
        "inventory_available": inventory_available,
        "sales_amount_basis": "cash_collected_tax_inclusive",
        "sales_today": sales_today,
        "returns_today": returns_today,
        "expenses_today": expenses_today,
        "net_sales_today": round_amount(sales_today - returns_today),
        "current_session_status": "مفتوحة" if active_session else "لا توجد جلسة كاشير مفتوحة",
        "current_session_id": active_session["id"] if active_session else None,
        "current_session_expected_cash": session_summary["expected_cash_balance"] if session_summary else 0.0,
        "current_session_opened_at": active_session["opened_at"] if active_session else None,
        "net_cash_movement_today": round_amount((session_summary["cash_sales"] if session_summary else 0.0) - (session_summary["cash_returns"] if session_summary else 0.0) - (session_summary["cash_expenses"] if session_summary else 0.0)),
    }


def get_sales_chart_data(db_path=DEFAULT_DB_PATH):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    days = []
    revenues = []
    months_ar = {
        1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل", 5: "مايو", 6: "يونيو",
        7: "يوليو", 8: "أغسطس", 9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
    }
    from core.cutover import DECIMAL_ACTIVE, current_cutover_state
    from core.phase5_operations import valued_net_revenue_for_date

    decimal_revenue = current_cutover_state(db_path) == DECIMAL_ACTIVE
    for index in range(6, -1, -1):
        current_day = datetime.now() - timedelta(days=index)
        date_string = current_day.strftime("%Y-%m-%d")
        if decimal_revenue:
            net_revenue = valued_net_revenue_for_date(cursor, date_string)
            days.append(f"{current_day.day} {months_ar[current_day.month]}")
            revenues.append(round_amount(net_revenue))
            continue
        cursor.execute("SELECT COALESCE(SUM(total_amount), 0) FROM sales WHERE sale_date LIKE ?", (f"{date_string}%",))
        gross_sales = cursor.fetchone()[0] or 0.0
        cursor.execute("SELECT COALESCE(SUM(total_amount), 0) FROM sale_returns WHERE return_date LIKE ?", (f"{date_string}%",))
        returns = cursor.fetchone()[0] or 0.0
        from core.phase4_sales import decimal_refund_rows

        for refund in decimal_refund_rows(cursor, date_prefix=date_string):
            returns = round_amount(returns + round_amount(refund["total_amount"]))
        days.append(f"{current_day.day} {months_ar[current_day.month]}")
        revenues.append(round_amount(gross_sales - returns))
    conn.close()
    return days, revenues


def get_top_selling_products_data(limit=5, db_path=DEFAULT_DB_PATH):
    """Net sold base quantity, with legacy and decimal lines of one product combined."""
    from decimal import Decimal

    conn = get_connection(db_path)
    cursor = conn.cursor()
    totals = {}

    def add(product_id, name, quantity):
        current = totals.get(product_id)
        if current is None:
            totals[product_id] = [name, quantity]
        else:
            current[1] += quantity

    cursor.execute(
        """
        SELECT p.id, p.name, si.quantity, si.base_quantity, si.pieces_per_unit
        FROM sale_items si
        JOIN products p ON p.id = si.product_id
        """
    )
    for row in cursor.fetchall():
        add(row["id"], row["name"], _legacy_base_quantity(row["quantity"], row["base_quantity"], row["pieces_per_unit"]))
    cursor.execute(
        """
        SELECT sri.product_id, p.name, sri.quantity, si.base_quantity, si.quantity AS sold_quantity, si.pieces_per_unit
        FROM sale_return_items sri
        JOIN sale_items si ON si.id = sri.original_sale_item_id
        JOIN products p ON p.id = sri.product_id
        """
    )
    for row in cursor.fetchall():
        sold_base = _legacy_base_quantity(row["sold_quantity"], row["base_quantity"], row["pieces_per_unit"])
        sold_quantity = Decimal(str(row["sold_quantity"] or 0))
        returned = Decimal(str(row["quantity"] or 0))
        if sold_quantity > 0:
            add(row["product_id"], row["name"], -(sold_base * returned / sold_quantity))
    if _column_exists(cursor, "phase4_sale_lines", "base_quantity_decimal"):
        cursor.execute(
            """
            SELECT p.id, p.name, l.base_quantity_decimal AS quantity
            FROM phase4_sale_lines l
            JOIN products p ON p.id = l.product_id
            """
        )
        for row in cursor.fetchall():
            add(row["id"], row["name"], Decimal(str(row["quantity"])))
        if _column_exists(cursor, "phase4_customer_return_lines", "base_quantity_decimal"):
            cursor.execute(
                """
                SELECT p.id, p.name, rl.base_quantity_decimal AS quantity
                FROM phase4_customer_return_lines rl
                JOIN products p ON p.id = rl.product_id
                """
            )
            for row in cursor.fetchall():
                add(row["id"], row["name"], -Decimal(str(row["quantity"])))
    conn.close()
    ranked = sorted(
        ((name, quantity) for name, quantity in totals.values() if quantity > 0),
        key=lambda item: (-item[1], item[0]),
    )[:limit]
    from core.decimals import decimal_to_text

    return [name for name, _quantity in ranked], [decimal_to_text(quantity) for _name, quantity in ranked]


def _legacy_base_quantity(quantity, base_quantity, pieces_per_unit):
    from decimal import Decimal

    if base_quantity not in (None, "") and Decimal(str(base_quantity)) > 0:
        return Decimal(str(base_quantity))
    # Older rows stored base_quantity as 0: rebuild it from the unit size.
    pieces = Decimal(str(pieces_per_unit or 1))
    return Decimal(str(quantity or 0)) * pieces


def financial_period_bounds(date_from=None, date_to=None):
    """Validate an inclusive calendar-day range for the profit report.

    Returns ``(True, (start_text, end_exclusive_text))`` where either bound may
    be ``None``, or ``(False, message)``.
    """
    ok, start = _parse_sales_date(date_from, "تاريخ البداية")
    if not ok:
        return False, start
    ok, end = _parse_sales_date(date_to, "تاريخ النهاية")
    if not ok:
        return False, end
    if start and end and start > end:
        return False, "تاريخ البداية بعد تاريخ النهاية."
    start_text = f"{start.isoformat()} 00:00:00" if start else None
    end_text = f"{(end + timedelta(days=1)).isoformat()} 00:00:00" if end else None
    return True, (start_text, end_text)


def period_sql(column, bounds):
    """SQL condition and parameters limiting ``column`` to the period ``bounds``."""
    start, end = bounds or (None, None)
    clauses, params = [], []
    if start:
        clauses.append(f"{column} >= ?")
        params.append(start)
    if end:
        clauses.append(f"{column} < ?")
        params.append(end)
    return (" AND ".join(clauses) or "1=1"), params


# Base pieces in one sale line. Older rows may have base_quantity = 0.
_LEGACY_LINE_BASE_SQL = (
    "(CASE WHEN COALESCE(si.base_quantity, 0) > 0 THEN si.base_quantity "
    "ELSE si.quantity * COALESCE(NULLIF(si.pieces_per_unit, 0), 1) END)"
)


def get_financial_overview(db_path=DEFAULT_DB_PATH, date_from=None, date_to=None):
    """Return profit metrics adjusted for returns and expenses.

    Revenue and profit exclude the collected tax, which is reported on its own
    as ``tax_collected``. Cost of goods is the cost saved with each sale line;
    sales made before costs were saved use the product's current ``cost_price``.
    Sales count by sale date, returns by return date and expenses by expense
    date, all limited to the optional inclusive ``date_from``..``date_to``.
    Raises ``ValueError`` with an Arabic message for an invalid range.
    """
    from core.cutover import DECIMAL_ACTIVE, current_cutover_state
    from core.phase4_sales import unified_financial_overview
    from core.sections import LINE_COGS_SQL

    ok, bounds = financial_period_bounds(date_from, date_to)
    if not ok:
        raise ValueError(bounds)
    if current_cutover_state(db_path) == DECIMAL_ACTIVE:
        unified = unified_financial_overview(db_path, bounds=bounds)
        if unified is not None:
            return unified
    conn = get_connection(db_path)
    cursor = conn.cursor()
    sale_where, sale_params = period_sql("s.sale_date", bounds)
    return_where, return_params = period_sql("sr.return_date", bounds)
    expense_where, expense_params = period_sql("expense_date", bounds)

    cursor.execute(
        f"SELECT COALESCE(SUM(s.total_amount), 0), COALESCE(SUM(s.tax_amount), 0) FROM sales s WHERE {sale_where}",
        sale_params,
    )
    sales_total, sales_tax = cursor.fetchone()
    cursor.execute(
        f"""
        SELECT COALESCE(SUM(sr.total_amount), 0),
               COALESCE(SUM((SELECT COALESCE(SUM(sri.tax_amount), 0) FROM sale_return_items sri WHERE sri.return_id = sr.id)), 0)
        FROM sale_returns sr WHERE {return_where}
        """,
        return_params,
    )
    returns_paid, returns_tax = cursor.fetchone()
    cursor.execute(
        f"""
        SELECT COALESCE(SUM({LINE_COGS_SQL}), 0)
        FROM sale_items si
        JOIN sales s ON s.id = si.sale_id
        JOIN products p ON p.id = si.product_id
        LEFT JOIN sale_item_costs c ON c.sale_item_id = si.id
        WHERE {sale_where}
        """,
        sale_params,
    )
    gross_cogs = round_amount(cursor.fetchone()[0] or 0.0)
    cursor.execute(
        f"""
        SELECT COALESCE(SUM(CASE WHEN c.is_service = 1 THEN 0 ELSE 1.0 * sri.quantity / si.quantity * {LINE_COGS_SQL} END), 0)
        FROM sale_return_items sri
        JOIN sale_returns sr ON sr.id = sri.return_id
        JOIN sale_items si ON si.id = sri.original_sale_item_id
        JOIN products p ON p.id = sri.product_id
        LEFT JOIN sale_item_costs c ON c.sale_item_id = si.id
        WHERE si.quantity > 0 AND {return_where}
        """,
        return_params,
    )
    returned_cogs = round_amount(cursor.fetchone()[0] or 0.0)
    cursor.execute(f"SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE {expense_where}", expense_params)
    expenses_total = round_amount(cursor.fetchone()[0] or 0.0)
    conn.close()

    gross_sales = round_amount(_to_decimal(sales_total or 0) - _to_decimal(sales_tax or 0))
    returns_total = round_amount(_to_decimal(returns_paid or 0) - _to_decimal(returns_tax or 0))
    tax_collected = round_amount(_to_decimal(sales_tax or 0) - _to_decimal(returns_tax or 0))
    net_sales = round_amount(gross_sales - returns_total)
    net_cogs = round_amount(gross_cogs - returned_cogs)
    gross_profit = round_amount(net_sales - net_cogs)
    operating_result = round_amount(gross_profit - expenses_total)
    margin = round_amount((gross_profit / net_sales * 100) if net_sales > 0 else 0.0)
    return {
        "gross_sales": gross_sales,
        "returns_total": returns_total,
        "net_sales": net_sales,
        "gross_cogs": gross_cogs,
        "returned_cogs": returned_cogs,
        "net_cogs": net_cogs,
        "gross_profit_after_returns": gross_profit,
        "expenses_total": expenses_total,
        "operating_result": operating_result,
        "profit_margin": margin,
        "tax_collected": tax_collected,
    }


def get_combined_report_rows(db_path=DEFAULT_DB_PATH):
    """Return unified sale, return, and expense rows for CSV export."""
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT 'Sale' AS transaction_type,
               s.id AS document_id,
               NULL AS original_sale_id,
               s.session_id,
               s.sale_date AS transaction_date,
               COALESCE(c.name, 'عميل عام (نقدي)') AS subject_name,
               s.total_amount AS amount,
               s.payment_method AS payment_method,
               NULL AS category,
               NULL AS notes
        FROM sales s
        LEFT JOIN customers c ON c.id = s.customer_id
        UNION ALL
        SELECT 'Return' AS transaction_type,
               sr.id AS document_id,
               sr.original_sale_id,
               sr.session_id,
               sr.return_date AS transaction_date,
               COALESCE(c.name, 'عميل عام (نقدي)') AS subject_name,
               sr.total_amount AS amount,
               sr.refund_method AS payment_method,
               sr.reason AS category,
               sr.notes AS notes
        FROM sale_returns sr
        JOIN sales s ON s.id = sr.original_sale_id
        LEFT JOIN customers c ON c.id = s.customer_id
        UNION ALL
        SELECT 'Expense' AS transaction_type,
               e.id AS document_id,
               NULL AS original_sale_id,
               e.session_id,
               e.expense_date AS transaction_date,
               e.description AS subject_name,
               e.amount AS amount,
               e.payment_method AS payment_method,
               e.category AS category,
               e.notes AS notes
        FROM expenses e
        ORDER BY transaction_date DESC, document_id DESC
        """
    )
    rows = [dict(row) for row in cursor.fetchall()]
    from core.phase4_sales import decimal_export_rows

    rows.extend(decimal_export_rows(cursor))
    conn.close()
    return rows