"""Development-only unified inventory operations.

Decimal posting stays off unless the database is ``DECIMAL_ACTIVE`` and the
feature flags agree. Production ``store.db`` is reported as legacy-only and
is not opened by the status read. Stock adjustments write ``stock_quantity_decimal``
only, keep ``average_cost`` unchanged, and record the valuation difference.

Metric definitions
------------------
- Cash collected, including ``sales_today``, session cash, and the legacy chart,
  is the tax-inclusive document total. It is the amount that moved through the
  drawer or the recorded payment method.
- Sales revenue and gross profit after ``DECIMAL_ACTIVE`` use pre-tax snapshot
  amounts: quantity times sale price, minus the snapshotted discount, minus
  historical COGS. Collected tax is reported separately and is not profit.
- Inventory value after ``DECIMAL_ACTIVE`` is decimal on-hand quantity times
  ``average_cost`` for products whose average has been established. A zero
  quantity with no average yet contributes nothing. Legacy integer stock is
  not substituted. Products explicitly marked ``BLOCKED`` are excluded.
- During ``LEGACY_ACTIVE`` the dashboard and profit report keep the existing
  integer quantity and ``cost_price`` calculations, even when Phase 4 tables
  are present.
- During ``CUTOVER_FROZEN`` integer stock is not reported as available. The
  inventory value and low-stock count are withheld until activation.
- A legacy sale with no cost snapshot stays in the unvalued bucket. It is not
  given a fabricated cost. Purchase-return price variance is the stored
  difference between the original purchase cost and the average removed.

Recovery
--------
``CUTOVER_FROZEN`` is reversible only by restoring the verified backup taken
before the freeze and opening that restored file as the store database. Do
not edit ``cutover_control`` by hand and do not post new sales into the frozen
file if the backup is the copy that will be restored.

If activation fails, the state update is one conditional statement inside
``BEGIN IMMEDIATE``. A failure rolls back and leaves ``CUTOVER_FROZEN``.
Fix the blocker list, then activate again. Do not replay opening balances
that are already ``POSTED``.

After ``DECIMAL_ACTIVE`` there is no automatic return to legacy mode. New
sales and receipts stay in the database. Recovery from an operator mistake is
to restore the pre-activation backup only when that backup is still the
desired store, accepting that documents posted after the backup are not in
it. Turning the feature flags off after activation stops decimal posting and
does not re-enable legacy stock writers; turn the same three flags back on
to resume. Do not delete posted sales, receipts, or adjustments to force a
reverse transition.
"""

from decimal import Decimal

from core.cutover import CUTOVER_FROZEN, DECIMAL_ACTIVE, LEGACY_ACTIVE
from core.decimals import (
    FRACTIONAL_POSTING_ENABLED,
    WEIGHTED_AVERAGE_COST_ENABLED,
    DecimalInputError,
    accept_quantity,
    decimal_from_storage,
    decimal_to_text,
    quantize_currency,
)
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE, decimal_cutover_enabled

ADJUSTMENT_SCOPE = "stock_adjustment"
PHASE5_VERSION = 24
PHASE5_DESCRIPTION = "Product inventory origin and cutover block reason"
ORIGIN_LEGACY = "LEGACY"
ORIGIN_POST_CUTOVER = "POST_CUTOVER"
ORIGIN_BLOCKED = "BLOCKED"


def operational_status(db_path):
    """Return the committed cutover mode. Missing state fails closed."""
    from core.cutover import current_cutover_state

    state = current_cutover_state(db_path)
    flags = {
        "fractional_posting_enabled": FRACTIONAL_POSTING_ENABLED,
        "weighted_average_cost_enabled": WEIGHTED_AVERAGE_COST_ENABLED,
        "legacy_stock_writers_active": LEGACY_STOCK_WRITERS_ACTIVE,
    }
    if state == "LEGACY_ONLY":
        return {
            "state": state,
            "decimal_posting": False,
            "legacy_stock_writes": True,
            "inventory_authority": "legacy",
            "flags": flags,
        }
    if state not in (LEGACY_ACTIVE, CUTOVER_FROZEN, DECIMAL_ACTIVE):
        return {
            "state": None,
            "decimal_posting": False,
            "legacy_stock_writes": False,
            "inventory_authority": "unavailable",
            "flags": flags,
        }
    return {
        "state": state,
        "decimal_posting": state == DECIMAL_ACTIVE and decimal_cutover_enabled(),
        "legacy_stock_writes": state == LEGACY_ACTIVE,
        "inventory_authority": (
            "decimal" if state == DECIMAL_ACTIVE else "frozen" if state == CUTOVER_FROZEN else "legacy"
        ),
        "flags": flags,
    }


