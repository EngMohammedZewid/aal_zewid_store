"""Development-only fractional sales, historical COGS, and inventory returns.

Migration 22 adds snapshot columns and two return tables. It does not fill
stock, prices, invoices, or averages. ``migrate_phase4`` refuses the repository
``store.db`` before opening it. ``init_db`` skips this migration on that file.

Posting stays off while either feature flag is false,
``LEGACY_STOCK_WRITERS_ACTIVE`` is true, or the database state is not
``DECIMAL_ACTIVE``. Decimal quantities are stored on
``phase4_sale_lines``. The integer ``sale_items.quantity`` column is left to
legacy sales. Decimal sales and refunds require an open cashier session.
Reports read decimal lines and legacy lines through one helper so revenue and
COGS are counted once. A legacy sale without a cost snapshot stays in the
unvalued bucket and is not costed at the current product price.

Customer returns add the goods back at the original sale-time base cost, which
updates the weighted average. Purchase returns remove stock at the current
average and leave that average unchanged. The supplier refund uses the original
purchase price. The difference is purchase-price variance.

Tax remains 8 percent of the pre-discount subtotal. Gross profit uses pre-tax
revenue minus historical COGS and does not include collected tax.

Development cutover state is stored in ``cutover_control``. Decimal posting
also requires ``DECIMAL_ACTIVE``, and legacy stock writers stop at
``CUTOVER_FROZEN``. Production flags stay off. Turning the live store over
still has to switch these writers and readers in the same release:

- ``record_sale`` and ``record_sale_return``
- ``mark_po_received`` and decimal receipt posting
- ``adjust_stock``, ``add_product``, and ``update_product``
- POS availability, inventory screens, and the desktop POS
- ``get_financial_overview`` and ``get_dashboard_summary``
- cashier-session cash, which must start reading the decimal documents

Until that cutover, decimal on-hand is ``stock_quantity_decimal`` only. A null
decimal balance is not replaced with ``stock_quantity``.
"""

import sqlite3
from decimal import Decimal

from core.decimals import (
    FRACTIONAL_POSTING_ENABLED,
    WEIGHTED_AVERAGE_COST_ENABLED,
    DecimalInputError,
    accept_currency,
    accept_quantity,
    average_cost_to_storage,
    decimal_from_storage,
    decimal_to_text,
    quantize_currency,
)
from core.phase1_foundation import is_production_database
from core.phase3_purchasing import (
    _idempotent_replay,
    _insert_posting_key,
    _payload_hash,
    calculate_weighted_average,
    confirmed_purchase_conversion,
    posting_conflict,
)

PHASE4_VERSION = 22
PHASE4_DESCRIPTION = (
    "Phase 4 fractional sales: COGS snapshots and separate return documents. "
    "No stock, price, invoice, or average values were filled."
)
SALE_SCOPE = "fractional_sale"
CUSTOMER_RETURN_SCOPE = "customer_return"
PURCHASE_RETURN_SCOPE = "purchase_return"
TAX_RATE = Decimal("0.08")
LEGACY_STOCK_WRITERS_ACTIVE = True


def apply_phase4(cursor):
    """Add Phase 4 snapshot columns and return tables. Financial rows are not updated."""
    if not _table_exists(cursor, "schema_migrations"):
        return
    _add_column(cursor, "sales", "posting_key", "TEXT")
    _add_column(cursor, "sales", "discount_decimal", "TEXT")
    _add_column(cursor, "sales", "tax_amount_decimal", "TEXT")
    _add_column(cursor, "sale_items", "conversion_factor_decimal", "TEXT")
    _add_column(cursor, "sale_items", "unit_price_decimal", "TEXT")
    _add_column(cursor, "purchase_returns", "conversion_factor_decimal", "TEXT")
    _add_column(cursor, "phase4_customer_returns", "session_id", "INTEGER")
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS phase4_sale_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            product_unit_id INTEGER,
            unit_name TEXT NOT NULL,
            quantity_decimal TEXT NOT NULL,
            conversion_factor_decimal TEXT NOT NULL,
            base_quantity_decimal TEXT NOT NULL,
            unit_price_decimal TEXT NOT NULL,
            subtotal_decimal TEXT NOT NULL,
            discount_amount_decimal TEXT NOT NULL,
            tax_amount_decimal TEXT NOT NULL,
            base_unit_cost TEXT NOT NULL,
            cogs_amount TEXT NOT NULL,
            FOREIGN KEY (sale_id) REFERENCES sales(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT,
            FOREIGN KEY (product_unit_id) REFERENCES product_units(id) ON DELETE SET NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS phase4_customer_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_sale_id INTEGER NOT NULL,
            session_id INTEGER,
            return_date TEXT NOT NULL,
            total_amount TEXT NOT NULL,
            refund_method TEXT NOT NULL,
            reason TEXT,
            notes TEXT,
            posting_key TEXT UNIQUE,
            created_at TEXT NOT NULL,
            FOREIGN KEY (original_sale_id) REFERENCES sales(id) ON DELETE RESTRICT,
            FOREIGN KEY (session_id) REFERENCES pos_sessions(id) ON DELETE RESTRICT
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS phase4_customer_return_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            return_id INTEGER NOT NULL,
            phase4_sale_line_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity_decimal TEXT NOT NULL,
            conversion_factor_decimal TEXT NOT NULL,
            base_quantity_decimal TEXT NOT NULL,
            unit_price_decimal TEXT NOT NULL,
            subtotal_decimal TEXT NOT NULL,
            tax_amount_decimal TEXT NOT NULL,
            discount_amount_decimal TEXT NOT NULL,
            line_total_decimal TEXT NOT NULL,
            cost_snapshot TEXT NOT NULL,
            cogs_amount TEXT NOT NULL,
            FOREIGN KEY (return_id) REFERENCES phase4_customer_returns(id) ON DELETE CASCADE,
            FOREIGN KEY (phase4_sale_line_id) REFERENCES phase4_sale_lines(id) ON DELETE RESTRICT,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_phase4_return_lines_sale_line ON phase4_customer_return_lines(phase4_sale_line_id)"
    )
    if _column_exists(cursor, "phase4_customer_return_lines", "original_sale_item_id") and not _column_exists(cursor, "phase4_customer_return_lines", "phase4_sale_line_id"):
        cursor.execute("SELECT COUNT(*) FROM phase4_customer_return_lines")
        if cursor.fetchone()[0] == 0:
            cursor.execute("DROP TABLE phase4_customer_return_lines")
            cursor.execute(
                """
                CREATE TABLE phase4_customer_return_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    return_id INTEGER NOT NULL,
                    phase4_sale_line_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL,
                    quantity_decimal TEXT NOT NULL,
                    conversion_factor_decimal TEXT NOT NULL,
                    base_quantity_decimal TEXT NOT NULL,
                    unit_price_decimal TEXT NOT NULL,
                    subtotal_decimal TEXT NOT NULL,
                    tax_amount_decimal TEXT NOT NULL,
                    discount_amount_decimal TEXT NOT NULL,
                    line_total_decimal TEXT NOT NULL,
                    cost_snapshot TEXT NOT NULL,
                    cogs_amount TEXT NOT NULL,
                    FOREIGN KEY (return_id) REFERENCES phase4_customer_returns(id) ON DELETE CASCADE,
                    FOREIGN KEY (phase4_sale_line_id) REFERENCES phase4_sale_lines(id) ON DELETE RESTRICT,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT
                )
                """
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_phase4_return_lines_sale_line ON phase4_customer_return_lines(phase4_sale_line_id)")
        else:
            _add_column(cursor, "phase4_customer_return_lines", "phase4_sale_line_id", "INTEGER")
    cursor.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
        (PHASE4_VERSION, PHASE4_DESCRIPTION),
    )


