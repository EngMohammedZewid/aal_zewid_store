"""Manager drafts for inventory configuration. Drafts are not decimal stock.

Migration 26 adds revision tables only. It does not fill quantities, costs,
``stock_quantity_decimal``, or ``average_cost``. Approval records a person's
decision and then waits for a fresh count at cutover. It does not post an
opening balance and it does not change the live base unit.

Production ``store.db`` is refused before a migration connection is opened.
``init_db`` skips this migration when the path is that file.
"""

from decimal import Decimal

from core.decimals import (
    DecimalInputError,
    accept_average_cost,
    accept_currency,
    accept_quantity,
    decimal_to_text,
)
from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused

PHASE8_VERSION = 26
PHASE8_DESCRIPTION = (
    "Inventory configuration drafts. No stock, average cost, opening balance, or invoice values were filled."
)
DRAFT = "DRAFT"
REVIEWED = "REVIEWED"
APPROVED = "APPROVED"
REVALIDATION = "CUTOVER_REVALIDATION_REQUIRED"
STATUSES = (DRAFT, REVIEWED, APPROVED, REVALIDATION)


def apply_phase8(cursor):
    """Add configuration tables. Existing products and documents are not updated."""
    from core.db import _table_exists

    if not _table_exists(cursor, "products"):
        return
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS inventory_configuration_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL REFERENCES products(id),
            revision_number INTEGER NOT NULL,
            status TEXT NOT NULL,
            is_current INTEGER NOT NULL DEFAULT 1,
            supersedes_revision_id INTEGER REFERENCES inventory_configuration_revisions(id),
            base_unit_id INTEGER REFERENCES units(id),
            physical_count_quantity TEXT,
            physical_count_unit_id INTEGER REFERENCES units(id),
            opening_cost TEXT,
            zero_count_authorized INTEGER NOT NULL DEFAULT 0,
            zero_cost_authorized INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            prepared_by TEXT,
            reviewed_by TEXT,
            approved_by TEXT,
            legacy_stock_snapshot INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            reviewed_at TEXT,
            approved_at TEXT,
            revalidation_marked_at TEXT,
            UNIQUE(product_id, revision_number)
        )
        """
    )
    cursor.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_inventory_configuration_current
        ON inventory_configuration_revisions(product_id)
        WHERE is_current = 1
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS inventory_configuration_unit_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            revision_id INTEGER NOT NULL REFERENCES inventory_configuration_revisions(id) ON DELETE CASCADE,
            product_unit_id INTEGER NOT NULL REFERENCES product_units(id),
            conversion_factor TEXT,
            selling_price TEXT NOT NULL,
            is_purchase_unit INTEGER NOT NULL DEFAULT 0,
            conversion_confirmed INTEGER NOT NULL DEFAULT 0,
            UNIQUE(revision_id, product_unit_id)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS inventory_configuration_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            revision_id INTEGER NOT NULL REFERENCES inventory_configuration_revisions(id),
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL,
            detail TEXT
        )
        """
    )
    if _table_exists(cursor, "schema_migrations"):
        cursor.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at, description) VALUES (?, datetime('now'), ?)",
            (PHASE8_VERSION, PHASE8_DESCRIPTION),
        )


def migrate_phase8(db_path):
    """Apply migration 26. Production is refused before the file is opened."""
    if migration_target_refused(db_path):
        raise ProductionMigrationBlocked("Refusing to migrate a repository database for inventory configuration.")
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        apply_phase8(cursor)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def list_configuration_products(db_path):
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        ready, message = _tables_ready(cursor)
        if not ready:
            return False, message
        cursor.execute(
            """
            SELECT p.id, p.sku, p.name, p.stock_quantity, p.cost_price, p.selling_price,
                   c.name AS category_name, r.status AS configuration_status, r.revision_number
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            LEFT JOIN inventory_configuration_revisions r ON r.product_id = p.id AND r.is_current = 1
            ORDER BY p.name
            """
        )
        products = [dict(row) for row in cursor.fetchall()]
        units = _units_by_product(cursor)
        for product in products:
            product["unresolved_exceptions"] = _exception_labels(product, units.get(product["id"], []))
            product["legacy_stock_reference"] = product["stock_quantity"]
        return True, products
    finally:
        connection.close()