def apply_inventory_view(rows, db_path):
    """Attach the authoritative on-hand quantity. Decimal mode does not copy integer stock."""
    status = operational_status(db_path)
    units = _base_unit_names(rows, db_path) if status["inventory_authority"] == "decimal" else {}
    presented = []
    for row in rows:
        item = dict(row)
        item["inventory_authority"] = status["inventory_authority"]
        item["cutover_state"] = status["state"]
        if status["inventory_authority"] == "frozen":
            item["base_unit_name"] = None
            item["on_hand_quantity"] = None
            item["on_hand_cost"] = None
            item["on_hand_label"] = "مجمّد"
        elif status["inventory_authority"] == "decimal":
            quantity = item.get("stock_quantity_decimal")
            average = item.get("average_cost")
            unit_name = units.get(item.get("id"))
            item["base_unit_name"] = unit_name
            item["on_hand_quantity"] = quantity
            item["on_hand_cost"] = None if average in (None, "") else average
            if quantity in (None, ""):
                item["on_hand_label"] = "غير مهيأ"
            else:
                item["on_hand_label"] = f"{quantity} {unit_name}" if unit_name else str(quantity)
        else:
            item["base_unit_name"] = None
            item["on_hand_quantity"] = item.get("stock_quantity")
            item["on_hand_cost"] = item.get("cost_price")
            item["on_hand_label"] = str(item.get("stock_quantity"))
        presented.append(item)
    return presented


def preview_decimal_cart(lines, discount, db_path):
    """Quote a decimal cart without posting stock or an invoice."""
    status = operational_status(db_path)
    if not status["decimal_posting"]:
        return False, "معاينة البيع الكسري متاحة فقط بعد اعتماد الرصيد العشري وتوافق المؤشرات."
    from core.db import get_connection
    from core.phase4_sales import allocate_currency, invoice_tax, quote_sale_line, shop_tax_rate

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        quoted_lines = []
        for line in lines:
            prepared, error = _quote_catalog_line(cursor, line, quote_sale_line)
            if error is not None:
                return False, error
            quoted_lines.append(prepared)
        subtotal = sum((line["subtotal"] for line in quoted_lines), Decimal("0"))
        try:
            discount_value = quantize_currency(Decimal(str(discount or "0")))
        except Exception:
            return False, "الخصم غير صالح."
        if discount_value < 0 or discount_value > subtotal:
            return False, "الخصم أكبر من قيمة الفاتورة."
        tax = invoice_tax(subtotal, shop_tax_rate(cursor))
        weights = [line["subtotal"] for line in quoted_lines]
        discount_shares = allocate_currency(weights, discount_value)
        tax_shares = allocate_currency(weights, tax)
        deductions = {}
        response_lines = []
        for index, line in enumerate(quoted_lines):
            deductions[line["product_id"]] = deductions.get(line["product_id"], Decimal("0")) + line["base_quantity"]
            response_lines.append(
                {
                    "product_id": line["product_id"],
                    "product_unit_id": line["product_unit_id"],
                    "unit_name": line["unit_name"],
                    "quantity_decimal": decimal_to_text(line["quantity"]),
                    "base_quantity_decimal": decimal_to_text(line["base_quantity"]),
                    "unit_price_decimal": decimal_to_text(line["unit_price"]),
                    "subtotal_decimal": decimal_to_text(line["subtotal"]),
                    "discount_decimal": decimal_to_text(discount_shares[index]),
                    "tax_decimal": decimal_to_text(tax_shares[index]),
                    "cogs_amount": decimal_to_text(line["cogs_amount"]),
                }
            )
        stock = []
        for product_id, base_quantity in deductions.items():
            cursor.execute(
                "SELECT stock_quantity_decimal, average_cost FROM products WHERE id=?",
                (product_id,),
            )
            product = cursor.fetchone()
            if product is None or product["stock_quantity_decimal"] is None:
                return False, "المنتج بلا رصيد عشري معتمد."
            on_hand = decimal_from_storage(product["stock_quantity_decimal"])
            stock.append(
                {
                    "product_id": product_id,
                    "on_hand_decimal": product["stock_quantity_decimal"],
                    "deduction_decimal": decimal_to_text(base_quantity),
                    "remaining_decimal": decimal_to_text(on_hand - base_quantity),
                }
            )
        total = quantize_currency(subtotal + tax - discount_value)
        return True, {
            "subtotal_decimal": decimal_to_text(subtotal),
            "discount_decimal": decimal_to_text(discount_value),
            "tax_decimal": decimal_to_text(tax),
            "total_decimal": decimal_to_text(total),
            "lines": response_lines,
            "stock": stock,
        }
    finally:
        connection.close()