def migrate_phase4(db_path):
    """Apply migration 22. A repository database is refused before it is opened."""
    from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for Phase 4.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_phase4(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def quote_sale_line(quantity, conversion_factor, unit_price, average_cost=None):
    """Price one sale line. Base quantity and COGS stay exact."""
    quantity_value = accept_quantity(quantity)
    factor = accept_quantity(conversion_factor)
    price = accept_currency(unit_price)
    average = None if average_cost in (None, "") else decimal_from_storage(average_cost)
    if quantity_value <= 0 or factor <= 0 or price <= 0:
        raise DecimalInputError("quantity, conversion factor, and selling price must be positive")
    if average is not None and average < 0:
        raise DecimalInputError("verified average cost must not be negative")
    base_quantity = quantity_value * factor
    return {
        "quantity": quantity_value,
        "conversion_factor": factor,
        "unit_price": price,
        "base_quantity": base_quantity,
        "subtotal": quantity_value * price,
        "average_cost": average,
        "cogs_amount": None if average is None else base_quantity * average,
    }


def invoice_tax(subtotal, rate=TAX_RATE):
    """Tax on the pre-discount subtotal, at currency precision."""
    return quantize_currency(parse_money(subtotal) * rate)


def shop_tax_rate(cursor):
    from core.settings import read_settings, tax_rate

    return tax_rate(read_settings(cursor))


def allocate_currency(weights, total):
    """Split a currency amount by weight.

    Each share is capped by the amount still unallocated, and the last share
    receives exactly what remains. The shares therefore sum to the header and
    never exceed it.
    """
    amount = quantize_currency(total)
    if not weights:
        return []
    weight_sum = sum((parse_money(weight) for weight in weights), Decimal("0"))
    shares = []
    running = Decimal("0.00")
    last_index = len(weights) - 1
    for index, weight in enumerate(weights):
        remaining = quantize_currency(amount - running)
        if remaining < 0:
            remaining = Decimal("0.00")
        if index == last_index or weight_sum == 0:
            share = remaining
        else:
            share = quantize_currency(amount * parse_money(weight) / weight_sum)
            if share > remaining:
                share = remaining
            if share < 0:
                share = Decimal("0.00")
            running += share
        shares.append(share)
    return shares


def remaining_currency_share(allocated, already_returned, ratio, exhausts_line):
    """Return the next reversal, never more than the amount still unrecovered."""
    remaining = quantize_currency(parse_money(allocated) - parse_money(already_returned))
    if remaining < 0:
        remaining = Decimal("0.00")
    if exhausts_line:
        return remaining
    proposed = quantize_currency(parse_money(allocated) * parse_money(ratio))
    if proposed > remaining:
        return remaining
    if proposed < 0:
        return Decimal("0.00")
    return proposed


def decimal_cutover_enabled():
    """True only when fractional sales, weighted average, and legacy lock all agree."""
    return FRACTIONAL_POSTING_ENABLED and WEIGHTED_AVERAGE_COST_ENABLED and not LEGACY_STOCK_WRITERS_ACTIVE


def customer_return_average(existing_quantity, existing_average_cost, returned_base_quantity, original_base_unit_cost):
    """Blend returned goods back at the original sale cost.

    Zero on-hand stock takes the original sale cost as the new average. A zero
    original cost still changes the denominator, so the current average is diluted
    by the returned quantity instead of being left unchanged.
    """
    existing_qty = parse_money(existing_quantity)
    returned_base = parse_money(returned_base_quantity)
    original_cost = parse_money(original_base_unit_cost)
    if existing_qty < 0 or returned_base <= 0 or original_cost < 0:
        raise DecimalInputError("return stock values must be positive")
    if existing_qty == 0:
        return original_cost
    if existing_average_cost is None:
        raise DecimalInputError("verified average cost is required when stock is already on hand")
    returned_value = returned_base * original_cost
    if returned_value == 0:
        return (existing_qty * parse_money(existing_average_cost)) / (existing_qty + returned_base)
    return calculate_weighted_average(existing_qty, existing_average_cost, returned_base, returned_value)


def quote_purchase_return(return_quantity, conversion_factor, purchase_unit_cost, current_average_cost):
    """Remove stock at the current average and refund the original purchase price."""
    quantity_value = accept_quantity(return_quantity)
    factor = accept_quantity(conversion_factor)
    unit_cost = accept_currency(purchase_unit_cost)
    average = decimal_from_storage(current_average_cost)
    if quantity_value <= 0 or factor <= 0 or unit_cost <= 0:
        raise DecimalInputError("return quantity, conversion, and purchase cost must be positive")
    if average is None or average < 0:
        raise DecimalInputError("verified average cost is required")
    base_quantity = quantity_value * factor
    refund = quantity_value * unit_cost
    carrying_value = base_quantity * average
    return {
        "quantity": quantity_value,
        "conversion_factor": factor,
        "base_quantity": base_quantity,
        "refund_amount": refund,
        "carrying_value": carrying_value,
        "variance_amount": refund - carrying_value,
        "average_cost": average,
    }


def post_fractional_sale(lines, discount, payment_method, posting_key, db_path, customer_id=None, session_id=None):
    """Post one decimal sale. Legacy integer stock and selling prices are not changed."""
    refused = _refuse_posting(db_path)
    if refused is not None:
        return refused
    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    if session_id is None:
        return False, "لا توجد جلسة كاشير مفتوحة"
    if not lines:
        return False, "أضف صنفاً واحداً على الأقل للفاتورة."
    method = _clean_text(payment_method)
    if method is None:
        return False, "طريقة الدفع مطلوبة."
    try:
        discount_value = accept_currency(discount)
        if discount_value < 0:
            raise DecimalInputError("discount must not be negative")
    except DecimalInputError:
        return False, "الخصم غير صالح."
    from core.db import get_connection, _get_open_session_or_error, _now_str

    payload_hash = None
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = _decimal_state_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        session, session_error = _get_open_session_or_error(cursor, session_id)
        if session_error:
            connection.rollback()
            return False, session_error
        if not _phase4_ready(cursor):
            connection.rollback()
            return False, "ترحيل البيع الكسري غير متاح في قاعدة البيانات هذه."
        request_payload = {
            "customer_id": None if customer_id is None else int(customer_id),
            "discount": decimal_to_text(discount_value),
            "session_id": int(session_id),
            "lines": [
                {
                    "conversion_factor": _clean_text(line["conversion_factor"]),
                    "product_id": int(line["product_id"]),
                    "product_unit_id": int(line["product_unit_id"]),
                    "quantity": _clean_text(line["quantity"]),
                    "unit_price": _clean_text(line["unit_price"]),
                }
                for line in lines
            ],
            "operation": SALE_SCOPE,
            "payment_method": method,
        }
        payload_hash = _payload_hash(request_payload)
        replay = _idempotent_replay(cursor, key, SALE_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        prepared = []
        products = {}
        for line in lines:
            quoted, error = _prepare_sale_line(cursor, line)
            if error is not None:
                connection.rollback()
                return False, error
            product_id = quoted["product_id"]
            if product_id not in products:
                product, error = _load_sellable_product(cursor, product_id)
                if error is not None:
                    connection.rollback()
                    return False, error
                products[product_id] = product
            if quoted["average_cost"] is None or quoted["average_cost"] != products[product_id]["average_cost"]:
                connection.rollback()
                return False, "متوسط التكلفة تغيّر أثناء تجهيز الفاتورة."
            prepared.append(quoted)
        demand = {}
        for quoted in prepared:
            demand[quoted["product_id"]] = demand.get(quoted["product_id"], Decimal("0")) + quoted["base_quantity"]
        for product_id, required in demand.items():
            if required > products[product_id]["quantity"]:
                connection.rollback()
                return False, "الكمية المطلوبة غير متوفرة في المخزون العشري."
        subtotal = sum((quoted["subtotal"] for quoted in prepared), Decimal("0"))
        if discount_value > subtotal:
            connection.rollback()
            return False, "الخصم أكبر من إجمالي الفاتورة."
        tax = invoice_tax(subtotal, shop_tax_rate(cursor))
        weights = [quoted["subtotal"] for quoted in prepared]
        tax_shares = allocate_currency(weights, tax)
        discount_shares = allocate_currency(weights, discount_value)
        if sum(tax_shares, Decimal("0.00")) != tax or sum(discount_shares, Decimal("0.00")) != discount_value:
            connection.rollback()
            return False, "تعذر توزيع الضريبة أو الخصم على أسطر الفاتورة."
        total = quantize_currency(subtotal - discount_value + tax)
        cursor.execute(
            """
            INSERT INTO sales (
                sale_date, customer_id, total_amount, discount, tax_amount, payment_method, session_id, user_id, posting_key,
                discount_decimal, tax_amount_decimal
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                _now_str(),
                customer_id,
                decimal_to_text(total),
                decimal_to_text(discount_value),
                decimal_to_text(tax),
                method,
                int(session["id"]),
                key,
                decimal_to_text(discount_value),
                decimal_to_text(tax),
            ),
        )
        sale_id = cursor.lastrowid
        response_lines = []
        cogs_total = Decimal("0")
        for index, quoted in enumerate(prepared):
            cursor.execute(
                """
                INSERT INTO phase4_sale_lines (
                    sale_id, product_id, product_unit_id, unit_name, quantity_decimal, conversion_factor_decimal,
                    base_quantity_decimal, unit_price_decimal, subtotal_decimal, discount_amount_decimal,
                    tax_amount_decimal, base_unit_cost, cogs_amount
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_id,
                    quoted["product_id"],
                    quoted["product_unit_id"],
                    quoted["unit_name"],
                    decimal_to_text(quoted["quantity"]),
                    decimal_to_text(quoted["conversion_factor"]),
                    decimal_to_text(quoted["base_quantity"]),
                    decimal_to_text(quoted["unit_price"]),
                    decimal_to_text(quoted["subtotal"]),
                    decimal_to_text(discount_shares[index]),
                    decimal_to_text(tax_shares[index]),
                    average_cost_to_storage(quoted["average_cost"]),
                    decimal_to_text(quoted["cogs_amount"]),
                ),
            )
            cogs_total += quoted["cogs_amount"]
            response_lines.append(
                {
                    "sale_line_id": cursor.lastrowid,
                    "sale_item_id": cursor.lastrowid,
                    "product_id": quoted["product_id"],
                    "product_unit_id": quoted["product_unit_id"],
                    "unit_name": quoted["unit_name"],
                    "quantity_decimal": decimal_to_text(quoted["quantity"]),
                    "conversion_factor_decimal": decimal_to_text(quoted["conversion_factor"]),
                    "base_quantity_decimal": decimal_to_text(quoted["base_quantity"]),
                    "unit_price_decimal": decimal_to_text(quoted["unit_price"]),
                    "subtotal_decimal": decimal_to_text(quoted["subtotal"]),
                    "discount_decimal": decimal_to_text(discount_shares[index]),
                    "tax_decimal": decimal_to_text(tax_shares[index]),
                    "base_unit_cost": average_cost_to_storage(quoted["average_cost"]),
                    "cogs_amount": decimal_to_text(quoted["cogs_amount"]),
                }
            )
        for product_id, required in demand.items():
            product = products[product_id]
            new_quantity = product["quantity"] - required
            cursor.execute(
                "UPDATE products SET stock_quantity_decimal=? WHERE id=?",
                (decimal_to_text(new_quantity), product_id),
            )
            if not _legacy_product_unchanged(cursor, product):
                connection.rollback()
                return False, "تم إيقاف الترحيل لأن السعر أو الرصيد الحالي تغير."
        response = {
            "sale_id": int(sale_id),
            "idempotent": False,
            "subtotal_decimal": decimal_to_text(subtotal),
            "discount_decimal": decimal_to_text(discount_value),
            "tax_decimal": decimal_to_text(tax),
            "total_decimal": decimal_to_text(total),
            "cogs_amount": decimal_to_text(cogs_total),
            "pre_tax_revenue": decimal_to_text(subtotal - discount_value),
            "gross_profit": decimal_to_text((subtotal - discount_value) - cogs_total),
            "lines": response_lines,
        }
        _insert_posting_key(cursor, key, SALE_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except sqlite3.IntegrityError:
        return _conflict_or_replay(connection, key, SALE_SCOPE, payload_hash)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def preview_customer_return(original_sale_id, lines, db_path, refund_method="نفس طريقة الدفع الأصلية"):
    """Quote a decimal customer return without posting stock or a refund document."""
    refused = _refuse_posting(db_path)
    if refused is not None:
        return refused
    if not lines:
        return False, "أضف صنفاً واحداً على الأقل لمرتجع العميل."
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = _decimal_state_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        sale, prepared, quote_error = _customer_return_quote(cursor, original_sale_id, lines)
        connection.rollback()
        if quote_error is not None:
            return False, quote_error
        returned_subtotal = sum((quoted["subtotal"] for quoted in prepared), Decimal("0"))
        returned_discount = sum((quoted["discount"] for quoted in prepared), Decimal("0"))
        returned_tax = sum((quoted["tax"] for quoted in prepared), Decimal("0"))
        total = quantize_currency(returned_subtotal + returned_tax - returned_discount)
        return True, {
            "original_sale_id": int(original_sale_id),
            "refund_method": _clean_text(refund_method) or sale["payment_method"],
            "subtotal_decimal": decimal_to_text(returned_subtotal),
            "discount_decimal": decimal_to_text(returned_discount),
            "tax_decimal": decimal_to_text(returned_tax),
            "total_decimal": decimal_to_text(total),
            "lines": [
                {
                    "original_sale_item_id": quoted["original"]["id"],
                    "quantity_decimal": decimal_to_text(quoted["quantity"]),
                    "remaining_quantity_decimal": decimal_to_text(quoted["remaining_after"]),
                    "base_quantity_decimal": decimal_to_text(quoted["base_quantity"]),
                    "subtotal_decimal": decimal_to_text(quoted["subtotal"]),
                    "discount_decimal": decimal_to_text(quoted["discount"]),
                    "tax_decimal": decimal_to_text(quoted["tax"]),
                    "line_total_decimal": decimal_to_text(quoted["line_total"]),
                    "cogs_amount": decimal_to_text(quoted["cogs_amount"]),
                }
                for quoted in prepared
            ],
        }
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def _customer_return_quote(cursor, original_sale_id, lines):
    cursor.execute(
        "SELECT id, discount_decimal, tax_amount_decimal, posting_key, payment_method FROM sales WHERE id=?",
        (original_sale_id,),
    )
    sale = cursor.fetchone()
    if sale is None or not sale["posting_key"] or sale["discount_decimal"] is None or sale["tax_amount_decimal"] is None:
        return None, None, "فاتورة البيع الكسري غير موجودة."
    cursor.execute(
        """
        SELECT id, product_id, quantity_decimal, conversion_factor_decimal, base_quantity_decimal,
               unit_price_decimal, base_unit_cost, cogs_amount, discount_amount_decimal, tax_amount_decimal
        FROM phase4_sale_lines
        WHERE sale_id=?
        ORDER BY id
        """,
        (original_sale_id,),
    )
    original_lines = cursor.fetchall()
    if not original_lines or any(row["cogs_amount"] is None for row in original_lines):
        return None, None, "فاتورة البيع لا تحتوي على لقطة تكلفة تاريخية."
    original_map = {row["id"]: row for row in original_lines}
    prepared = []
    seen = set()
    for line in lines:
        item_id = _request_line_id(line)
        if item_id in seen:
            return None, None, "لا يمكن تكرار نفس الصنف في مرتجع العميل."
        seen.add(item_id)
        if item_id not in original_map:
            return None, None, "الصنف غير موجود في الفاتورة الأصلية."
        original = original_map[item_id]
        try:
            quantity_value = accept_quantity(line["quantity"])
        except DecimalInputError:
            return None, None, "كمية المرتجع غير صالحة."
        if quantity_value <= 0:
            return None, None, "كمية المرتجع يجب أن تكون أكبر من صفر."
        sold_quantity = parse_money(original["quantity_decimal"])
        returned_quantity = _returned_quantity(cursor, item_id)
        remaining = sold_quantity - returned_quantity
        if quantity_value > remaining:
            return None, None, "كمية المرتجع أكبر من الكمية المتبقية."
        factor = parse_money(original["conversion_factor_decimal"])
        base_quantity = quantity_value * factor
        original_cost = parse_money(original["base_unit_cost"])
        ratio = quantity_value / sold_quantity
        exhausts = quantity_value == remaining
        discount_share = remaining_currency_share(original["discount_amount_decimal"], _returned_amount(cursor, item_id, "discount_amount_decimal"), ratio, exhausts)
        tax_share = remaining_currency_share(original["tax_amount_decimal"], _returned_amount(cursor, item_id, "tax_amount_decimal"), ratio, exhausts)
        subtotal = quantity_value * parse_money(original["unit_price_decimal"])
        prepared.append(
            {
                "original": original,
                "quantity": quantity_value,
                "remaining_after": remaining - quantity_value,
                "factor": factor,
                "base_quantity": base_quantity,
                "original_cost": original_cost,
                "cogs_amount": base_quantity * original_cost,
                "subtotal": subtotal,
                "discount": discount_share,
                "tax": tax_share,
                "line_total": quantize_currency(subtotal + tax_share - discount_share),
            }
        )
    return sale, prepared, None


def post_customer_return(original_sale_id, lines, posting_key, db_path, refund_method="نفس طريقة الدفع الأصلية", reason=None, session_id=None):
    """Restore returned base quantity and reverse the original COGS snapshot."""
    refused = _refuse_posting(db_path)
    if refused is not None:
        return refused
    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    if session_id is None:
        return False, "لا توجد جلسة كاشير مفتوحة"
    if not lines:
        return False, "أضف صنفاً واحداً على الأقل لمرتجع العميل."
    from core.db import get_connection, _get_open_session_or_error, _now_str

    payload_hash = None
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = _decimal_state_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        session, session_error = _get_open_session_or_error(cursor, session_id)
        if session_error:
            connection.rollback()
            return False, session_error
        if not _phase4_ready(cursor):
            connection.rollback()
            return False, "ترحيل مرتجع العميل غير متاح في قاعدة البيانات هذه."
        request_payload = {
            "lines": [
                {"sale_line_id": _request_line_id(line), "quantity": _clean_text(line["quantity"])}
                for line in lines
            ],
            "operation": CUSTOMER_RETURN_SCOPE,
            "original_sale_id": int(original_sale_id),
            "refund_method": _clean_text(refund_method) or "",
            "session_id": int(session_id),
        }
        payload_hash = _payload_hash(request_payload)
        replay = _idempotent_replay(cursor, key, CUSTOMER_RETURN_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        sale, prepared, quote_error = _customer_return_quote(cursor, original_sale_id, lines)
        if quote_error is not None:
            connection.rollback()
            return False, quote_error
        response_lines = []
        for quoted in prepared:
            product, error = _load_sellable_product(cursor, quoted["original"]["product_id"])
            if error is not None:
                connection.rollback()
                return False, error
            new_average = customer_return_average(
                product["quantity"],
                None if product["quantity"] == 0 else product["average_cost"],
                quoted["base_quantity"],
                quoted["original_cost"],
            )
            stored_average = average_cost_to_storage(new_average)
            new_quantity = product["quantity"] + quoted["base_quantity"]
            cursor.execute(
                "UPDATE products SET stock_quantity_decimal=?, average_cost=? WHERE id=?",
                (decimal_to_text(new_quantity), stored_average, quoted["original"]["product_id"]),
            )
            if not _legacy_product_unchanged(cursor, product):
                connection.rollback()
                return False, "تم إيقاف الترحيل لأن السعر أو الرصيد الحالي تغير."
            quoted["average_cost"] = stored_average
            quoted["stock_quantity_decimal"] = decimal_to_text(new_quantity)
        refund_method_text = _clean_text(refund_method) or ""
        if refund_method_text in {"", "نفس طريقة الدفع الأصلية"}:
            refund_method_text = sale["payment_method"] or ""
        returned_subtotal = sum((quoted["subtotal"] for quoted in prepared), Decimal("0"))
        returned_discount = sum((quoted["discount"] for quoted in prepared), Decimal("0"))
        returned_tax = sum((quoted["tax"] for quoted in prepared), Decimal("0"))
        returned_cogs = sum((quoted["cogs_amount"] for quoted in prepared), Decimal("0"))
        total = quantize_currency(returned_subtotal + returned_tax - returned_discount)
        cursor.execute(
            """
            INSERT INTO phase4_customer_returns (
                original_sale_id, session_id, return_date, total_amount, refund_method, reason, notes, posting_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (original_sale_id, int(session["id"]), _now_str(), decimal_to_text(total), refund_method_text, _clean_text(reason), key, _now_str()),
        )
        return_id = cursor.lastrowid
        for quoted in prepared:
            original = quoted["original"]
            cursor.execute(
                """
                INSERT INTO phase4_customer_return_lines (
                    return_id, phase4_sale_line_id, product_id, quantity_decimal, conversion_factor_decimal,
                    base_quantity_decimal, unit_price_decimal, subtotal_decimal, tax_amount_decimal,
                    discount_amount_decimal, line_total_decimal, cost_snapshot, cogs_amount
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    return_id,
                    original["id"],
                    original["product_id"],
                    decimal_to_text(quoted["quantity"]),
                    decimal_to_text(quoted["factor"]),
                    decimal_to_text(quoted["base_quantity"]),
                    original["unit_price_decimal"],
                    decimal_to_text(quoted["subtotal"]),
                    decimal_to_text(quoted["tax"]),
                    decimal_to_text(quoted["discount"]),
                    decimal_to_text(quoted["line_total"]),
                    average_cost_to_storage(quoted["original_cost"]),
                    decimal_to_text(quoted["cogs_amount"]),
                ),
            )
            response_lines.append(
                {
                    "sale_line_id": original["id"],
                    "original_sale_item_id": original["id"],
                    "product_id": original["product_id"],
                    "quantity_decimal": decimal_to_text(quoted["quantity"]),
                    "base_quantity_decimal": decimal_to_text(quoted["base_quantity"]),
                    "cogs_amount": decimal_to_text(quoted["cogs_amount"]),
                    "subtotal_decimal": decimal_to_text(quoted["subtotal"]),
                    "discount_decimal": decimal_to_text(quoted["discount"]),
                    "tax_decimal": decimal_to_text(quoted["tax"]),
                    "line_total_decimal": decimal_to_text(quoted["line_total"]),
                    "average_cost": quoted["average_cost"],
                    "stock_quantity_decimal": quoted["stock_quantity_decimal"],
                }
            )
        response = {
            "return_id": int(return_id),
            "idempotent": False,
            "total_decimal": decimal_to_text(total),
            "returned_revenue": decimal_to_text(returned_subtotal - returned_discount),
            "reversed_cogs": decimal_to_text(returned_cogs),
            "lines": response_lines,
        }
        _insert_posting_key(cursor, key, CUSTOMER_RETURN_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except sqlite3.IntegrityError:
        return _conflict_or_replay(connection, key, CUSTOMER_RETURN_SCOPE, payload_hash)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def post_purchase_return(purchase_order_item_id, quantity, posting_key, db_path):
    """Remove returned purchases at the current average and record the price variance."""
    refused = _refuse_posting(db_path)
    if refused is not None:
        return refused
    key = _clean_key(posting_key)
    if key is None:
        return False, "مفتاح الترحيل مطلوب."
    from core.db import get_connection, _now_str

    payload_hash = None
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        blocked = _decimal_state_block(cursor)
        if blocked is not None:
            connection.rollback()
            return False, blocked
        if not _phase4_ready(cursor):
            connection.rollback()
            return False, "ترحيل مرتجع الشراء غير متاح في قاعدة البيانات هذه."
        request_payload = {
            "operation": PURCHASE_RETURN_SCOPE,
            "purchase_order_item_id": int(purchase_order_item_id),
            "quantity": _clean_text(quantity),
        }
        payload_hash = _payload_hash(request_payload)
        replay = _idempotent_replay(cursor, key, PURCHASE_RETURN_SCOPE, payload_hash)
        if replay is not None:
            connection.rollback()
            return replay
        cursor.execute(
            """
            SELECT poi.id, poi.po_id, poi.product_id, poi.quantity_decimal, poi.conversion_factor_decimal,
                   poi.base_quantity_decimal, poi.purchase_unit_cost_decimal, po.status
            FROM purchase_order_items poi
            JOIN purchase_orders po ON po.id = poi.po_id
            WHERE poi.id=?
            """,
            (purchase_order_item_id,),
        )
        item = cursor.fetchone()
        if item is None or item["status"] != "تم الاستلام" or item["base_quantity_decimal"] is None:
            connection.rollback()
            return False, "سطر الاستلام الأصلي غير متاح للمرتجع."
        try:
            product, error = _load_sellable_product(cursor, item["product_id"])
            if error is not None:
                connection.rollback()
                return False, error
            quoted = quote_purchase_return(
                quantity,
                item["conversion_factor_decimal"],
                item["purchase_unit_cost_decimal"],
                decimal_to_text(product["average_cost"]),
            )
        except DecimalInputError:
            connection.rollback()
            return False, "كمية مرتجع الشراء أو تكلفته غير صالحة."
        returned_base = _returned_purchase_base(cursor, item["id"])
        remaining_base = parse_money(item["base_quantity_decimal"]) - returned_base
        if quoted["base_quantity"] > remaining_base:
            connection.rollback()
            return False, "كمية المرتجع أكبر من الكمية المتبقية في الاستلام."
        if quoted["base_quantity"] > product["quantity"]:
            connection.rollback()
            return False, "كمية المرتجع أكبر من المخزون العشري المتاح."
        new_quantity = product["quantity"] - quoted["base_quantity"]
        stored_average = average_cost_to_storage(product["average_cost"])
        cursor.execute(
            "UPDATE products SET stock_quantity_decimal=? WHERE id=?",
            (decimal_to_text(new_quantity), item["product_id"]),
        )
        if not _legacy_product_unchanged(cursor, product):
            connection.rollback()
            return False, "تم إيقاف الترحيل لأن السعر أو الرصيد الحالي تغير."
        cursor.execute("SELECT average_cost FROM products WHERE id=?", (item["product_id"],))
        if cursor.fetchone()["average_cost"] != stored_average:
            connection.rollback()
            return False, "تم إيقاف المرتجع لأن متوسط التكلفة تغيّر."
        cursor.execute(
            """
            INSERT INTO purchase_returns (
                purchase_order_id, purchase_order_item_id, product_id, quantity_decimal, base_quantity_decimal,
                conversion_factor_decimal, original_unit_cost, average_cost_snapshot, refund_amount,
                variance_amount, user_id, created_at, posting_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                item["po_id"],
                item["id"],
                item["product_id"],
                decimal_to_text(quoted["quantity"]),
                decimal_to_text(quoted["base_quantity"]),
                decimal_to_text(quoted["conversion_factor"]),
                item["purchase_unit_cost_decimal"],
                stored_average,
                decimal_to_text(quoted["refund_amount"]),
                decimal_to_text(quoted["variance_amount"]),
                _now_str(),
                key,
            ),
        )
        response = {
            "purchase_return_id": int(cursor.lastrowid),
            "idempotent": False,
            "product_id": item["product_id"],
            "quantity_decimal": decimal_to_text(quoted["quantity"]),
            "conversion_factor_decimal": decimal_to_text(quoted["conversion_factor"]),
            "base_quantity_decimal": decimal_to_text(quoted["base_quantity"]),
            "refund_amount": decimal_to_text(quoted["refund_amount"]),
            "carrying_value": decimal_to_text(quoted["carrying_value"]),
            "variance_amount": decimal_to_text(quoted["variance_amount"]),
            "average_cost": stored_average,
            "stock_quantity_decimal": decimal_to_text(new_quantity),
        }
        _insert_posting_key(cursor, key, PURCHASE_RETURN_SCOPE, payload_hash, response, _now_str())
        connection.commit()
        return True, response
    except sqlite3.IntegrityError:
        return _conflict_or_replay(connection, key, PURCHASE_RETURN_SCOPE, payload_hash)
    except Exception:
        connection.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.close()


def decimal_financial_report(db_path):
    """Read decimal COGS and variance. Production is refused before the file is opened."""
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        if not _table_exists(cursor, "phase4_customer_returns"):
            return False, "تقرير التكلفة العشري غير متاح في قاعدة البيانات هذه."
        cursor.execute("SELECT id, discount_decimal, tax_amount_decimal, posting_key FROM sales")
        valued_subtotal = Decimal("0")
        valued_discount = Decimal("0")
        valued_tax = Decimal("0")
        valued_cogs = Decimal("0")
        unvalued_subtotal = Decimal("0")
        unvalued_count = 0
        for sale in cursor.fetchall():
            cursor.execute(
                """
                SELECT quantity_decimal, unit_price_decimal, cogs_amount
                FROM phase4_sale_lines
                WHERE sale_id=?
                """,
                (sale["id"],),
            )
            decimal_lines = cursor.fetchall()
            if decimal_lines and sale["posting_key"] and sale["discount_decimal"] is not None and all(item["cogs_amount"] is not None for item in decimal_lines):
                for item in decimal_lines:
                    valued_subtotal += parse_money(item["quantity_decimal"]) * parse_money(item["unit_price_decimal"])
                    valued_cogs += parse_money(item["cogs_amount"])
                valued_discount += parse_money(sale["discount_decimal"])
                valued_tax += parse_money(sale["tax_amount_decimal"])
                continue
            cursor.execute("SELECT subtotal FROM sale_items WHERE sale_id=?", (sale["id"],))
            legacy_lines = cursor.fetchall()
            if not legacy_lines:
                continue
            unvalued_count += 1
            for item in legacy_lines:
                unvalued_subtotal += _stored_amount(item["subtotal"])
        cursor.execute(
            "SELECT subtotal_decimal, tax_amount_decimal, discount_amount_decimal, cogs_amount FROM phase4_customer_return_lines"
        )
        returned_subtotal = Decimal("0")
        returned_discount = Decimal("0")
        returned_tax = Decimal("0")
        reversed_cogs = Decimal("0")
        for row in cursor.fetchall():
            returned_subtotal += parse_money(row["subtotal_decimal"])
            returned_discount += parse_money(row["discount_amount_decimal"])
            returned_tax += parse_money(row["tax_amount_decimal"])
            reversed_cogs += parse_money(row["cogs_amount"])
        cursor.execute("SELECT variance_amount FROM purchase_returns WHERE variance_amount IS NOT NULL")
        variance = sum((parse_money(row["variance_amount"]) for row in cursor.fetchall()), Decimal("0"))
        cursor.execute(
            """
            SELECT stock_quantity, stock_quantity_decimal, average_cost
            FROM products
            """
        )
        inventory_value = Decimal("0")
        unvalued_products = 0
        for product in cursor.fetchall():
            if product["stock_quantity_decimal"] is None or product["average_cost"] is None:
                if product["stock_quantity"] not in (0, None):
                    unvalued_products += 1
                continue
            inventory_value += parse_money(product["stock_quantity_decimal"]) * parse_money(product["average_cost"])
        pre_tax_revenue = valued_subtotal - valued_discount
        returned_revenue = returned_subtotal - returned_discount
        net_revenue = pre_tax_revenue - returned_revenue
        net_cogs = valued_cogs - reversed_cogs
        return True, {
            "posting_enabled": _posting_enabled(),
            "pre_tax_revenue": decimal_to_text(pre_tax_revenue),
            "discounts": decimal_to_text(valued_discount),
            "historical_cogs": decimal_to_text(valued_cogs),
            "returned_revenue": decimal_to_text(returned_revenue),
            "reversed_cogs": decimal_to_text(reversed_cogs),
            "gross_profit": decimal_to_text(net_revenue - net_cogs),
            "tax_collected": decimal_to_text(valued_tax - returned_tax),
            "inventory_value": decimal_to_text(inventory_value),
            "inventory_value_currency": decimal_to_text(quantize_currency(inventory_value)),
            "purchase_return_variance": decimal_to_text(variance),
            "unvalued_sales_count": unvalued_count,
            "unvalued_sales_subtotal": decimal_to_text(unvalued_subtotal),
            "unvalued_stock_products": unvalued_products,
        }
    finally:
        connection.close()


def _prepare_sale_line(cursor, line):
    cursor.execute(
        """
        SELECT pu.id, pu.product_id, pu.selling_price, pu.conversion_factor_decimal, u.name AS unit_name
        FROM product_units pu
        JOIN units u ON u.id = pu.unit_id
        WHERE pu.id=? AND pu.product_id=? AND pu.is_active=1
        """,
        (line["product_unit_id"], line["product_id"]),
    )
    unit = cursor.fetchone()
    if unit is None:
        return None, "وحدة البيع لا تتبع هذا المنتج."
    if unit["conversion_factor_decimal"] in (None, ""):
        return None, "معامل التحويل العشري المعتمد مطلوب قبل البيع الكسري."
    if unit["selling_price"] is None:
        return None, "سعر الوحدة المعتمد مطلوب قبل البيع الكسري."
    try:
        configured_price = quantize_currency(Decimal(str(unit["selling_price"])))
        submitted_price = accept_currency(line["unit_price"])
        if submitted_price != configured_price:
            return None, "سعر الوحدة لا يطابق السعر المعتمد."
        factor = confirmed_purchase_conversion(line["conversion_factor"], unit["conversion_factor_decimal"])
        product_average = cursor.execute("SELECT average_cost FROM products WHERE id=?", (line["product_id"],)).fetchone()
        if product_average is None or product_average["average_cost"] is None:
            return None, "متوسط التكلفة المتحقق منه مطلوب قبل البيع الكسري."
        quoted = quote_sale_line(line["quantity"], decimal_to_text(factor), decimal_to_text(configured_price), product_average["average_cost"])
    except (DecimalInputError, KeyError):
        return None, "كمية البيع أو سعره أو معامل تحويله غير صالح."
    quoted["product_id"] = int(line["product_id"])
    quoted["product_unit_id"] = int(line["product_unit_id"])
    quoted["unit_name"] = unit["unit_name"]
    return quoted, None


def _product_origin(cursor, product_id):
    if not _column_exists(cursor, "products", "inventory_origin"):
        return "LEGACY"
    cursor.execute("SELECT inventory_origin FROM products WHERE id=?", (product_id,))
    row = cursor.fetchone()
    if row is None or row["inventory_origin"] in (None, ""):
        return "LEGACY"
    return row["inventory_origin"]


def _load_sellable_product(cursor, product_id):
    cursor.execute(
        """
        SELECT id, base_unit_id, stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price
        FROM products
        WHERE id=?
        """,
        (product_id,),
    )
    product = cursor.fetchone()
    if product is None:
        return None, "المنتج غير موجود."
    if product["base_unit_id"] is None:
        return None, "الوحدة الأساسية المعتمدة مطلوبة قبل البيع الكسري."
    origin = _product_origin(cursor, product_id)
    if origin == "BLOCKED":
        return None, "هذا المنتج مستبعد من البيع."
    if origin != "POST_CUTOVER":
        cursor.execute(
            """
            SELECT 1 FROM opening_balances
            WHERE product_id=? AND base_unit_id=? AND preparation_status='POSTED'
            LIMIT 1
            """,
            (product_id, product["base_unit_id"]),
        )
        if cursor.fetchone() is None:
            return None, "يلزم رصيد افتتاحي متحقق قبل البيع الكسري."
    if product["stock_quantity_decimal"] is None or product["average_cost"] is None:
        return None, "لا يتم استخدام الرصيد القديم عندما لا يوجد مخزون عشري متحقق."
    quantity = parse_money(product["stock_quantity_decimal"])
    average = parse_money(product["average_cost"])
    if quantity < 0 or average < 0:
        return None, "المخزون العشري أو متوسط التكلفة غير صالح."
    return {
        "id": product["id"],
        "quantity": quantity,
        "average_cost": average,
        "stock_quantity": product["stock_quantity"],
        "cost_price": product["cost_price"],
        "selling_price": product["selling_price"],
    }, None


def _returned_quantity(cursor, sale_line_id):
    cursor.execute(
        "SELECT quantity_decimal FROM phase4_customer_return_lines WHERE phase4_sale_line_id=?",
        (sale_line_id,),
    )
    return sum((parse_money(row["quantity_decimal"]) for row in cursor.fetchall()), Decimal("0"))


def _returned_amount(cursor, sale_line_id, column_name):
    if column_name not in {"discount_amount_decimal", "tax_amount_decimal"}:
        raise DecimalInputError("unknown return amount")
    cursor.execute(
        f"SELECT {column_name} FROM phase4_customer_return_lines WHERE phase4_sale_line_id=?",
        (sale_line_id,),
    )
    return sum((parse_money(row[column_name]) for row in cursor.fetchall()), Decimal("0"))


def _returned_purchase_base(cursor, purchase_order_item_id):
    cursor.execute(
        "SELECT base_quantity_decimal FROM purchase_returns WHERE purchase_order_item_id=? AND base_quantity_decimal IS NOT NULL",
        (purchase_order_item_id,),
    )
    return sum((parse_money(row["base_quantity_decimal"]) for row in cursor.fetchall()), Decimal("0"))


def _legacy_product_unchanged(cursor, product):
    cursor.execute("SELECT stock_quantity, cost_price, selling_price FROM products WHERE id=?", (product["id"],))
    after = cursor.fetchone()
    return (
        after["stock_quantity"] == product["stock_quantity"]
        and after["cost_price"] == product["cost_price"]
        and after["selling_price"] == product["selling_price"]
    )


def _refuse_posting(db_path):
    if is_production_database(db_path):
        return False, "تم رفض قاعدة بيانات الإنتاج."
    if not _posting_enabled():
        return False, "البيع الكسري غير مفعّل طالما أن تحديثات المخزون القديمة ما زالت فعّالة."
    return None


def _posting_enabled():
    return decimal_cutover_enabled()


def _decimal_state_block(cursor):
    from core.cutover import decimal_operation_block

    if not _posting_enabled():
        return "البيع الكسري غير مفعّل طالما أن تحديثات المخزون القديمة ما زالت فعّالة."
    return decimal_operation_block(cursor)


def _request_line_id(line):
    if line.get("sale_line_id") is not None:
        return int(line["sale_line_id"])
    return int(line["original_sale_item_id"])


def _conflict_or_replay(connection, key, scope, payload_hash):
    """After a unique-key collision, return the original result when the payload matches."""
    connection.rollback()
    if payload_hash is None:
        return posting_conflict("مفتاح الترحيل مستخدم ببيانات مختلفة.")
    try:
        replay = _idempotent_replay(connection.cursor(), key, scope, payload_hash)
    except Exception:
        return posting_conflict("مفتاح الترحيل مستخدم ببيانات مختلفة.")
    if replay is not None:
        return replay
    return posting_conflict("مفتاح الترحيل مستخدم ببيانات مختلفة.")


def _phase4_ready(cursor):
    required = (
        ("sales", "posting_key"),
        ("sales", "discount_decimal"),
        ("sales", "tax_amount_decimal"),
        ("phase4_sale_lines", "quantity_decimal"),
        ("phase4_sale_lines", "conversion_factor_decimal"),
        ("phase4_sale_lines", "base_quantity_decimal"),
        ("phase4_sale_lines", "unit_price_decimal"),
        ("phase4_sale_lines", "discount_amount_decimal"),
        ("phase4_sale_lines", "tax_amount_decimal"),
        ("phase4_sale_lines", "base_unit_cost"),
        ("phase4_sale_lines", "cogs_amount"),
        ("phase4_customer_returns", "session_id"),
        ("phase4_customer_return_lines", "phase4_sale_line_id"),
        ("purchase_returns", "conversion_factor_decimal"),
        ("products", "stock_quantity_decimal"),
        ("products", "average_cost"),
        ("products", "base_unit_id"),
    )
    return _table_exists(cursor, "phase4_customer_returns") and _table_exists(cursor, "phase4_customer_return_lines") and all(
        _column_exists(cursor, table_name, column_name) for table_name, column_name in required
    )


def _phase4_lines_available(cursor):
    return _column_exists(cursor, "phase4_sale_lines", "quantity_decimal")


def decimal_invoice_lines(cursor, sale_id):
    """Return decimal sale lines for display. Legacy integer lines are not included."""
    if not _phase4_lines_available(cursor):
        return []
    cursor.execute(
        """
        SELECT l.id, l.sale_id, l.product_id, l.product_unit_id, l.unit_name,
               l.quantity_decimal, l.conversion_factor_decimal, l.base_quantity_decimal,
               l.unit_price_decimal, l.subtotal_decimal, l.discount_amount_decimal,
               l.tax_amount_decimal, l.cogs_amount, p.name AS product_name, p.sku
        FROM phase4_sale_lines l
        JOIN products p ON p.id = l.product_id
        WHERE l.sale_id=?
        ORDER BY l.id
        """,
        (sale_id,),
    )
    lines = []
    for row in cursor.fetchall():
        sold = parse_money(row["quantity_decimal"])
        returned = _returned_quantity(cursor, row["id"])
        available = sold - returned
        if available < 0:
            available = Decimal("0")
        lines.append(
            {
                "id": row["id"],
                "sale_id": row["sale_id"],
                "product_id": row["product_id"],
                "product_unit_id": row["product_unit_id"],
                "unit_name": row["unit_name"],
                "quantity": None,
                "quantity_label": row["quantity_decimal"],
                "quantity_decimal": row["quantity_decimal"],
                "conversion_factor_decimal": row["conversion_factor_decimal"],
                "base_quantity_decimal": row["base_quantity_decimal"],
                "unit_price": row["unit_price_decimal"],
                "subtotal": row["subtotal_decimal"],
                "discount_amount_decimal": row["discount_amount_decimal"],
                "tax_amount_decimal": row["tax_amount_decimal"],
                "cogs_amount": row["cogs_amount"],
                "product_name": row["product_name"],
                "sku": row["sku"],
                "line_source": "decimal",
                "valued": row["cogs_amount"] is not None,
                "returned_quantity": decimal_to_text(returned),
                "available_return_quantity": decimal_to_text(available),
            }
        )
    return lines


def decimal_returned_cash(cursor, sale_id):
    if not _column_exists(cursor, "phase4_customer_returns", "total_amount"):
        return Decimal("0.00")
    cursor.execute("SELECT total_amount FROM phase4_customer_returns WHERE original_sale_id=?", (sale_id,))
    return quantize_currency(sum((parse_money(row["total_amount"]) for row in cursor.fetchall()), Decimal("0")))


def decimal_refund_rows(cursor, session_id=None, date_prefix=None):
    """Refund documents for the cashier drawer. Sales stay on the sales header."""
    if not _column_exists(cursor, "phase4_customer_returns", "session_id"):
        return []
    filters = []
    parameters = []
    if session_id is not None:
        filters.append("session_id=?")
        parameters.append(session_id)
    if date_prefix is not None:
        filters.append("return_date LIKE ?")
        parameters.append(f"{date_prefix}%")
    where = f" WHERE {' AND '.join(filters)}" if filters else ""
    cursor.execute(f"SELECT id, total_amount, refund_method FROM phase4_customer_returns{where}", parameters)
    return [dict(row) for row in cursor.fetchall()]


def decimal_export_rows(cursor):
    if not _column_exists(cursor, "phase4_customer_returns", "id"):
        return []
    cursor.execute(
        """
        SELECT r.id AS document_id,
               r.original_sale_id,
               r.session_id,
               r.return_date AS transaction_date,
               COALESCE(c.name, 'عميل عام (نقدي)') AS subject_name,
               r.total_amount AS amount,
               r.refund_method AS payment_method,
               r.reason AS category,
               r.notes AS notes
        FROM phase4_customer_returns r
        JOIN sales s ON s.id = r.original_sale_id
        LEFT JOIN customers c ON c.id = s.customer_id
        ORDER BY r.return_date DESC, r.id DESC
        """
    )
    rows = []
    for row in cursor.fetchall():
        item = dict(row)
        item["transaction_type"] = "Return"
        rows.append(item)
    return rows


def decimal_product_base_quantities(cursor):
    """Net sold base quantity for decimal lines. Legacy selling-unit counts stay separate."""
    if not _phase4_lines_available(cursor):
        return []
    sold = {}
    cursor.execute(
        """
        SELECT p.name AS name, l.base_quantity_decimal AS quantity
        FROM phase4_sale_lines l
        JOIN products p ON p.id = l.product_id
        """
    )
    for row in cursor.fetchall():
        sold[row["name"]] = sold.get(row["name"], Decimal("0")) + parse_money(row["quantity"])
    if _column_exists(cursor, "phase4_customer_return_lines", "base_quantity_decimal"):
        cursor.execute(
            """
            SELECT p.name AS name, rl.base_quantity_decimal AS quantity
            FROM phase4_customer_return_lines rl
            JOIN products p ON p.id = rl.product_id
            """
        )
        for row in cursor.fetchall():
            sold[row["name"]] = sold.get(row["name"], Decimal("0")) - parse_money(row["quantity"])
    return [(name, quantity) for name, quantity in sorted(sold.items()) if quantity > 0]


def unified_financial_overview(db_path, bounds=None):
    """Valued profit uses decimal snapshots. Legacy sales stay visible and unvalued.

    Production is not opened here. A database without the decimal line table
    returns None so the existing overview query remains in place.
    """
    if is_production_database(db_path):
        return None
    from core.db import get_connection, period_sql, round_amount

    sale_where, sale_params = period_sql("sale_date", bounds)
    return_where, return_params = period_sql("r.return_date", bounds)
    legacy_return_where, legacy_return_params = period_sql("return_date", bounds)
    expense_where, expense_params = period_sql("expense_date", bounds)
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        if not _phase4_lines_available(cursor):
            return None
        cursor.execute(f"SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE {expense_where}", expense_params)
        expenses_total = _stored_amount(cursor.fetchone()[0])
        cursor.execute(f"SELECT id, posting_key, discount_decimal, tax_amount_decimal FROM sales WHERE {sale_where}", sale_params)
        valued_subtotal = Decimal("0")
        valued_discount = Decimal("0")
        valued_tax = Decimal("0")
        valued_cogs = Decimal("0")
        unvalued_count = 0
        unvalued_subtotal = Decimal("0")
        for sale in cursor.fetchall():
            cursor.execute(
                "SELECT quantity_decimal, unit_price_decimal, subtotal_decimal, cogs_amount FROM phase4_sale_lines WHERE sale_id=?",
                (sale["id"],),
            )
            decimal_lines = cursor.fetchall()
            if decimal_lines:
                complete = bool(sale["posting_key"]) and sale["discount_decimal"] is not None and all(line["cogs_amount"] is not None for line in decimal_lines)
                if complete:
                    for line in decimal_lines:
                        valued_subtotal += parse_money(line["quantity_decimal"]) * parse_money(line["unit_price_decimal"])
                        valued_cogs += parse_money(line["cogs_amount"])
                    valued_discount += parse_money(sale["discount_decimal"])
                    valued_tax += parse_money(sale["tax_amount_decimal"])
                else:
                    unvalued_count += 1
                    for line in decimal_lines:
                        unvalued_subtotal += parse_money(line["subtotal_decimal"])
                continue
            cursor.execute("SELECT subtotal FROM sale_items WHERE sale_id=?", (sale["id"],))
            legacy_lines = cursor.fetchall()
            if not legacy_lines:
                continue
            unvalued_count += 1
            for line in legacy_lines:
                unvalued_subtotal += _stored_amount(line["subtotal"])
        returned_revenue = Decimal("0")
        returned_cogs = Decimal("0")
        returned_tax = Decimal("0")
        if _column_exists(cursor, "phase4_customer_return_lines", "cogs_amount"):
            cursor.execute(
                f"""
                SELECT rl.subtotal_decimal, rl.discount_amount_decimal, rl.tax_amount_decimal, rl.cogs_amount
                FROM phase4_customer_return_lines rl
                JOIN phase4_customer_returns r ON r.id = rl.return_id
                WHERE {return_where}
                """,
                return_params,
            )
            for row in cursor.fetchall():
                returned_revenue += parse_money(row["subtotal_decimal"]) - parse_money(row["discount_amount_decimal"])
                returned_cogs += parse_money(row["cogs_amount"])
                returned_tax += parse_money(row["tax_amount_decimal"])
        cursor.execute(f"SELECT COALESCE(SUM(total_amount), 0) FROM sale_returns WHERE {legacy_return_where}", legacy_return_params)
        legacy_returns = _stored_amount(cursor.fetchone()[0])
        pre_tax = quantize_currency(valued_subtotal - valued_discount)
        returned_revenue = quantize_currency(returned_revenue)
        net_revenue = quantize_currency(pre_tax - returned_revenue)
        net_cogs = quantize_currency(valued_cogs - returned_cogs)
        profit = quantize_currency(net_revenue - net_cogs)
        tax_collected = quantize_currency(valued_tax - returned_tax)
        operating = quantize_currency(profit - expenses_total)
        margin = quantize_currency((profit / net_revenue * Decimal("100")) if net_revenue > 0 else Decimal("0"))
        cursor.execute("SELECT variance_amount FROM purchase_returns WHERE variance_amount IS NOT NULL")
        variance = sum((parse_money(row["variance_amount"]) for row in cursor.fetchall()), Decimal("0"))
        from core.phase5_operations import _decimal_inventory_totals

        inventory_value, _low_stock, unvalued_products = _decimal_inventory_totals(cursor)
        return {
            "gross_sales": round_amount(pre_tax),
            "returns_total": round_amount(returned_revenue),
            "net_sales": round_amount(net_revenue),
            "gross_cogs": round_amount(valued_cogs),
            "returned_cogs": round_amount(returned_cogs),
            "net_cogs": round_amount(net_cogs),
            "gross_profit_after_returns": round_amount(profit),
            "expenses_total": round_amount(expenses_total),
            "operating_result": round_amount(operating),
            "profit_margin": round_amount(margin),
            "unvalued_sales_count": unvalued_count,
            "unvalued_sales_subtotal": round_amount(unvalued_subtotal),
            "legacy_returns_total": round_amount(legacy_returns),
            "tax_collected": round_amount(tax_collected),
            "valuation": "snapshot",
            "purchase_return_variance": round_amount(variance),
            "inventory_value": inventory_value,
            "unvalued_stock_products": unvalued_products,
        }
    finally:
        connection.close()


def _add_column(cursor, table_name, column_name, column_type):
    if _table_exists(cursor, table_name) and not _column_exists(cursor, table_name, column_name):
        cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")


def _table_exists(cursor, table_name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    return cursor.fetchone() is not None


def _column_exists(cursor, table_name, column_name):
    if not _table_exists(cursor, table_name):
        return False
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


def _clean_key(value):
    text = str(value or "").strip()
    return text or None


def _clean_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_money(value):
    if isinstance(value, Decimal):
        return value
    return decimal_from_storage(value)


def _stored_amount(value):
    """Read a legacy REAL currency amount for the unvalued bucket only."""
    if value is None:
        return Decimal("0")
    if isinstance(value, float):
        return Decimal(format(value, ".2f"))
    return parse_money(value)