def get_configuration_product(product_id, db_path):
    from core.db import get_connection

    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        ready, message = _tables_ready(cursor)
        if not ready:
            return False, message
        product = _product_row(cursor, product_id)
        if product is None:
            return False, "المنتج غير موجود"
        units = _units_by_product(cursor).get(product_id, [])
        current = _current_revision(cursor, product_id)
        lines = _lines(cursor, current["id"]) if current else []
        events = _events(cursor, current["id"]) if current else []
        return True, {
            "product": product,
            "units": units,
            "revision": current,
            "lines": lines,
            "events": events,
            "unresolved_exceptions": _exception_labels(product, units),
            "legacy_stock_reference": product["stock_quantity"],
            "posts_stock": False,
        }
    finally:
        connection.close()


def save_configuration_draft(
    product_id,
    actor,
    db_path,
    base_unit_id=None,
    physical_count_quantity=None,
    physical_count_unit_id=None,
    opening_cost=None,
    zero_count_authorized=False,
    zero_cost_authorized=False,
    notes=None,
    prepared_by=None,
    lines=None,
):
    """Save a draft. Blank count and cost stay null. Zero needs an explicit authorization."""
    from core.db import _now_str, get_connection

    actor_name = _actor(actor)
    if actor_name is None:
        return False, "اسم المنفّذ مطلوب."
    if not isinstance(zero_count_authorized, bool) or not isinstance(zero_cost_authorized, bool):
        return False, "اعتماد الصفر يجب أن يكون قيمة منطقية صريحة."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        ready, message = _tables_ready(cursor)
        if not ready:
            connection.rollback()
            return False, message
        product = _product_row(cursor, product_id)
        if product is None:
            connection.rollback()
            return False, "المنتج غير موجود"
        before = _fingerprint(cursor, product_id)
        openings_before = _opening_count(cursor, product_id)
        units = _units_by_product(cursor).get(product_id, [])
        parsed, error = _parse_draft(
            units,
            base_unit_id,
            physical_count_quantity,
            physical_count_unit_id,
            opening_cost,
            zero_count_authorized,
            zero_cost_authorized,
            lines or [],
        )
        if error is not None:
            connection.rollback()
            return False, error
        current = _current_revision(cursor, product_id)
        now = _now_str()
        if current is None:
            cursor.execute(
                """
                INSERT INTO inventory_configuration_revisions (
                    product_id, revision_number, status, is_current, base_unit_id,
                    physical_count_quantity, physical_count_unit_id, opening_cost,
                    zero_count_authorized, zero_cost_authorized, notes, prepared_by,
                    legacy_stock_snapshot, created_at, updated_at
                ) VALUES (?, 1, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    DRAFT,
                    parsed["base_unit_id"],
                    parsed["quantity"],
                    parsed["count_unit_id"],
                    parsed["cost"],
                    1 if zero_count_authorized else 0,
                    1 if zero_cost_authorized else 0,
                    _clean(notes),
                    _clean(prepared_by),
                    int(product["stock_quantity"] or 0),
                    now,
                    now,
                ),
            )
            revision_id = cursor.lastrowid
        elif current["status"] != DRAFT:
            connection.rollback()
            return False, "المراجعة المعتمدة لا تُعدّل مباشرة. افتح مراجعة جديدة."
        else:
            revision_id = current["id"]
            cursor.execute(
                """
                UPDATE inventory_configuration_revisions
                SET base_unit_id=?, physical_count_quantity=?, physical_count_unit_id=?, opening_cost=?,
                    zero_count_authorized=?, zero_cost_authorized=?, notes=?, prepared_by=?,
                    legacy_stock_snapshot=?, updated_at=?
                WHERE id=? AND status=?
                """,
                (
                    parsed["base_unit_id"],
                    parsed["quantity"],
                    parsed["count_unit_id"],
                    parsed["cost"],
                    1 if zero_count_authorized else 0,
                    1 if zero_cost_authorized else 0,
                    _clean(notes),
                    _clean(prepared_by),
                    int(product["stock_quantity"] or 0),
                    now,
                    revision_id,
                    DRAFT,
                ),
            )
            cursor.execute("DELETE FROM inventory_configuration_unit_lines WHERE revision_id=?", (revision_id,))
        _insert_lines(cursor, revision_id, parsed["lines"])
        _event(cursor, revision_id, "draft_saved", actor_name, now, "Draft saved. Decimal stock was not changed.")
        if _fingerprint(cursor, product_id) != before or _opening_count(cursor, product_id) != openings_before:
            connection.rollback()
            return False, "تم رفض الحفظ لأنه كان سيغيّر المخزون."
        connection.commit()
        return True, {"product_id": product_id, "revision_id": revision_id, "status": DRAFT, "posted": False}
    except Exception:
        connection.rollback()
        return False, "تعذر حفظ مسودة المطابقة."
    finally:
        connection.close()


def update_unit_selling_prices(product_id, prices, actor, db_path):
    """Change unit selling prices only. Stock, cost, and decimal columns stay as they were."""
    from core.db import get_connection, _now_str

    actor_name = _actor(actor)
    if actor_name is None:
        return False, "اسم المنفّذ مطلوب."
    if not isinstance(prices, list) or not prices:
        return False, "أدخل سعر بيع واحد على الأقل."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        product = _product_row(cursor, product_id)
        if product is None:
            connection.rollback()
            return False, "المنتج غير موجود"
        before = _fingerprint(cursor, product_id)
        units = {unit["product_unit_id"]: unit for unit in _units_by_product(cursor).get(product_id, [])}
        parsed = []
        for item in prices:
            product_unit_id = item.get("product_unit_id")
            if product_unit_id not in units:
                connection.rollback()
                return False, "وحدة المنتج غير موجودة"
            try:
                price = accept_currency(item.get("selling_price"))
            except DecimalInputError:
                connection.rollback()
                return False, "سعر البيع يجب أن يكون غير سالب ودقيقاً حتى خانتين عشريتين."
            if price < 0:
                connection.rollback()
                return False, "سعر البيع يجب أن يكون غير سالب ودقيقاً حتى خانتين عشريتين."
            parsed.append((product_unit_id, price, units[product_unit_id]["is_default"]))
        now = _now_str()
        for product_unit_id, price, is_default in parsed:
            cursor.execute(
                "UPDATE product_units SET selling_price=?, updated_at=? WHERE id=? AND product_id=?",
                (float(price), now, product_unit_id, product_id),
            )
            if is_default:
                cursor.execute("UPDATE products SET selling_price=? WHERE id=?", (float(price), product_id))
        current = _current_revision(cursor, product_id) if _tables_ready(cursor)[0] else None
        if current is not None and current["status"] == DRAFT:
            for product_unit_id, price, _is_default in parsed:
                cursor.execute(
                    """
                    UPDATE inventory_configuration_unit_lines
                    SET selling_price=?
                    WHERE revision_id=? AND product_unit_id=?
                    """,
                    (decimal_to_text(price), current["id"], product_unit_id),
                )
            _event(cursor, current["id"], "prices_updated", actor_name, now, "Selling prices changed. Stock was not changed.")
        if _fingerprint(cursor, product_id) != before:
            connection.rollback()
            return False, "تم رفض السعر لأنه كان سيغيّر المخزون أو التكلفة."
        connection.commit()
        return True, {"product_id": product_id, "updated": len(parsed), "stock_unchanged": True}
    except Exception:
        connection.rollback()
        return False, "تعذر حفظ أسعار البيع."
    finally:
        connection.close()


def mark_configuration_reviewed(product_id, reviewer, actor, db_path):
    return _transition(product_id, actor, db_path, DRAFT, REVIEWED, reviewer, "reviewed")


def approve_configuration(product_id, approver, actor, db_path):
    """Record approval. This does not post an opening and does not write decimal stock."""
    return _transition(product_id, actor, db_path, REVIEWED, APPROVED, approver, "approved")


def mark_cutover_revalidation_required(product_id, actor, db_path):
    """Require a fresh count later. This still does not post an opening."""
    return _transition(product_id, actor, db_path, APPROVED, REVALIDATION, None, "revalidation_required")


def reopen_configuration_draft(product_id, actor, db_path):
    return _transition(product_id, actor, db_path, REVIEWED, DRAFT, None, "reopened")


def revise_configuration(product_id, actor, db_path):
    """Open a new draft from an approved revision. The previous revision stays in place."""
    from core.db import get_connection, _now_str

    actor_name = _actor(actor)
    if actor_name is None:
        return False, "اسم المنفّذ مطلوب."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        ready, message = _tables_ready(cursor)
        if not ready:
            connection.rollback()
            return False, message
        current = _current_revision(cursor, product_id)
        if current is None or current["status"] not in (APPROVED, REVALIDATION):
            connection.rollback()
            return False, "يمكن فتح مراجعة جديدة بعد الاعتماد فقط."
        before = _fingerprint(cursor, product_id)
        openings_before = _opening_count(cursor, product_id)
        now = _now_str()
        cursor.execute(
            "UPDATE inventory_configuration_revisions SET is_current=0, updated_at=? WHERE id=?",
            (now, current["id"]),
        )
        cursor.execute(
            """
            INSERT INTO inventory_configuration_revisions (
                product_id, revision_number, status, is_current, supersedes_revision_id, base_unit_id,
                physical_count_quantity, physical_count_unit_id, opening_cost, zero_count_authorized,
                zero_cost_authorized, notes, prepared_by, legacy_stock_snapshot, created_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                int(current["revision_number"]) + 1,
                DRAFT,
                current["id"],
                current["base_unit_id"],
                current["physical_count_quantity"],
                current["physical_count_unit_id"],
                current["opening_cost"],
                current["zero_count_authorized"],
                current["zero_cost_authorized"],
                current["notes"],
                current["prepared_by"],
                current["legacy_stock_snapshot"],
                now,
                now,
            ),
        )
        revision_id = cursor.lastrowid
        cursor.execute(
            """
            INSERT INTO inventory_configuration_unit_lines (
                revision_id, product_unit_id, conversion_factor, selling_price, is_purchase_unit, conversion_confirmed
            )
            SELECT ?, product_unit_id, conversion_factor, selling_price, is_purchase_unit, conversion_confirmed
            FROM inventory_configuration_unit_lines WHERE revision_id=?
            """,
            (revision_id, current["id"]),
        )
        _event(cursor, current["id"], "superseded", actor_name, now, f"Superseded by revision {revision_id}.")
        _event(cursor, revision_id, "revision_opened", actor_name, now, f"Opened from revision {current['id']}.")
        if _fingerprint(cursor, product_id) != before or _opening_count(cursor, product_id) != openings_before:
            connection.rollback()
            return False, "تم رفض المراجعة لأنها كانت ستغيّر المخزون."
        connection.commit()
        return True, {
            "product_id": product_id,
            "revision_id": revision_id,
            "status": DRAFT,
            "supersedes_revision_id": current["id"],
            "posted": False,
        }
    except Exception:
        connection.rollback()
        return False, "تعذر فتح مراجعة جديدة."
    finally:
        connection.close()


