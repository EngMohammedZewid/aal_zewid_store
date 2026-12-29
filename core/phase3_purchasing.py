"""Development-only multi-unit purchasing and weighted average receipts.

Migration 20 adds nullable text columns and does not fill financial values:

- ``purchase_order_items.purchase_unit_cost_decimal`` stores the snapshotted
  cost of one purchase unit.
- ``purchase_order_items.line_total_decimal`` stores the snapshotted line total.
- ``purchase_orders.receipt_posting_key`` stores the idempotency key after a
  weighted-average receipt is posted.

Migration 21 adds the opening-balance audit columns and idempotency binding.
It also adds a unique index so a product can have one opening row for a
cutover. ``migrate_phase3`` refuses the repository ``store.db`` before opening
it. ``init_db`` skips both migrations when its path is that file. Receipt
posting refuses that file. Preparing an opening balance does not change stock.
Posting it also requires ``CUTOVER_FROZEN`` and ``WEIGHTED_AVERAGE_COST_ENABLED``.
A receipt requires ``DECIMAL_ACTIVE`` and the full decimal cutover flags.

The weighted-average quantity is ``stock_quantity_decimal``. The legacy
``stock_quantity`` column is left unchanged so current sales keep their
existing balance. No average is copied from ``products.cost_price``.
Opening rows are insert-only after they commit.

Valuation precision
-------------------
The weighted-average division stays exact. Six decimal places is only the
persisted average-cost snapshot, using ``ROUND_HALF_UP``. The next receipt
reads that snapshot, so quantity times the stored average can differ from the
sum of receipt costs. That difference is valuation residue. It is not posted
as a second currency amount, and it is not written into ``cost_price``,
selling price, or invoices.

Currency totals remain at 2 decimal places. A report that needs a 2-decimal
inventory value should quantize quantity times the stored average when it
presents the figure. The residue stays in the 6-decimal average. The approved
carton examples differ by 0.000024 EGP. One cent of residue takes on the order
of 10,000 repeating fractional receipts, or one rounding step on about 20,000
pieces.
"""

import hashlib
import json
import sqlite3
from decimal import Decimal

from core.decimals import (
    WEIGHTED_AVERAGE_COST_ENABLED,
    DecimalInputError,
    accept_average_cost,
    accept_currency,
    accept_quantity,
    average_cost_to_storage,
    decimal_from_storage,
    decimal_to_text,
    parse_decimal,
)
from core.phase1_foundation import is_production_database

PHASE3_VERSION = 20
PHASE3_INTEGRITY_VERSION = 21
PHASE3_CUTOVER_ID = "phase3-weighted-average"
PHASE3_DESCRIPTION = (
    "Phase 3 purchasing snapshots: purchase unit cost text, line total text, and receipt posting key. "
    "No stock, price, average cost, or invoice values were filled."
)
PHASE3_INTEGRITY_DESCRIPTION = (
    "Phase 3 opening integrity: one immutable opening per product for this cutover, "
    "payload-bound idempotency keys, and explicit zero-stock reconciliation. "
    "No stock, price, average cost, or invoice values were filled."
)
PENDING_STATUS = "قيد الانتظار"
RECEIVED_STATUS = "تم الاستلام"
PURCHASE_SCOPE = "purchase_receipt"
OPENING_SCOPE = "opening_balance"
OPENING_PREPARE_SCOPE = "opening_prepare"


def apply_phase3(cursor):
    """Add Phase 3 snapshot columns. Existing financial values are not updated."""
    if not _table_exists(cursor, "schema_migrations"):
        return
    if _table_exists(cursor, "purchase_order_items") and not _column_exists(cursor, "purchase_order_items", "purchase_unit_cost_decimal"):
        cursor.execute("ALTER TABLE purchase_order_items ADD COLUMN purchase_unit_cost_decimal TEXT")
    if _table_exists(cursor, "purchase_order_items") and not _column_exists(cursor, "purchase_order_items", "line_total_decimal"):
        cursor.execute("ALTER TABLE purchase_order_items ADD COLUMN line_total_decimal TEXT")
    if _table_exists(cursor, "purchase_orders") and not _column_exists(cursor, "purchase_orders", "receipt_posting_key"):
        cursor.execute("ALTER TABLE purchase_orders ADD COLUMN receipt_posting_key TEXT")
    if _table_exists(cursor, "opening_balances"):
        if not _column_exists(cursor, "opening_balances", "cutover_id"):
            cursor.execute("ALTER TABLE opening_balances ADD COLUMN cutover_id TEXT")
        if not _column_exists(cursor, "opening_balances", "reconciliation_reason"):
            cursor.execute("ALTER TABLE opening_balances ADD COLUMN reconciliation_reason TEXT")
        if not _column_exists(cursor, "opening_balances", "zero_stock_authorized"):
            cursor.execute("ALTER TABLE opening_balances ADD COLUMN zero_stock_authorized INTEGER")
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_opening_balances_product_cutover ON opening_balances(product_id, cutover_id)"
        )
    if _table_exists(cursor, "posting_keys"):
        if not _column_exists(cursor, "posting_keys", "payload_hash"):
            cursor.execute("ALTER TABLE posting_keys ADD COLUMN payload_hash TEXT")
        if not _column_exists(cursor, "posting_keys", "response_json"):
            cursor.execute("ALTER TABLE posting_keys ADD COLUMN response_json TEXT")
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (PHASE3_VERSION, PHASE3_DESCRIPTION),
    )
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (PHASE3_INTEGRITY_VERSION, PHASE3_INTEGRITY_DESCRIPTION),
    )


