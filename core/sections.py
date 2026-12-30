"""Business sections of the shop, such as packaging, stationery and photocopying.

A category belongs to one section, so past sales follow the category's present
section. Investors' shares come from the values saved with each sale.
"""

from core.db import (
    _LEGACY_LINE_BASE_SQL,
    _allocate_header_amounts,
    _now_str,
    category_name_key,
    financial_period_bounds,
    get_connection,
    period_sql,
    round_amount,
)

NO_SECTION = "بدون مجال"
# Cost saved with the sale; sales made before costs were saved use the product's present cost.
LINE_COGS_SQL = f"COALESCE(c.cogs, {_LEGACY_LINE_BASE_SQL} * p.cost_price)"


def create_tables(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS sections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL)")
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS category_sections (
            category_id INTEGER PRIMARY KEY REFERENCES categories(id) ON DELETE CASCADE,
            section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE
        )
        """
    )


def list_sections(db_path):
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        sections = [dict(row) for row in cursor.execute("SELECT id, name FROM sections ORDER BY id")]
        categories = [
            dict(row)
            for row in cursor.execute(
                """
                SELECT c.id, c.name, cs.section_id, (SELECT COUNT(*) FROM products p WHERE p.category_id = c.id) AS product_count
                FROM categories c LEFT JOIN category_sections cs ON cs.category_id = c.id
                ORDER BY c.name
                """
            )
        ]
        return {"sections": sections, "categories": categories}
    finally:
        connection.close()


def save_section(name, db_path, section_id=None):
    name = " ".join(str(name or "").split())
    if not name:
        return False, "اسم المجال مطلوب."
    if len(name) > 60:
        return False, "اسم المجال أطول من 60 حرفاً."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT id, name FROM sections")
        if any(row["id"] != section_id and category_name_key(row["name"]) == category_name_key(name) for row in cursor.fetchall()):
            return False, "يوجد مجال بنفس الاسم."
        if section_id is None:
            cursor.execute("INSERT INTO sections (name, created_at) VALUES (?, ?)", (name, _now_str()))
            section_id = cursor.lastrowid
        else:
            cursor.execute("UPDATE sections SET name=? WHERE id=?", (name, section_id))
            if cursor.rowcount != 1:
                return False, "المجال غير موجود."
        connection.commit()
        return True, {"id": section_id}
    finally:
        connection.rollback()
        connection.close()


def delete_section(section_id, db_path):
    """Delete a section. Its categories stay and become unassigned."""
    connection = get_connection(db_path)
    try:
        cursor = connection.execute("DELETE FROM sections WHERE id=?", (section_id,))
        connection.commit()
        return (True, {"id": section_id}) if cursor.rowcount == 1 else (False, "المجال غير موجود.")
    finally:
        connection.close()


def set_category_section(category_id, section_id, db_path):
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        if cursor.execute("SELECT 1 FROM categories WHERE id=?", (category_id,)).fetchone() is None:
            return False, "الفئة غير موجودة."
        if section_id is None:
            cursor.execute("DELETE FROM category_sections WHERE category_id=?", (category_id,))
        elif cursor.execute("SELECT 1 FROM sections WHERE id=?", (section_id,)).fetchone() is None:
            return False, "المجال غير موجود."
        else:
            cursor.execute(
                "INSERT INTO category_sections (category_id, section_id) VALUES (?, ?) ON CONFLICT(category_id) DO UPDATE SET section_id=excluded.section_id",
                (category_id, section_id),
            )
        connection.commit()
        return True, {"category_id": category_id, "section_id": section_id}
    finally:
        connection.rollback()
        connection.close()


def sale_lines(cursor, bounds=None, session_id=None):
    """Sold and returned lines without tax and after discount. Returned lines are negative.

    Sales count on their sale date and returns on their return date, exactly as
    in ``get_financial_overview``, so the lines add up to the same totals. ``session_id`` limits both to one
    cashier session instead of a period.
    """
    by_session = session_id is not None
    where, params = ("s.session_id=?", [session_id]) if by_session else period_sql("s.sale_date", bounds)
    cursor.execute(
        f"""
        SELECT si.id, si.sale_id, si.product_id, si.subtotal, s.discount, p.category_id, {_LEGACY_LINE_BASE_SQL} AS base,
               {LINE_COGS_SQL} AS cogs, COALESCE(c.is_service, 0) AS is_service, c.investor_id, c.investor_percent
        FROM sale_items si
        JOIN sales s ON s.id = si.sale_id
        JOIN products p ON p.id = si.product_id
        LEFT JOIN sale_item_costs c ON c.sale_item_id = si.id
        WHERE {where} ORDER BY si.sale_id, si.id
        """,
        params,
    )
    sales = {}
    for row in cursor.fetchall():
        sales.setdefault(row["sale_id"], []).append(row)
    lines = []
    for items in sales.values():
        shares = _allocate_header_amounts(items, 0, items[0]["discount"] or 0)
        lines += [_line(row, row["base"], row["subtotal"] - shares[row["id"]]["discount_total"], row["cogs"]) for row in items]
    where, params = ("sr.session_id=?", [session_id]) if by_session else period_sql("sr.return_date", bounds)
    cursor.execute(
        f"""
        SELECT sri.product_id, sri.subtotal - sri.discount_amount AS revenue, 1.0 * sri.quantity / si.quantity AS part, p.category_id,
               {_LEGACY_LINE_BASE_SQL} AS base, {LINE_COGS_SQL} AS cogs, COALESCE(c.is_service, 0) AS is_service, c.investor_id, c.investor_percent
        FROM sale_return_items sri
        JOIN sale_returns sr ON sr.id = sri.return_id
        JOIN sale_items si ON si.id = sri.original_sale_item_id
        JOIN products p ON p.id = sri.product_id
        LEFT JOIN sale_item_costs c ON c.sale_item_id = si.id
        WHERE si.quantity > 0 AND {where}
        """,
        params,
    )
    for row in cursor.fetchall():
        # A refunded service still used its paper and ink.
        cogs = 0 if row["is_service"] else row["cogs"] * row["part"]
        lines.append(_line(row, -row["base"] * row["part"], -row["revenue"], -cogs))
    return lines


def _line(row, quantity, revenue, cogs):
    return {
        "product_id": row["product_id"],
        "category_id": row["category_id"],
        "is_service": bool(row["is_service"]),
        "investor_id": row["investor_id"],
        "quantity": quantity,
        "revenue": revenue,
        "cogs": cogs,
        "investor_profit": (revenue - cogs) * (row["investor_percent"] or 0) / 100 if row["investor_id"] is not None else 0.0,
    }


def sections_report(db_path, date_from=None, date_to=None):
    from core.cutover import DECIMAL_ACTIVE, current_cutover_state

    ok, bounds = financial_period_bounds(date_from, date_to)
    if not ok:
        raise ValueError(bounds)
    if current_cutover_state(db_path) == DECIMAL_ACTIVE:
        return {"available": False}
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        names = {row["id"]: row["name"] for row in cursor.execute("SELECT id, name FROM sections ORDER BY id")}
        by_category = {row["category_id"]: row["section_id"] for row in cursor.execute("SELECT * FROM category_sections")}
        products = {row["id"]: row["name"] for row in cursor.execute("SELECT id, name FROM products")}
        lines = sale_lines(cursor, bounds)
    finally:
        connection.close()
    sections = {key: _totals(name) for key, name in names.items()}
    services, investors_profit = {}, 0.0
    for line in lines:
        key = by_category.get(line["category_id"])
        _add(sections.setdefault(key, _totals(NO_SECTION)), line)
        if line["is_service"]:
            _add(services.setdefault(line["product_id"], _totals(products[line["product_id"]])), line)
        investors_profit += line["investor_profit"]
    return {
        "available": True,
        "has_sections": bool(names),
        "sections": [_finish(row) for row in sections.values()],
        "services": [_finish(row) for row in services.values()],
        "investors_profit": round_amount(investors_profit) + 0.0,
    }


def _totals(name):
    return {"name": name, "quantity": 0.0, "net_sales": 0.0, "net_cogs": 0.0}


def _add(totals, line):
    totals["quantity"] += line["quantity"]
    totals["net_sales"] += line["revenue"]
    totals["net_cogs"] += line["cogs"]


def _finish(totals):
    sales, cogs = round_amount(totals["net_sales"]) + 0.0, round_amount(totals["net_cogs"]) + 0.0
    return {**totals, "quantity": round_amount(totals["quantity"]) + 0.0, "net_sales": sales, "net_cogs": cogs, "profit": round_amount(sales - cogs) + 0.0}