def _transition(product_id, actor, db_path, expected, target, named_person, event_type):
    from core.db import get_connection, _now_str

    actor_name = _actor(actor)
    if actor_name is None:
        return False, "اسم المنفّذ مطلوب."
    if target in (REVIEWED, APPROVED):
        person = _actor(named_person)
        if person is None:
            return False, "اسم المعتمد مطلوب."
    else:
        person = None
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        ready, message = _tables_ready(cursor)
        if not ready:
            connection.rollback()
            return False, message
        current = _current_revision(cursor, product_id)
        if current is None or current["status"] != expected:
            connection.rollback()
            return False, "حالة المطابقة لا تسمح بهذه الخطوة."
        if target in (REVIEWED, APPROVED):
            problem = _review_block(cursor, product_id, current)
            if problem is not None:
                connection.rollback()
                return False, problem
        before = _fingerprint(cursor, product_id)
        openings_before = _opening_count(cursor, product_id)
        now = _now_str()
        if target == REVIEWED:
            cursor.execute(
                """
                UPDATE inventory_configuration_revisions
                SET status=?, reviewed_by=?, reviewed_at=?, updated_at=?
                WHERE id=? AND status=?
                """,
                (REVIEWED, person, now, now, current["id"], DRAFT),
            )
        elif target == APPROVED:
            cursor.execute(
                """
                UPDATE inventory_configuration_revisions
                SET status=?, approved_by=?, approved_at=?, updated_at=?
                WHERE id=? AND status=?
                """,
                (APPROVED, person, now, now, current["id"], REVIEWED),
            )
        elif target == REVALIDATION:
            cursor.execute(
                """
                UPDATE inventory_configuration_revisions
                SET status=?, revalidation_marked_at=?, updated_at=?
                WHERE id=? AND status=?
                """,
                (REVALIDATION, now, now, current["id"], APPROVED),
            )
        else:
            cursor.execute(
                "UPDATE inventory_configuration_revisions SET status=?, updated_at=? WHERE id=? AND status=?",
                (DRAFT, now, current["id"], REVIEWED),
            )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "تعذر تحديث حالة المطابقة."
        _event(cursor, current["id"], event_type, actor_name, now, "No opening balance was posted.")
        if _fingerprint(cursor, product_id) != before or _opening_count(cursor, product_id) != openings_before:
            connection.rollback()
            return False, "تم رفض الخطوة لأنها كانت ستغيّر المخزون."
        connection.commit()
        return True, {"product_id": product_id, "revision_id": current["id"], "status": target, "posted": False}
    except Exception:
        connection.rollback()
        return False, "تعذر تحديث حالة المطابقة."
    finally:
        connection.close()