def migrate_phase3(db_path):
    """Apply migrations 20 and 21. A repository database is refused before it is opened."""
    from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for Phase 3.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_phase3(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def quote_purchase_line(quantity, conversion_factor, cost_per_purchase_unit):
    """Price one purchase line without rounding the base quantity or the total.

    Quantity and conversion must be exact at 4 decimal places. Purchase-unit
    cost must be exact at 2 decimal places. Base quantity is their product.
    Acquisition cost per base unit is the exact total divided by that product.
    """
    quantity_value = accept_quantity(quantity)
    factor = accept_quantity(conversion_factor)
    cost = accept_currency(cost_per_purchase_unit)
    if quantity_value <= 0 or factor <= 0 or cost <= 0:
        raise DecimalInputError("quantity, conversion factor, and purchase cost must be positive")
    base_quantity = quantity_value * factor
    total_cost = quantity_value * cost
    return {
        "quantity": quantity_value,
        "conversion_factor": factor,
        "purchase_unit_cost": cost,
        "base_quantity": base_quantity,
        "total_cost": total_cost,
        "acquisition_cost_per_base_unit": total_cost / base_quantity,
    }


def confirmed_purchase_conversion(submitted, conversion_factor_decimal):
    """Use the configured decimal conversion when it exists.

    The legacy piece count is not a substitute for that configured value. A
    submitted factor may be used only when the unit has no decimal conversion.
    """
    submitted_value = accept_quantity(submitted)
    if conversion_factor_decimal not in (None, ""):
        confirmed = accept_quantity(conversion_factor_decimal)
        if submitted_value != confirmed:
            raise DecimalInputError("purchase conversion must match the configured decimal conversion")
        return confirmed
    return submitted_value


def resolve_purchase_conversion(db_path, purchase_unit_id, submitted):
    """Confirm a preview conversion. The production database is not opened."""
    if purchase_unit_id is None or is_production_database(db_path):
        return confirmed_purchase_conversion(submitted, None)
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        if not _column_exists(cursor, "product_units", "conversion_factor_decimal"):
            return confirmed_purchase_conversion(submitted, None)
        cursor.execute(
            "SELECT conversion_factor_decimal FROM product_units WHERE id=? AND is_active=1",
            (purchase_unit_id,),
        )
        row = cursor.fetchone()
    finally:
        connection.close()
    if row is None:
        raise DecimalInputError("purchase unit was not found")
    return confirmed_purchase_conversion(submitted, row["conversion_factor_decimal"])


def calculate_weighted_average(existing_quantity, existing_average_cost, received_base_quantity, received_total_cost):
    """Perpetual weighted average. The result is not quantized.

    Zero on-hand stock takes the receipt cost as the new average. A positive
    verified quantity without an average cost is rejected instead of borrowing
    the product's selling or header cost.
    """
    existing_qty = parse_decimal(existing_quantity)
    received_qty = parse_decimal(received_base_quantity)
    received_cost = parse_decimal(received_total_cost)
    if existing_qty < 0 or received_qty <= 0 or received_cost <= 0:
        raise DecimalInputError("stock and receipt values must be positive")
    if existing_qty == 0:
        return received_cost / received_qty
    if existing_average_cost is None:
        raise DecimalInputError("verified average cost is required when stock is already on hand")
    existing_average = parse_decimal(existing_average_cost)
    if existing_average < 0:
        raise DecimalInputError("verified average cost must not be negative")
    return ((existing_qty * existing_average) + received_cost) / (existing_qty + received_qty)


def quote_payload(quantity, conversion_factor, cost_per_purchase_unit, verified_quantity=None, verified_average_cost=None):
    """Return storage-ready quote fields. Weighted average is included only when enabled."""
    quote = quote_purchase_line(quantity, conversion_factor, cost_per_purchase_unit)
    payload = {
        "quantity_decimal": decimal_to_text(quote["quantity"]),
        "conversion_factor_decimal": decimal_to_text(quote["conversion_factor"]),
        "purchase_unit_cost_decimal": decimal_to_text(quote["purchase_unit_cost"]),
        "base_quantity_decimal": decimal_to_text(quote["base_quantity"]),
        "line_total_decimal": decimal_to_text(quote["total_cost"]),
        "base_unit_cost": average_cost_to_storage(quote["acquisition_cost_per_base_unit"]),
        "weighted_average_cost_enabled": WEIGHTED_AVERAGE_COST_ENABLED,
        "weighted_average_preview": None,
    }
    if WEIGHTED_AVERAGE_COST_ENABLED and verified_quantity is not None:
        preview = calculate_weighted_average(
            verified_quantity,
            verified_average_cost,
            quote["base_quantity"],
            quote["total_cost"],
        )
        payload["weighted_average_preview"] = average_cost_to_storage(preview)
    return payload


def create_snapshot_purchase_order(supplier_id, lines, db_path):
    """Save a purchase order and freeze each line's unit, conversion, and cost.

    This does not receive stock and does not change average cost or selling price.
    The production database is accepted: a pending order is ordinary shop data, and
    ``mark_po_received`` receives it while legacy stock is active.
    """
    if not lines:
        return False, "أضف صنفاً واحداً على الأقل لأمر الشراء."
    try:
        for line in lines:
            accept_quantity(line["quantity"])
            accept_quantity(line["conversion_factor"])
            accept_currency(line["purchase_unit_cost"])
    except (DecimalInputError, KeyError):
        return False, "بيانات وحدة الشراء أو التكلفة غير صالحة."
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        if not _phase3_ready(cursor):
            return False, "لقطة الشراء العشري غير متاحة في قاعدة البيانات هذه."
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT id FROM suppliers WHERE id=?", (supplier_id,))
        if cursor.fetchone() is None:
            connection.rollback()
            return False, "المورّد غير موجود."
        prepared = []
        has_decimal_conversion = _column_exists(cursor, "product_units", "conversion_factor_decimal")
        for line in lines:
            if has_decimal_conversion:
                cursor.execute(
                    "SELECT id, conversion_factor_decimal FROM product_units WHERE id=? AND product_id=? AND is_active=1",
                    (line["purchase_unit_id"], line["product_id"]),
                )
            else:
                cursor.execute(
                    "SELECT id FROM product_units WHERE id=? AND product_id=? AND is_active=1",
                    (line["purchase_unit_id"], line["product_id"]),
                )
            unit = cursor.fetchone()
            if unit is None:
                connection.rollback()
                return False, "وحدة الشراء لا تتبع هذا المنتج."
            stored_conversion = unit["conversion_factor_decimal"] if has_decimal_conversion else None
            try:
                confirmed = confirmed_purchase_conversion(line["conversion_factor"], stored_conversion)
                quote = quote_payload(line["quantity"], decimal_to_text(confirmed), line["purchase_unit_cost"])
            except DecimalInputError:
                connection.rollback()
                return False, "معامل التحويل يجب أن يطابق معامل التحويل العشري المعتمد للوحدة."
            prepared.append((line, quote))
        header_total = sum((parse_decimal(item[1]["line_total_decimal"]) for item in prepared), Decimal("0"))
        cursor.execute(
            "INSERT INTO purchase_orders (po_date, supplier_id, total_cost, status) VALUES (?, ?, ?, ?)",
            (_now_str(), supplier_id, format(header_total, "f"), PENDING_STATUS),
        )
        po_id = cursor.lastrowid
        for line, quote in prepared:
            quantity_text = quote["quantity_decimal"]
            quantity_value = Decimal(quantity_text)
            legacy_quantity = int(quantity_value.to_integral_value()) if quantity_value == quantity_value.to_integral_value() else 0
            cursor.execute(
                """
                INSERT INTO purchase_order_items (
                    po_id, product_id, quantity, unit_cost, purchase_unit_id,
                    quantity_decimal, conversion_factor_decimal, base_quantity_decimal,
                    base_unit_cost, purchase_unit_cost_decimal, line_total_decimal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po_id,
                    line["product_id"],
                    legacy_quantity,
                    quote["purchase_unit_cost_decimal"],
                    line["purchase_unit_id"],
                    quote["quantity_decimal"],
                    quote["conversion_factor_decimal"],
                    quote["base_quantity_decimal"],
                    quote["base_unit_cost"],
                    quote["purchase_unit_cost_decimal"],
                    quote["line_total_decimal"],
                ),
            )
        connection.commit()
        return True, {"purchase_order_id": po_id, "line_count": len(prepared)}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def _opening_inputs(product_id, quantity, average_cost, posting_key, verified_by, base_unit_id, verification_date, reconciliation_reason, zero_stock_authorized):
    key = _clean_key(posting_key)
    if key is None:
        return None, "مفتاح الترحيل مطلوب."
    verified_name = _clean_text(verified_by)
    verified_at = _clean_text(verification_date)
    if verified_name is None or verified_at is None:
        return None, "بيانات التحقق مطلوبة: اسم المعتمد وتاريخ التحقق."
    if isinstance(base_unit_id, bool) or not isinstance(base_unit_id, int):
        return None, "الوحدة الأساسية المعتمدة مطلوبة."
    if not isinstance(zero_stock_authorized, bool):
        return None, "اعتماد التصفير يجب أن يكون قيمة منطقية صريحة."
    reason = _clean_text(reconciliation_reason)
    try:
        quantity_value = accept_quantity(quantity)
        if quantity_value < 0:
            raise DecimalInputError("opening quantity must not be negative")
        average_value = None
        if quantity_value > 0:
            if average_cost is None:
                raise DecimalInputError("verified average cost is required")
            average_value = accept_average_cost(average_cost)
        elif average_cost not in (None, ""):
            average_value = accept_average_cost(average_cost)
    except DecimalInputError:
        return None, "الرصيد الافتتاحي أو متوسط التكلفة غير صالح."
    stored_average = None if average_value is None else average_cost_to_storage(average_value)
    request_payload = {
        "average_cost": stored_average,
        "base_unit_id": base_unit_id,
        "cutover_id": PHASE3_CUTOVER_ID,
        "operation": OPENING_PREPARE_SCOPE,
        "product_id": int(product_id),
        "quantity_decimal": decimal_to_text(quantity_value),
        "reconciliation_reason": reason,
        "verification_date": verified_at,
        "verified_by": verified_name,
        "zero_stock_authorized": zero_stock_authorized,
    }
    return {
        "key": key,
        "verified_name": verified_name,
        "verified_at": verified_at,
        "reason": reason,
        "quantity": quantity_value,
        "stored_average": stored_average,
        "zero_stock_authorized": zero_stock_authorized,
        "request_payload": request_payload,
    }, None


def _opening_product(cursor, product_id, base_unit_id, quantity_value, zero_stock_authorized, reason):
    cursor.execute(
        """
        SELECT id, selling_price, cost_price, stock_quantity, stock_quantity_decimal, average_cost, base_unit_id
        FROM products WHERE id=?
        """,
        (product_id,),
    )
    product = cursor.fetchone()
    if product is None:
        return None, "المنتج غير موجود."
    if product["base_unit_id"] is not None and product["base_unit_id"] != base_unit_id:
        return None, "الوحدة الأساسية لا تطابق الوحدة المعتمدة للمنتج."
    cursor.execute("SELECT id FROM units WHERE id=?", (base_unit_id,))
    if cursor.fetchone() is None:
        return None, "الوحدة الأساسية غير موجودة."
    legacy_quantity = parse_decimal(0 if product["stock_quantity"] is None else product["stock_quantity"])
    if quantity_value == 0 and legacy_quantity > 0 and (not zero_stock_authorized or reason is None):
        return None, "اعتماد المدير وسبب المطابقة مطلوبان لتصفير رصيد حالي موجب."
    return product, None


def prepare_opening_balance(
    product_id,
    quantity,
    average_cost,
    posting_key,
    db_path,
    verified_by=None,
    notes=None,
    base_unit_id=None,
    verification_date=None,
    reconciliation_reason=None,
    zero_stock_authorized=False,
):
    """Record a proposed opening count. Product stock and average cost stay unchanged."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    values, error = _opening_inputs(
        product_id, quantity, average_cost, posting_key, verified_by, base_unit_id, verification_date, reconciliation_reason, zero_stock_authorized
    )
    if error is not None:
        return False, error
    from core.cutover import PREPARED, preparation_block
    from core.db import get_connection, _now_str

    payload_hash = _payload_hash(values["request_payload"])
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = preparation_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        if not _posting_tables_ready(cursor):
            connection.rollback()
            return False, "جداول الترحيل غير متاحة في قاعدة البيانات هذه."
        replay = _idempotent_replay(cursor, values["key"], OPENING_PREPARE_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        product, product_error = _opening_product(cursor, product_id, base_unit_id, values["quantity"], values["zero_stock_authorized"], values["reason"])
        if product_error is not None:
            connection.rollback()
            return False, product_error
        cursor.execute(
            "SELECT id, preparation_status, prepare_posting_key FROM opening_balances WHERE product_id=? AND cutover_id=?",
            (product_id, PHASE3_CUTOVER_ID),
        )
        existing = cursor.fetchone()
        if existing is not None and existing["preparation_status"] == "POSTED":
            connection.rollback()
            return posting_conflict("يوجد رصيد افتتاحي مرحّل لهذا المنتج في هذه المرحلة.")
        if (
            existing is not None
            and existing["preparation_status"] == "PENDING"
            and existing["prepare_posting_key"]
            and existing["prepare_posting_key"] != values["key"]
        ):
            connection.rollback()
            return posting_conflict("يوجد تحضير سابق لهذا المنتج بمفتاح مختلف.")
        snapshot = int(product["stock_quantity"] or 0)
        response = {
            "product_id": int(product_id),
            "quantity_decimal": decimal_to_text(values["quantity"]),
            "average_cost": values["stored_average"],
            "base_unit_id": base_unit_id,
            "cutover_id": PHASE3_CUTOVER_ID,
            "preparation_status": PREPARED,
            "legacy_stock_snapshot": snapshot,
            "idempotent": False,
        }
        if existing is None:
            cursor.execute(
                """
                INSERT INTO opening_balances (
                    product_id, base_unit_id, quantity_decimal, average_cost, notes, verified_by,
                    verification_date, created_at, posting_key, cutover_id, reconciliation_reason,
                    zero_stock_authorized, preparation_status, legacy_stock_snapshot, prepare_posting_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    base_unit_id,
                    decimal_to_text(values["quantity"]),
                    values["stored_average"],
                    notes,
                    values["verified_name"],
                    values["verified_at"],
                    _now_str(),
                    PHASE3_CUTOVER_ID,
                    values["reason"],
                    1 if values["zero_stock_authorized"] else 0,
                    PREPARED,
                    snapshot,
                    values["key"],
                ),
            )
        else:
            cursor.execute(
                """
                UPDATE opening_balances
                SET base_unit_id=?, quantity_decimal=?, average_cost=?, notes=?, verified_by=?,
                    verification_date=?, reconciliation_reason=?, zero_stock_authorized=?,
                    preparation_status=?, legacy_stock_snapshot=?, approved_at=NULL, prepare_posting_key=?
                WHERE id=? AND preparation_status IS NOT ?
                """,
                (
                    base_unit_id,
                    decimal_to_text(values["quantity"]),
                    values["stored_average"],
                    notes,
                    values["verified_name"],
                    values["verified_at"],
                    values["reason"],
                    1 if values["zero_stock_authorized"] else 0,
                    PREPARED,
                    snapshot,
                    values["key"],
                    existing["id"],
                    "POSTED",
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return False, "تعذر تحديث تحضير الرصيد الافتتاحي."
        unchanged = cursor.execute(
            "SELECT selling_price, cost_price, stock_quantity, stock_quantity_decimal, average_cost FROM products WHERE id=?",
            (product_id,),
        ).fetchone()
        if (
            unchanged["selling_price"] != product["selling_price"]
            or unchanged["cost_price"] != product["cost_price"]
            or unchanged["stock_quantity"] != product["stock_quantity"]
            or unchanged["stock_quantity_decimal"] != product["stock_quantity_decimal"]
            or unchanged["average_cost"] != product["average_cost"]
        ):
            connection.rollback()
            return False, "تم إيقاف التحضير لأن بيانات المنتج تغيرت."
        _insert_posting_key(cursor, values["key"], OPENING_PREPARE_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except sqlite3.IntegrityError as exc:
        connection.rollback()
        return _integrity_conflict(exc)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def approve_opening_balance(product_id, db_path, approved_by):
    """Accept a prepared count only when legacy stock still matches the snapshot."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    actor = str(approved_by or "").strip()
    if not actor:
        return False, "اسم المعتمد مطلوب."
    from core.cutover import APPROVED, POSTED, STALE, opening_post_block
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = opening_post_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        cursor.execute(
            """
            SELECT id, preparation_status, legacy_stock_snapshot, quantity_decimal, average_cost
            FROM opening_balances
            WHERE product_id=? AND cutover_id=?
            """,
            (product_id, PHASE3_CUTOVER_ID),
        )
        row = cursor.fetchone()
        if row is None:
            connection.rollback()
            return False, "لا يوجد تحضير للرصيد الافتتاحي."
        if row["preparation_status"] == POSTED:
            connection.rollback()
            return True, {"product_id": int(product_id), "preparation_status": POSTED, "idempotent": True}
        cursor.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost FROM products WHERE id=?", (product_id,))
        product = cursor.fetchone()
        current_stock = int(product["stock_quantity"] or 0)
        if row["legacy_stock_snapshot"] is None or int(row["legacy_stock_snapshot"]) != current_stock:
            cursor.execute(
                "UPDATE opening_balances SET preparation_status=?, approved_at=NULL WHERE id=?",
                (STALE, row["id"]),
            )
            connection.commit()
            return False, "الجرد لم يعد صالحاً لأن الرصيد تغيّر بعد التحضير. يلزم جرد جديد."
        if row["preparation_status"] == APPROVED:
            connection.rollback()
            return True, {"product_id": int(product_id), "preparation_status": APPROVED, "idempotent": True}
        if row["preparation_status"] != "PENDING":
            connection.rollback()
            return False, "تحضير الرصيد الافتتاحي غير جاهز للاعتماد."
        cursor.execute(
            "UPDATE opening_balances SET preparation_status=?, approved_at=? WHERE id=? AND preparation_status=?",
            (APPROVED, _now_str(), row["id"], "PENDING"),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر اعتماد الرصيد الافتتاحي."
        connection.commit()
        return True, {"product_id": int(product_id), "preparation_status": APPROVED, "idempotent": False, "approved_by": actor}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def post_verified_opening_balance(
    product_id,
    quantity,
    average_cost,
    posting_key,
    db_path,
    verified_by=None,
    notes=None,
    base_unit_id=None,
    verification_date=None,
    reconciliation_reason=None,
    zero_stock_authorized=False,
):
    """Record one verified opening balance for this cutover.

    The average comes only from the caller. Legacy stock is not copied, and
    ``products.cost_price`` is not read into the average. A second key for the
    same product and cutover conflicts. The same key with the same payload
    returns the original result.
    """
    if not WEIGHTED_AVERAGE_COST_ENABLED:
        return False, "ترحيل متوسط التكلفة غير مفعّل."
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    verified_name = _clean_text(verified_by)
    verified_at = _clean_text(verification_date)
    if verified_name is None or verified_at is None:
        return False, "بيانات التحقق مطلوبة: اسم المعتمد وتاريخ التحقق."
    if isinstance(base_unit_id, bool) or not isinstance(base_unit_id, int):
        return False, "الوحدة الأساسية المعتمدة مطلوبة."
    if not isinstance(zero_stock_authorized, bool):
        return False, "اعتماد التصفير يجب أن يكون قيمة منطقية صريحة."
    reason = _clean_text(reconciliation_reason)
    try:
        quantity_value = accept_quantity(quantity)
        if quantity_value < 0:
            raise DecimalInputError("opening quantity must not be negative")
        average_value = None
        if quantity_value > 0:
            if average_cost is None:
                raise DecimalInputError("verified average cost is required")
            average_value = accept_average_cost(average_cost)
        elif average_cost not in (None, ""):
            average_value = accept_average_cost(average_cost)
    except DecimalInputError:
        return False, "الرصيد الافتتاحي أو متوسط التكلفة غير صالح."
    stored_average = None if average_value is None else average_cost_to_storage(average_value)
    request_payload = {
        "average_cost": stored_average,
        "base_unit_id": base_unit_id,
        "cutover_id": PHASE3_CUTOVER_ID,
        "operation": OPENING_SCOPE,
        "product_id": int(product_id),
        "quantity_decimal": decimal_to_text(quantity_value),
        "reconciliation_reason": reason,
        "verification_date": verified_at,
        "verified_by": verified_name,
        "zero_stock_authorized": zero_stock_authorized,
    }
    payload_hash = _payload_hash(request_payload)
    from core.cutover import POSTED, opening_post_block
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = opening_post_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        if not _posting_tables_ready(cursor):
            connection.rollback()
            return False, "جداول الترحيل غير متاحة في قاعدة البيانات هذه."
        replay = _idempotent_replay(cursor, key, OPENING_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        cursor.execute(
            """
            SELECT id, quantity_decimal, average_cost, base_unit_id, preparation_status, legacy_stock_snapshot,
                   zero_stock_authorized, reconciliation_reason, posting_key
            FROM opening_balances
            WHERE product_id=? AND cutover_id=?
            """,
            (product_id, PHASE3_CUTOVER_ID),
        )
        prepared = cursor.fetchone()
        if prepared is None or prepared["preparation_status"] != "APPROVED":
            connection.rollback()
            return False, "لا يوجد رصيد افتتاحي معتمد لهذا المنتج."
        if prepared["posting_key"]:
            connection.rollback()
            return posting_conflict("يوجد رصيد افتتاحي مرحّل لهذا المنتج في هذه المرحلة.")
        if decimal_from_storage(prepared["quantity_decimal"]) != quantity_value or prepared["average_cost"] != stored_average:
            connection.rollback()
            return False, "الكمية أو المتوسط لا يطابق الجرد المعتمد."
        if prepared["base_unit_id"] != base_unit_id:
            connection.rollback()
            return False, "الوحدة الأساسية لا تطابق الجرد المعتمد."
        cursor.execute(
            "SELECT id, selling_price, cost_price, stock_quantity, stock_quantity_decimal, average_cost, base_unit_id FROM products WHERE id=?",
            (product_id,),
        )
        product = cursor.fetchone()
        if product is None:
            connection.rollback()
            return False, "المنتج غير موجود."
        if int(product["stock_quantity"] or 0) != int(prepared["legacy_stock_snapshot"]):
            connection.rollback()
            return False, "الجرد لم يعد صالحاً لأن الرصيد تغيّر بعد الاعتماد."
        cursor.execute(
            "UPDATE products SET stock_quantity_decimal=?, average_cost=? WHERE id=?",
            (prepared["quantity_decimal"], prepared["average_cost"], product_id),
        )
        if product["base_unit_id"] is None:
            cursor.execute("UPDATE products SET base_unit_id=? WHERE id=? AND base_unit_id IS NULL", (base_unit_id, product_id))
        cursor.execute(
            """
            UPDATE opening_balances
            SET posting_key=?, preparation_status=?, posted_at=?
            WHERE id=? AND preparation_status='APPROVED' AND posting_key IS NULL
            """,
            (key, POSTED, _now_str(), prepared["id"]),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر تثبيت الرصيد الافتتاحي."
        response = {
            "product_id": int(product_id),
            "quantity_decimal": decimal_to_text(quantity_value),
            "average_cost": stored_average,
            "base_unit_id": base_unit_id,
            "cutover_id": PHASE3_CUTOVER_ID,
            "verified_by": verified_name,
            "verification_date": verified_at,
            "idempotent": False,
        }
        _insert_posting_key(cursor, key, OPENING_SCOPE, payload_hash, response, _now_str())
        unchanged = cursor.execute(
            "SELECT selling_price, cost_price, stock_quantity FROM products WHERE id=?",
            (product_id,),
        ).fetchone()
        if (
            unchanged["selling_price"] != product["selling_price"]
            or unchanged["cost_price"] != product["cost_price"]
            or unchanged["stock_quantity"] != product["stock_quantity"]
        ):
            connection.rollback()
            return False, "تم إيقاف الترحيل لأن بيانات المنتج الحالية تغيرت."
        connection.commit()
        return True, response
    except sqlite3.IntegrityError as exc:
        connection.rollback()
        return _integrity_conflict(exc)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def commit_opening_for_cutover(product_id, quantity, average_cost, posting_key, db_path, backup_path, actor="counter", **kwargs):
    """Prepare a count, freeze legacy stock, approve it, and post it.

    Posting still happens only in ``CUTOVER_FROZEN``. The caller's key is the
    post key. Preparation uses a separate key so the two documents stay distinct.
    """
    existing_key = _cross_scope_posting_key(db_path, posting_key)
    if existing_key is not None:
        return existing_key
    prepared = prepare_opening_balance(product_id, quantity, average_cost, f"{posting_key}#prepare", db_path, **kwargs)
    if not prepared[0]:
        return prepared
    from core.cutover import CUTOVER_FROZEN, DECIMAL_ACTIVE, LEGACY_ACTIVE, current_cutover_state, freeze_legacy_stock, verify_cutover_backup

    state = current_cutover_state(db_path)
    if state == LEGACY_ACTIVE:
        verified = verify_cutover_backup(db_path, backup_path, actor)
        if not verified[0]:
            return verified
        frozen = freeze_legacy_stock(db_path, actor)
        if not frozen[0]:
            return frozen
    elif state == DECIMAL_ACTIVE:
        return False, "لا يمكن ترحيل الرصيد الافتتاحي بعد اعتماد الرصيد العشري."
    elif state != CUTOVER_FROZEN:
        return False, "حالة التحويل غير مقروءة."
    approved = approve_opening_balance(product_id, db_path, kwargs.get("verified_by") or actor)
    if not approved[0]:
        return approved
    return post_verified_opening_balance(
        product_id,
        quantity,
        average_cost,
        posting_key,
        db_path,
        verified_by=kwargs.get("verified_by"),
        notes=kwargs.get("notes"),
        base_unit_id=kwargs.get("base_unit_id"),
        verification_date=kwargs.get("verification_date"),
        reconciliation_reason=kwargs.get("reconciliation_reason"),
        zero_stock_authorized=kwargs.get("zero_stock_authorized", False),
    )


def post_purchase_receipt(po_id, posting_key, db_path):
    """Post one receipt atomically. Replaying the same key does not post twice."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    from core.phase4_sales import decimal_cutover_enabled

    if not decimal_cutover_enabled():
        return False, "استلام الكميات العشرية يتطلب التحويل الكامل، ولا يُقبل بينما تحديثات المخزون القديمة فعّالة."
    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    from core.db import get_connection, _now_str

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        from core.cutover import decimal_operation_block

        blocked = decimal_operation_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        if not _phase3_ready(cursor) or not _posting_tables_ready(cursor):
            connection.rollback()
            return False, "ترحيل الاستلام غير متاح في قاعدة البيانات هذه."
        cursor.execute("SELECT id, status, receipt_posting_key FROM purchase_orders WHERE id=?", (po_id,))
        order = cursor.fetchone()
        if order is None:
            connection.rollback()
            return False, "أمر الشراء غير موجود."
        cursor.execute(
            """
            SELECT id, product_id, purchase_unit_id, quantity_decimal, conversion_factor_decimal,
                   purchase_unit_cost_decimal, base_quantity_decimal, line_total_decimal
            FROM purchase_order_items
            WHERE po_id=?
            ORDER BY id
            """,
            (po_id,),
        )
        lines = cursor.fetchall()
        if not lines:
            connection.rollback()
            return False, "أمر الشراء لا يحتوي على أصناف."
        payload_hash = _payload_hash(_receipt_request_payload(po_id, lines))
        replay = _idempotent_replay(cursor, key, PURCHASE_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            if replay[0] and order["status"] == RECEIVED_STATUS and order["receipt_posting_key"] == key:
                return replay
            if replay[0]:
                return False, "حالة أمر الشراء لا تسمح بإعادة الترحيل."
            return replay
        if order["status"] != PENDING_STATUS:
            connection.rollback()
            return False, "حالة أمر الشراء لا تسمح بالاستلام."
        posted_lines = []
        for line in lines:
            try:
                recomputed = quote_purchase_line(line["quantity_decimal"], line["conversion_factor_decimal"], line["purchase_unit_cost_decimal"])
            except DecimalInputError:
                connection.rollback()
                return False, "لقطة سطر الشراء غير صالحة."
            if decimal_to_text(recomputed["base_quantity"]) != line["base_quantity_decimal"] or decimal_to_text(recomputed["total_cost"]) != line["line_total_decimal"]:
                connection.rollback()
                return False, "لقطة سطر الشراء لا تطابق الكمية والتكلفة المحفوظتين."
            cursor.execute(
                "SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price FROM products WHERE id=?",
                (line["product_id"],),
            )
            product = cursor.fetchone()
            if product is None:
                connection.rollback()
                return False, "المنتج غير موجود."
            legacy_stock = 0 if product["stock_quantity"] is None else product["stock_quantity"]
            parsed_decimal = decimal_from_storage(product["stock_quantity_decimal"])
            if parsed_decimal is None and legacy_stock not in (0, None):
                connection.rollback()
                return False, "يوجد رصيد حالي بدون كمية عشرية متحققة. سجّل رصيدًا افتتاحيًا متحققًا قبل الاستلام."
            existing_qty = Decimal("0") if parsed_decimal is None else parsed_decimal
            if existing_qty == 0 and legacy_stock not in (0, None) and not _has_authorized_zero_opening(cursor, line["product_id"]):
                connection.rollback()
                return False, "الرصيد الصفري لا يلغي كمية حالية دون اعتماد صريح."
            existing_average = decimal_from_storage(product["average_cost"])
            try:
                new_average = calculate_weighted_average(existing_qty, existing_average, recomputed["base_quantity"], recomputed["total_cost"])
            except DecimalInputError:
                connection.rollback()
                return False, "متوسط التكلفة المتحقق منه مطلوب قبل إضافة مخزون موجود."
            new_quantity = existing_qty + recomputed["base_quantity"]
            stored_average = average_cost_to_storage(new_average)
            cursor.execute(
                "UPDATE products SET stock_quantity_decimal=?, average_cost=? WHERE id=?",
                (decimal_to_text(new_quantity), stored_average, line["product_id"]),
            )
            cursor.execute(
                "SELECT stock_quantity, cost_price, selling_price FROM products WHERE id=?",
                (line["product_id"],),
            )
            after = cursor.fetchone()
            if after["stock_quantity"] != product["stock_quantity"] or after["cost_price"] != product["cost_price"] or after["selling_price"] != product["selling_price"]:
                connection.rollback()
                return False, "تم إيقاف الترحيل لأن السعر أو الرصيد الحالي تغير."
            posted_lines.append(
                {
                    "product_id": line["product_id"],
                    "base_quantity": decimal_to_text(recomputed["base_quantity"]),
                    "total_cost": decimal_to_text(recomputed["total_cost"]),
                    "average_cost": stored_average,
                    "stock_quantity_decimal": decimal_to_text(new_quantity),
                }
            )
        cursor.execute(
            "UPDATE purchase_orders SET status=?, receipt_posting_key=? WHERE id=? AND status=?",
            (RECEIVED_STATUS, key, po_id, PENDING_STATUS),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر تثبيت حالة الاستلام."
        response = {"purchase_order_id": int(po_id), "idempotent": False, "lines": posted_lines}
        _insert_posting_key(cursor, key, PURCHASE_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except sqlite3.IntegrityError as exc:
        connection.rollback()
        return _integrity_conflict(exc)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def _cross_scope_posting_key(db_path, posting_key):
    """Reject an opening when its post key already belongs to another operation."""
    key = _clean_key(posting_key)
    if key is None:
        return None
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT scope FROM posting_keys WHERE posting_key=?", (key,))
        row = cursor.fetchone()
        if row is not None and row["scope"] != OPENING_SCOPE:
            return posting_conflict("مفتاح الترحيل مستخدم في عملية أخرى.")
        return None
    finally:
        connection.close()


def posting_conflict(detail):
    """Explicit conflict. API callers map ``status_code`` 409."""
    return False, {"conflict": True, "status_code": 409, "detail": detail}


def _insert_posting_key(cursor, key, scope, payload_hash, response, created_at=None):
    if created_at is None:
        from core.db import _now_str

        created_at = _now_str()
    cursor.execute(
        "INSERT INTO posting_keys (posting_key, scope, created_at, payload_hash, response_json) VALUES (?, ?, ?, ?, ?)",
        (key, scope, created_at, payload_hash, _canonical_json(response)),
    )


def _idempotent_replay(cursor, key, scope, payload_hash):
    cursor.execute(
        "SELECT scope, payload_hash, response_json FROM posting_keys WHERE posting_key=?",
        (key,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    if row["scope"] != scope:
        return posting_conflict("مفتاح الترحيل مستخدم في عملية أخرى.")
    if not row["payload_hash"] or row["payload_hash"] != payload_hash:
        return posting_conflict("مفتاح الترحيل مستخدم ببيانات مختلفة.")
    try:
        stored = json.loads(row["response_json"])
    except (TypeError, json.JSONDecodeError):
        return posting_conflict("تعذر قراءة نتيجة الترحيل الأصلية.")
    if not isinstance(stored, dict):
        return posting_conflict("تعذر قراءة نتيجة الترحيل الأصلية.")
    stored = dict(stored)
    stored["idempotent"] = True
    return True, stored


def _receipt_request_payload(po_id, lines):
    return {
        "cutover_id": PHASE3_CUTOVER_ID,
        "lines": [
            {
                "base_quantity_decimal": line["base_quantity_decimal"],
                "conversion_factor_decimal": line["conversion_factor_decimal"],
                "line_id": line["id"],
                "line_total_decimal": line["line_total_decimal"],
                "product_id": line["product_id"],
                "purchase_unit_cost_decimal": line["purchase_unit_cost_decimal"],
                "purchase_unit_id": line["purchase_unit_id"],
                "quantity_decimal": line["quantity_decimal"],
            }
            for line in lines
        ],
        "operation": PURCHASE_SCOPE,
        "purchase_order_id": int(po_id),
    }


def _has_authorized_zero_opening(cursor, product_id):
    cursor.execute(
        """
        SELECT quantity_decimal, zero_stock_authorized, preparation_status
        FROM opening_balances
        WHERE product_id=? AND cutover_id=?
        """,
        (product_id, PHASE3_CUTOVER_ID),
    )
    row = cursor.fetchone()
    if row is None or row["zero_stock_authorized"] != 1 or row["preparation_status"] != "POSTED":
        return False
    quantity = decimal_from_storage(row["quantity_decimal"])
    return quantity == 0


def _payload_hash(payload):
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _canonical_json(payload):
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _integrity_conflict(exc):
    message = str(exc).lower()
    if "opening_balances" in message:
        return posting_conflict("يوجد رصيد افتتاحي متحقق لهذا المنتج في هذه المرحلة.")
    return posting_conflict("مفتاح الترحيل مستخدم ببيانات مختلفة.")


def _clean_key(posting_key):
    key = str(posting_key or "").strip()
    return key or None


def _clean_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _table_exists(cursor, table_name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def _column_exists(cursor, table_name, column_name):
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


def _phase3_ready(cursor):
    required = (
        ("purchase_order_items", "purchase_unit_id"),
        ("purchase_order_items", "quantity_decimal"),
        ("purchase_order_items", "conversion_factor_decimal"),
        ("purchase_order_items", "base_quantity_decimal"),
        ("purchase_order_items", "base_unit_cost"),
        ("purchase_order_items", "purchase_unit_cost_decimal"),
        ("purchase_order_items", "line_total_decimal"),
        ("purchase_orders", "receipt_posting_key"),
        ("products", "stock_quantity_decimal"),
        ("products", "average_cost"),
    )
    return all(_column_exists(cursor, table_name, column_name) for table_name, column_name in required)


def _posting_tables_ready(cursor):
    required = (
        ("posting_keys", "payload_hash"),
        ("posting_keys", "response_json"),
        ("opening_balances", "cutover_id"),
        ("opening_balances", "reconciliation_reason"),
        ("opening_balances", "zero_stock_authorized"),
        ("opening_balances", "base_unit_id"),
        ("opening_balances", "verification_date"),
    )
    return all(_table_exists(cursor, table_name) and _column_exists(cursor, table_name, column_name) for table_name, column_name in required)