def post_stock_adjustment(product_id, new_quantity, reason, posting_key, db_path, user_id=None):
    """Set one decimal on-hand quantity. Average cost stays unchanged."""
    status = operational_status(db_path)
    if not status["decimal_posting"]:
        return False, "تسوية المخزون العشري متاحة فقط بعد اعتماد الرصيد العشري وتوافق المؤشرات."
    reason_text = str(reason or "").strip()
    if not reason_text:
        return False, "سبب التسوية مطلوب."
    from core.phase1_foundation import is_production_database

    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    from core.db import get_connection, _now_str
    from core.phase3_purchasing import _clean_key, _idempotent_replay, _insert_posting_key, _payload_hash

    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    try:
        quantity_value = accept_quantity(new_quantity)
        if quantity_value < 0:
            raise DecimalInputError("negative stock")
    except DecimalInputError:
        return False, "كمية التسوية غير صالحة."
    request_payload = {
        "new_quantity": decimal_to_text(quantity_value),
        "operation": ADJUSTMENT_SCOPE,
        "product_id": int(product_id),
        "reason": reason_text,
    }
    payload_hash = _payload_hash(request_payload)
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        from core.cutover import decimal_operation_block

        blocked = decimal_operation_block(cursor)
        if blocked is not None or not decimal_cutover_enabled():
            connection.rollback()
            return False, blocked or "تسوية المخزون العشري غير مفعّلة."
        replay = _idempotent_replay(cursor, key, ADJUSTMENT_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        cursor.execute(
            """
            SELECT id, stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price
            FROM products WHERE id=?
            """,
            (product_id,),
        )
        product = cursor.fetchone()
        if product is None:
            connection.rollback()
            return False, "المنتج غير موجود."
        if product["stock_quantity_decimal"] is None or product["average_cost"] is None:
            connection.rollback()
            return False, "المنتج بلا رصيد عشري معتمد."
        previous = decimal_from_storage(product["stock_quantity_decimal"])
        average = decimal_from_storage(product["average_cost"])
        difference = quantity_value - previous
        value = quantize_currency(difference * average)
        response = {
            "product_id": int(product_id),
            "previous_quantity_decimal": decimal_to_text(previous),
            "new_quantity_decimal": decimal_to_text(quantity_value),
            "difference_decimal": decimal_to_text(difference),
            "average_cost_snapshot": product["average_cost"],
            "value_amount": decimal_to_text(value),
            "reason": reason_text,
            "idempotent": False,
        }
        cursor.execute(
            "UPDATE products SET stock_quantity_decimal=? WHERE id=?",
            (decimal_to_text(quantity_value), product_id),
        )
        cursor.execute(
            "SELECT stock_quantity, cost_price, selling_price, average_cost FROM products WHERE id=?",
            (product_id,),
        )
        unchanged = cursor.fetchone()
        if (
            unchanged["stock_quantity"] != product["stock_quantity"]
            or unchanged["cost_price"] != product["cost_price"]
            or unchanged["selling_price"] != product["selling_price"]
            or unchanged["average_cost"] != product["average_cost"]
        ):
            connection.rollback()
            return False, "تم إيقاف التسوية لأن بيانات المنتج تغيرت."
        cursor.execute(
            """
            INSERT INTO inventory_adjustments (
                product_id, previous_quantity_decimal, new_quantity_decimal, difference_decimal,
                average_cost_snapshot, value_amount, reason, user_id, created_at, posting_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                response["previous_quantity_decimal"],
                response["new_quantity_decimal"],
                response["difference_decimal"],
                response["average_cost_snapshot"],
                response["value_amount"],
                reason_text,
                user_id,
                _now_str(),
                key,
            ),
        )
        _insert_posting_key(cursor, key, ADJUSTMENT_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def cutover_readiness(db_path):
    """Report whether a development database can activate. This does not change state."""
    from core.phase1_foundation import is_production_database

    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    status = operational_status(db_path)
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT p.id, p.sku, p.name, p.base_unit_id, u.name AS base_unit_name
            FROM products p
            LEFT JOIN units u ON u.id = p.base_unit_id
            ORDER BY p.id
            """
        )
        blocked = activation_blockers(cursor)
        cursor.execute("SELECT state, backup_verified_at, backup_reference FROM cutover_control WHERE id=1")
        control = cursor.fetchone()
    finally:
        connection.close()
    return True, {
        "state": status["state"],
        "decimal_posting": status["decimal_posting"],
        "legacy_stock_writes": status["legacy_stock_writes"],
        "flags": status["flags"],
        "backup_verified": bool(control and control["backup_verified_at"] and control["backup_reference"]),
        "blocked_products": blocked,
        "ready_to_activate": status["state"] == CUTOVER_FROZEN and not blocked and bool(control and control["backup_verified_at"]),
    }


def apply_phase5(cursor):
    """Add inventory origin. Existing rows are legacy and cannot be relabeled later."""
    from core.db import _column_exists, _table_exists

    if not _table_exists(cursor, "products"):
        return
    if not _column_exists(cursor, "products", "inventory_origin"):
        cursor.execute("ALTER TABLE products ADD COLUMN inventory_origin TEXT")
    if not _column_exists(cursor, "products", "cutover_block_reason"):
        cursor.execute("ALTER TABLE products ADD COLUMN cutover_block_reason TEXT")
    cursor.execute(
        "UPDATE products SET inventory_origin=? WHERE inventory_origin IS NULL",
        (ORIGIN_LEGACY,),
    )
    cursor.execute(
        """
        CREATE TRIGGER IF NOT EXISTS protect_inventory_origin
        BEFORE UPDATE OF inventory_origin ON products
        FOR EACH ROW
        WHEN NOT (
            (OLD.inventory_origin IS NULL AND NEW.inventory_origin = 'LEGACY')
            OR (OLD.inventory_origin = 'LEGACY' AND NEW.inventory_origin = 'BLOCKED')
        )
        BEGIN
            SELECT RAISE(ABORT, 'inventory origin cannot be reassigned');
        END
        """
    )
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (PHASE5_VERSION, PHASE5_DESCRIPTION),
    )