def _review_block(cursor, product_id, revision):
    if revision["base_unit_id"] is None:
        return "الوحدة الأساسية المؤكدة مطلوبة قبل المراجعة."
    if not _clean(revision["prepared_by"]):
        return "اسم من أجرى الجرد مطلوب قبل المراجعة."
    quantity = revision["physical_count_quantity"]
    if quantity is None or str(quantity).strip() == "":
        return "كمية الجرد فارغة. الفراغ ليس صفراً معتمداً."
    try:
        counted = accept_quantity(quantity)
    except DecimalInputError:
        return "كمية الجرد غير صالحة."
    if counted == 0 and not revision["zero_count_authorized"]:
        return "الجرد الصفري يحتاج اعتماداً صريحاً."
    if counted == 0 and int(revision["legacy_stock_snapshot"] or 0) > 0 and not _clean(revision["notes"]):
        return "تصفير رصيد نظام موجب يحتاج ملاحظة."
    if revision["physical_count_unit_id"] is None:
        return "وحدة الجرد مطلوبة."
    cost = revision["opening_cost"]
    if cost is None or str(cost).strip() == "":
        return "تكلفة الافتتاح فارغة. الفراغ ليس صفراً معتمداً."
    try:
        parsed_cost = accept_average_cost(cost)
    except DecimalInputError:
        return "تكلفة الافتتاح غير صالحة."
    if parsed_cost == 0 and not revision["zero_cost_authorized"]:
        return "التكلفة الصفرية تحتاج اعتماداً صريحاً."
    lines = _lines(cursor, revision["id"])
    if not lines:
        return "سطور الوحدات مطلوبة."
    purchase_units = 0
    for line in lines:
        if line["is_purchase_unit"]:
            purchase_units += 1
        if not line["conversion_confirmed"] or line["conversion_factor"] is None:
            return "كل وحدات البيع تحتاج معامل تحويل مؤكداً."
        try:
            factor = accept_quantity(line["conversion_factor"])
        except DecimalInputError:
            return "معامل التحويل غير صالح."
        if factor <= 0:
            return "معامل التحويل يجب أن يكون أكبر من صفر."
        if line["unit_id"] == revision["base_unit_id"] and factor != Decimal("1.0000"):
            return "معامل الوحدة الأساسية يجب أن يكون 1."
        try:
            accept_currency(line["selling_price"])
        except DecimalInputError:
            return "سعر البيع في المسودة غير صالح."
    if purchase_units > 1:
        return "يمكن اختيار وحدة شراء واحدة فقط."
    units = _units_by_product(cursor).get(product_id, [])
    unit_ids = {unit["unit_id"] for unit in units}
    if revision["base_unit_id"] not in unit_ids or revision["physical_count_unit_id"] not in unit_ids:
        return "الوحدة المختارة غير مخزنة لهذا المنتج."
    return None


def _parse_draft(units, base_unit_id, quantity, count_unit_id, cost, zero_count, zero_cost, lines):
    by_product_unit = {unit["product_unit_id"]: unit for unit in units}
    if not by_product_unit:
        return None, "المنتج بلا وحدات بيع."
    unit_ids = {unit["unit_id"]: unit for unit in units}
    if base_unit_id is not None and base_unit_id not in unit_ids:
        return None, "الوحدة الأساسية يجب أن تكون وحدة مخزنة لهذا المنتج."
    if count_unit_id is not None and count_unit_id not in unit_ids:
        return None, "وحدة الجرد يجب أن تكون وحدة مخزنة لهذا المنتج."
    parsed_quantity, quantity_error = _optional_quantity(quantity, zero_count, "الجرد")
    if quantity_error:
        return None, quantity_error
    parsed_cost, cost_error = _optional_cost(cost, zero_cost)
    if cost_error:
        return None, cost_error
    if lines and {item.get("product_unit_id") for item in lines} != set(by_product_unit):
        return None, "أرسل كل وحدات البيع المخزنة لهذا المنتج."
    parsed_lines = []
    purchase_units = 0
    incoming = {item.get("product_unit_id"): item for item in lines} if lines else {}
    for product_unit_id, unit in by_product_unit.items():
        item = incoming.get(product_unit_id, {})
        factor_text = item.get("conversion_factor") if item else None
        if factor_text is None or str(factor_text).strip() == "":
            stored_factor = None
        else:
            try:
                factor = accept_quantity(factor_text)
            except DecimalInputError:
                return None, "معامل التحويل غير صالح أو يتجاوز 4 خانات عشرية."
            if factor <= 0:
                return None, "معامل التحويل يجب أن يكون أكبر من صفر."
            if base_unit_id is not None and unit["unit_id"] == base_unit_id and factor != Decimal("1.0000"):
                return None, "معامل الوحدة الأساسية يجب أن يكون 1."
            stored_factor = decimal_to_text(factor)
        price_text = item.get("selling_price") if item else None
        if price_text is None or str(price_text).strip() == "":
            try:
                price = accept_currency(str(unit["selling_price"]))
            except DecimalInputError:
                return None, "سعر البيع الحالي غير صالح."
        else:
            try:
                price = accept_currency(price_text)
            except DecimalInputError:
                return None, "سعر البيع يجب أن يكون غير سالب ودقيقاً حتى خانتين عشريتين."
        if price < 0:
            return None, "سعر البيع يجب أن يكون غير سالب ودقيقاً حتى خانتين عشريتين."
        is_purchase = bool(item.get("is_purchase_unit")) if item else False
        if is_purchase:
            purchase_units += 1
        confirmed = bool(item.get("conversion_confirmed")) if item else False
        if confirmed and stored_factor is None:
            return None, "لا يمكن تأكيد معامل تحويل فارغ."
        parsed_lines.append(
            {
                "product_unit_id": product_unit_id,
                "conversion_factor": stored_factor,
                "selling_price": decimal_to_text(price),
                "is_purchase_unit": 1 if is_purchase else 0,
                "conversion_confirmed": 1 if confirmed else 0,
            }
        )
    if purchase_units > 1:
        return None, "يمكن اختيار وحدة شراء واحدة فقط."
    return {
        "base_unit_id": base_unit_id,
        "count_unit_id": count_unit_id,
        "quantity": None if parsed_quantity is None else decimal_to_text(parsed_quantity),
        "cost": None if parsed_cost is None else decimal_to_text(parsed_cost),
        "lines": parsed_lines,
    }, None