def migrate_phase5(db_path):
    """Apply migration 24. Production is refused before the file is opened."""
    from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for inventory origin.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_phase5(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def activation_blockers(cursor):
    """Products that must stop activation. Readiness and activation both use this list."""
    from core.phase3_purchasing import PHASE3_CUTOVER_ID

    if not _column_exists(cursor, "products", "inventory_origin"):
        origin_sql = "NULL AS inventory_origin"
    else:
        origin_sql = "inventory_origin"
    cursor.execute(
        f"""
        SELECT id, sku, base_unit_id, {origin_sql}, stock_quantity, stock_quantity_decimal, average_cost
        FROM products
        ORDER BY id
        """
    )
    blocked = []
    for product in cursor.fetchall():
        origin = product["inventory_origin"] or ORIGIN_LEGACY
        if origin == ORIGIN_BLOCKED:
            continue
        if origin == ORIGIN_POST_CUTOVER:
            if not _post_cutover_initialized(product):
                blocked.append({"product_id": product["id"], "sku": product["sku"], "reason": "منتج بعد التحويل لم يُهيأ على صفر"})
            continue
        if product["base_unit_id"] is None:
            blocked.append({"product_id": product["id"], "sku": product["sku"], "reason": "بلا وحدة أساسية"})
            continue
        if not _has_posted_opening(cursor, product["id"], PHASE3_CUTOVER_ID):
            blocked.append({"product_id": product["id"], "sku": product["sku"], "reason": "بلا رصيد افتتاحي مرحّل"})
    return blocked


def block_legacy_product(product_id, reason, db_path, actor):
    """Exclude one legacy product from activation. This is not a stock posting."""
    reason_text = str(reason or "").strip()
    actor_name = str(actor or "").strip()
    if not reason_text or not actor_name:
        return False, "سبب الاستبعاد واسم المنفّذ مطلوبان."
    from core.phase1_foundation import is_production_database

    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        from core.cutover import _locked_state

        state, error = _locked_state(cursor)
        if error is not None or state not in (LEGACY_ACTIVE, CUTOVER_FROZEN):
            connection.rollback()
            return False, error or "استبعاد المنتج متاح قبل اعتماد الرصيد العشري فقط."
        cursor.execute(
            "SELECT id, inventory_origin, base_unit_id FROM products WHERE id=?",
            (product_id,),
        )
        product = cursor.fetchone()
        if product is None:
            connection.rollback()
            return False, "المنتج غير موجود."
        if product["inventory_origin"] == ORIGIN_BLOCKED:
            connection.rollback()
            return True, {"product_id": int(product_id), "inventory_origin": ORIGIN_BLOCKED, "idempotent": True}
        if product["inventory_origin"] != ORIGIN_LEGACY:
            connection.rollback()
            return False, "لا يمكن تغيير أصل منتج أُنشئ بعد التحويل."
        from core.phase3_purchasing import PHASE3_CUTOVER_ID

        if _has_posted_opening(cursor, product_id, PHASE3_CUTOVER_ID):
            connection.rollback()
            return False, "المنتج لديه رصيد افتتاحي مرحّل ولا يُستبعد."
        cursor.execute(
            "UPDATE products SET inventory_origin=?, cutover_block_reason=? WHERE id=? AND inventory_origin=?",
            (ORIGIN_BLOCKED, reason_text, product_id, ORIGIN_LEGACY),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر استبعاد المنتج."
        connection.commit()
        return True, {"product_id": int(product_id), "inventory_origin": ORIGIN_BLOCKED, "idempotent": False, "actor": actor_name}
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def block_legacy_products_without_base_unit(db_path, reason, actor):
    """Explicitly block every legacy product that has no base unit."""
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT id FROM products WHERE inventory_origin=? AND base_unit_id IS NULL",
            (ORIGIN_LEGACY,),
        )
        product_ids = [row["id"] for row in cursor.fetchall()]
    finally:
        connection.close()
    blocked = []
    for product_id in product_ids:
        result = block_legacy_product(product_id, reason, db_path, actor)
        if not result[0]:
            return result
        blocked.append(product_id)
    return True, {"product_ids": blocked}


def inventory_dashboard_figures(db_path):
    """Inventory cards for the current cutover state. Legacy returns None."""
    status = operational_status(db_path)
    if status["inventory_authority"] == "legacy":
        return None
    if status["inventory_authority"] == "frozen":
        return {
            "inventory_value": None,
            "low_stock": None,
            "inventory_status": "frozen",
            "inventory_available": False,
            "sales_amount_basis": "cash_collected_tax_inclusive",
        }
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        value, low_stock, unvalued = _decimal_inventory_totals(cursor)
    finally:
        connection.close()
    return {
        "inventory_value": value,
        "low_stock": low_stock,
        "unvalued_stock_products": unvalued,
        "inventory_status": "decimal",
        "inventory_available": True,
        "sales_amount_basis": "cash_collected_tax_inclusive",
    }


def valued_net_revenue_for_date(cursor, date_prefix):
    """Pre-tax valued revenue minus pre-tax valued returns for one day."""
    from core.phase4_sales import parse_money

    if not _column_exists(cursor, "phase4_sale_lines", "cogs_amount"):
        return Decimal("0.00")
    cursor.execute(
        """
        SELECT s.id, s.discount_decimal, s.posting_key
        FROM sales s
        WHERE s.sale_date LIKE ?
        """,
        (f"{date_prefix}%",),
    )
    revenue = Decimal("0")
    for sale in cursor.fetchall():
        cursor.execute(
            "SELECT quantity_decimal, unit_price_decimal, cogs_amount FROM phase4_sale_lines WHERE sale_id=?",
            (sale["id"],),
        )
        lines = cursor.fetchall()
        if not lines or not sale["posting_key"] or sale["discount_decimal"] is None:
            continue
        if any(line["cogs_amount"] is None for line in lines):
            continue
        for line in lines:
            revenue += parse_money(line["quantity_decimal"]) * parse_money(line["unit_price_decimal"])
        revenue -= parse_money(sale["discount_decimal"])
    if _column_exists(cursor, "phase4_customer_return_lines", "subtotal_decimal"):
        cursor.execute(
            """
            SELECT l.subtotal_decimal, l.discount_amount_decimal
            FROM phase4_customer_return_lines l
            JOIN phase4_customer_returns r ON r.id = l.return_id
            WHERE r.return_date LIKE ?
            """,
            (f"{date_prefix}%",),
        )
        for row in cursor.fetchall():
            revenue -= parse_money(row["subtotal_decimal"]) - parse_money(row["discount_amount_decimal"])
    return quantize_currency(revenue)


def sales_amount_basis(db_path):
    status = operational_status(db_path)
    if status["state"] == DECIMAL_ACTIVE:
        return "pre_tax_valued_revenue"
    return "cash_collected_tax_inclusive"


def _decimal_inventory_totals(cursor):
    from core.db import round_amount
    from core.phase4_sales import parse_money

    cursor.execute(
        """
        SELECT stock_quantity, stock_quantity_decimal, average_cost, reorder_level, inventory_origin
        FROM products
        """
    )
    value = Decimal("0")
    low_stock = 0
    unvalued = 0
    for product in cursor.fetchall():
        if product["inventory_origin"] == ORIGIN_BLOCKED:
            continue
        quantity = product["stock_quantity_decimal"]
        average = product["average_cost"]
        if quantity in (None, ""):
            if product["stock_quantity"] not in (0, None):
                unvalued += 1
            continue
        parsed_quantity = parse_money(quantity)
        if average not in (None, ""):
            value += parsed_quantity * parse_money(average)
        elif parsed_quantity != 0:
            unvalued += 1
        if parsed_quantity <= Decimal(str(product["reorder_level"] or 0)):
            low_stock += 1
    return round_amount(quantize_currency(value)), low_stock, unvalued


def _post_cutover_initialized(product):
    if product["base_unit_id"] is None:
        return False
    if int(product["stock_quantity"] or 0) != 0:
        return False
    if product["average_cost"] not in (None, ""):
        return False
    return _is_exact_zero(product["stock_quantity_decimal"])


def _is_exact_zero(value):
    if value in (None, ""):
        return False
    return decimal_from_storage(value) == Decimal("0")


def _has_posted_opening(cursor, product_id, cutover_id):
    if not _table_exists(cursor, "opening_balances"):
        return False
    cursor.execute(
        """
        SELECT 1 FROM opening_balances
        WHERE product_id=? AND cutover_id=? AND preparation_status='POSTED'
        """,
        (product_id, cutover_id),
    )
    return cursor.fetchone() is not None


def _column_exists(cursor, table_name, column_name):
    if not _table_exists(cursor, table_name):
        return False
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


def _table_exists(cursor, table_name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def _quote_catalog_line(cursor, line, quote_sale_line):
    from core.phase4_sales import _prepare_sale_line

    quoted, error = _prepare_sale_line(cursor, line)
    if error is not None:
        return None, error
    return quoted, None


def _base_unit_names(rows, db_path):
    product_ids = [row.get("id") for row in rows if row.get("id") is not None]
    if not product_ids:
        return {}
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='units'")
        if cursor.fetchone() is None:
            return {}
        cursor.execute("SELECT 1 FROM pragma_table_info('products') WHERE name='base_unit_id'")
        if cursor.fetchone() is None:
            return {}
        placeholders = ",".join("?" for _ in product_ids)
        cursor.execute(
            f"""
            SELECT p.id, u.name AS base_unit_name
            FROM products p
            LEFT JOIN units u ON u.id = p.base_unit_id
            WHERE p.id IN ({placeholders})
            """,
            product_ids,
        )
        return {row["id"]: row["base_unit_name"] for row in cursor.fetchall()}
    finally:
        connection.close()