def _optional_quantity(value, authorized, label):
    if value is None or str(value).strip() == "":
        return None, None
    try:
        parsed = accept_quantity(value)
    except DecimalInputError:
        return None, f"{label} يجب أن يكون كمية غير سالبة ودقيقة حتى 4 خانات عشرية."
    if parsed < 0:
        return None, f"{label} يجب أن يكون كمية غير سالبة ودقيقة حتى 4 خانات عشرية."
    if parsed == 0 and not authorized:
        return None, "الصفر يحتاج اعتماداً صريحاً. اترك الخانة فارغة إذا لم يُجر الجرد."
    return parsed, None


def _optional_cost(value, authorized):
    if value is None or str(value).strip() == "":
        return None, None
    try:
        parsed = accept_average_cost(value)
    except DecimalInputError:
        return None, "تكلفة الافتتاح يجب أن تكون غير سالبة ودقيقة حتى 6 خانات عشرية."
    if parsed < 0:
        return None, "تكلفة الافتتاح يجب أن تكون غير سالبة ودقيقة حتى 6 خانات عشرية."
    if parsed == 0 and not authorized:
        return None, "التكلفة الصفرية تحتاج اعتماداً صريحاً. اترك الخانة فارغة إذا لم تُؤكد التكلفة."
    return parsed, None


def _insert_lines(cursor, revision_id, lines):
    cursor.executemany(
        """
        INSERT INTO inventory_configuration_unit_lines (
            revision_id, product_unit_id, conversion_factor, selling_price, is_purchase_unit, conversion_confirmed
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                revision_id,
                line["product_unit_id"],
                line["conversion_factor"],
                line["selling_price"],
                line["is_purchase_unit"],
                line["conversion_confirmed"],
            )
            for line in lines
        ],
    )


def _event(cursor, revision_id, event_type, actor, now, detail):
    cursor.execute(
        """
        INSERT INTO inventory_configuration_events (revision_id, event_type, actor, created_at, detail)
        VALUES (?, ?, ?, ?, ?)
        """,
        (revision_id, event_type, actor, now, detail),
    )


def _tables_ready(cursor):
    from core.db import _table_exists

    if not _table_exists(cursor, "inventory_configuration_revisions"):
        return False, "جداول مطابقة المخزون غير متاحة في قاعدة البيانات هذه."
    return True, None


def _product_row(cursor, product_id):
    cursor.execute(
        """
        SELECT p.id, p.sku, p.name, p.category_id, p.cost_price, p.selling_price, p.stock_quantity,
               p.stock_quantity_decimal, p.average_cost, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.id=?
        """,
        (product_id,),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def _fingerprint(cursor, product_id):
    cursor.execute(
        "SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price FROM products WHERE id=?",
        (product_id,),
    )
    row = cursor.fetchone()
    return (row["stock_quantity"], row["stock_quantity_decimal"], row["average_cost"], row["cost_price"])


def _opening_count(cursor, product_id):
    from core.db import _table_exists

    if not _table_exists(cursor, "opening_balances"):
        return 0
    cursor.execute("SELECT COUNT(*) FROM opening_balances WHERE product_id=?", (product_id,))
    return int(cursor.fetchone()[0])


def _units_by_product(cursor):
    cursor.execute(
        """
        SELECT pu.id AS product_unit_id, pu.product_id, pu.unit_id, u.name AS unit_name,
               pu.pieces_per_unit, pu.cost_price, pu.selling_price, pu.is_default
        FROM product_units pu
        JOIN units u ON u.id = pu.unit_id
        WHERE pu.is_active = 1
        ORDER BY pu.product_id, pu.is_default DESC, pu.id
        """
    )
    grouped = {}
    for row in cursor.fetchall():
        grouped.setdefault(row["product_id"], []).append(dict(row))
    return grouped


def _current_revision(cursor, product_id):
    cursor.execute(
        """
        SELECT * FROM inventory_configuration_revisions
        WHERE product_id=? AND is_current=1
        """,
        (product_id,),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def _lines(cursor, revision_id):
    cursor.execute(
        """
        SELECT l.*, u.name AS unit_name, pu.unit_id, pu.pieces_per_unit, pu.is_default
        FROM inventory_configuration_unit_lines l
        JOIN product_units pu ON pu.id = l.product_unit_id
        JOIN units u ON u.id = pu.unit_id
        WHERE l.revision_id=?
        ORDER BY pu.is_default DESC, l.id
        """,
        (revision_id,),
    )
    return [dict(row) for row in cursor.fetchall()]


def _events(cursor, revision_id):
    cursor.execute(
        """
        SELECT event_type, actor, created_at, detail
        FROM inventory_configuration_events
        WHERE revision_id=?
        ORDER BY id
        """,
        (revision_id,),
    )
    return [dict(row) for row in cursor.fetchall()]


def _exception_labels(product, units):
    labels = []
    if not units:
        labels.append("لا توجد وحدة بيع مخزنة.")
        return labels
    piece = next((unit for unit in units if unit["unit_name"] == "Piece"), None)
    default = next((unit for unit in units if unit["is_default"]), units[0])
    product_cost = _money_decimal(product["cost_price"])
    product_sell = _money_decimal(product["selling_price"])
    if product_cost == 0 and any(_money_decimal(unit["cost_price"]) > 0 for unit in units):
        labels.append("تكلفة المنتج صفر بينما تكلفة الوحدة ليست صفراً.")
    if piece is not None:
        piece_cost = _money_decimal(piece["cost_price"])
        for unit in units:
            if unit["unit_name"] == "Piece":
                continue
            factor = _money_decimal(unit["pieces_per_unit"])
            if _money_decimal(unit["cost_price"]) != piece_cost * factor:
                labels.append(f"تكلفة {unit['unit_name']} لا تطابق تكلفة القطعة مضروبة في معاملها.")
                break
        if product_sell != _money_decimal(piece["selling_price"]) or product_sell != _money_decimal(default["selling_price"]):
            labels.append("سعر بيع المنتج يختلف عن سعر الوحدة.")
    if default["unit_name"] != "Piece" or any(unit["unit_name"] != "Piece" and _money_decimal(unit["pieces_per_unit"]) == 1 for unit in units):
        labels.append("وحدة البيع الافتراضية أو معاملها لا يحسم وحدة المخزون.")
    names = {unit["unit_name"] for unit in units}
    if "Pack" in names and "Carton" in names:
        labels.append("الوحدة تشمل ربطة وكرتونة معاً.")
    if len(units) > 1 and "كل وحدات البيع تحتاج معامل تحويل مؤكداً." not in labels:
        labels.append("أكثر من وحدة بيع، ومعامل التحويل العشري غير مؤكد في بيانات النظام.")
    return labels


def _money_decimal(value):
    return Decimal(str(value))


def _actor(value):
    text = str(value or "").strip()
    return text or None


def _clean(value):
    text = str(value or "").strip()
    return text or None
