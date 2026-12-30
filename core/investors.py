"""Goods bought with an investor's money, and what the shop owes each investor.

A product belongs to at most one investor. Every stock change of such a product
is written to ``investor_stock_entries`` with its cost, so the value of the
goods is the sum of the entries and a sale costs the average of what is on hand.
Each sale line keeps its cost, investor and profit share in ``sale_item_costs``;
later price, owner or percentage changes do not alter past sales.

These features work on the legacy stock system, which the shop runs on.
"""

import sqlite3
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from core.db import (
    _now_str,
    _table_exists,
    category_name_key,
    financial_period_bounds,
    get_connection,
    round_amount,
)

ENTRY_KINDS = ("deposit", "profit_payment", "capital_return")
MAX_AMOUNT = Decimal("100000000")
NO_EXTRAS = {"is_service": False, "investor_id": None}


def create_tables(cursor):
    statements = (
        """
        CREATE TABLE IF NOT EXISTS investors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            phone TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            profit_percent REAL NOT NULL CHECK (profit_percent >= 0 AND profit_percent <= 100),
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS investor_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            investor_id INTEGER NOT NULL REFERENCES investors(id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK (kind IN ('deposit', 'profit_payment', 'capital_return')),
            amount REAL NOT NULL CHECK (amount > 0),
            entry_date TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS product_extras (
            product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            is_service INTEGER NOT NULL DEFAULT 0,
            investor_id INTEGER REFERENCES investors(id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS investor_stock_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            investor_id INTEGER NOT NULL REFERENCES investors(id) ON DELETE RESTRICT,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            quantity REAL NOT NULL,
            amount REAL NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_investor_stock_product ON investor_stock_entries(product_id, investor_id)",
        """
        CREATE TABLE IF NOT EXISTS sale_item_costs (
            sale_item_id INTEGER PRIMARY KEY REFERENCES sale_items(id) ON DELETE CASCADE,
            cogs REAL NOT NULL,
            is_service INTEGER NOT NULL DEFAULT 0,
            investor_id INTEGER REFERENCES investors(id) ON DELETE RESTRICT,
            investor_percent REAL
        )
        """,
    )
    for statement in statements:
        cursor.execute(statement)


# ---------------------------------------------------------------- products


def attach_product_extras(rows, db_path):
    """Add is_service, investor_id and investor_name to product rows."""
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        extras = {}
        if _table_exists(cursor, "product_extras"):
            cursor.execute("SELECT e.*, i.name FROM product_extras e LEFT JOIN investors i ON i.id = e.investor_id")
            extras = {row["product_id"]: row for row in cursor.fetchall()}
    finally:
        connection.close()
    for row in rows:
        extra = extras.get(row["id"])
        row["is_service"] = bool(extra and extra["is_service"])
        row["investor_id"] = extra["investor_id"] if extra else None
        row["investor_name"] = extra["name"] if extra else None
    return rows


def get_extras(cursor, product_id):
    cursor.execute("SELECT is_service, investor_id FROM product_extras WHERE product_id=?", (product_id,))
    row = cursor.fetchone()
    return {"is_service": bool(row["is_service"]), "investor_id": row["investor_id"]} if row else dict(NO_EXTRAS)


def product_state(cursor, product_id):
    cursor.execute("SELECT stock_quantity, cost_price FROM products WHERE id=?", (product_id,))
    row = cursor.fetchone()
    return {"stock": row["stock_quantity"] or 0, "cost": row["cost_price"] or 0}


def _add_entry(cursor, investor_id, product_id, kind, quantity, amount):
    if not quantity and abs(amount) < 1e-9:
        return
    cursor.execute(
        "INSERT INTO investor_stock_entries (investor_id, product_id, kind, quantity, amount, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (investor_id, product_id, kind, quantity, amount, _now_str()),
    )


def _goods(cursor, investor_id, product_id):
    cursor.execute(
        "SELECT COALESCE(SUM(quantity), 0), COALESCE(SUM(amount), 0) FROM investor_stock_entries WHERE investor_id=? AND product_id=?",
        (investor_id, product_id),
    )
    return tuple(cursor.fetchone())


def apply_product_change(cursor, product_id, before, extras=None):
    """Save the product's service flag and investor, and record what a manual edit did to the goods.

    Call it after the product row was written, in the same transaction.
    ``before`` is ``product_state`` from before the edit. Returns an error or None.
    """
    current = get_extras(cursor, product_id)
    target = {**current, **(extras or {})}
    after = product_state(cursor, product_id)
    if target["is_service"] and target["investor_id"] is not None:
        return "الخدمة ما ينفعش تتسجل على ممول، لأنها مالهاش بضاعة."
    if target["is_service"] and after["stock"]:
        return "الخدمة مالهاش مخزون. خلّي الكمية صفر الأول."
    if target != current:
        if target["investor_id"] is not None:
            cursor.execute("SELECT 1 FROM investors WHERE id=?", (target["investor_id"],))
            if cursor.fetchone() is None:
                return "الممول المختار غير موجود."
        cursor.execute(
            "INSERT INTO product_extras (product_id, is_service, investor_id) VALUES (?, ?, ?) "
            "ON CONFLICT(product_id) DO UPDATE SET is_service=excluded.is_service, investor_id=excluded.investor_id",
            (product_id, int(target["is_service"]), target["investor_id"]),
        )
    old, new = current["investor_id"], target["investor_id"]
    if old != new:
        if old is not None:
            quantity, value = _goods(cursor, old, product_id)
            _add_entry(cursor, old, product_id, "unassign", -quantity, -value)
        if new is not None:
            _add_entry(cursor, new, product_id, "assign", after["stock"], after["stock"] * after["cost"])
        return None
    if new is None:
        return None
    difference = after["stock"] - before["stock"]
    if difference > 0:
        # The first stock of a product is a purchase; later increases are count corrections.
        first = _goods(cursor, new, product_id) == (0, 0)
        _add_entry(cursor, new, product_id, "assign" if first else "adjustment", difference, difference * after["cost"])
    elif difference < 0:
        quantity, value = _goods(cursor, new, product_id)
        _add_entry(cursor, new, product_id, "adjustment", difference, value * difference / quantity if quantity else 0)
    if after["cost"] != before["cost"] and after["stock"]:
        value = _goods(cursor, new, product_id)[1]
        _add_entry(cursor, new, product_id, "revalue", 0, after["stock"] * after["cost"] - value)
    return None


def record_purchase(cursor, product_id, quantity, amount):
    investor_id = get_extras(cursor, product_id)["investor_id"]
    if investor_id is not None:
        _add_entry(cursor, investor_id, product_id, "purchase", float(quantity), float(amount))


def record_sold_line(cursor, sale_item_id, product_id, base_quantity, extras):
    """Fix the cost and owner of a sale line. Call it before the stock is reduced."""
    state = product_state(cursor, product_id)
    cogs = base_quantity * state["cost"]
    investor_id, percent = extras["investor_id"], None
    if investor_id is not None:
        quantity, value = _goods(cursor, investor_id, product_id)
        if quantity > 0:
            cogs = value * base_quantity / quantity
        _add_entry(cursor, investor_id, product_id, "sale", -base_quantity, -cogs)
        cursor.execute("SELECT profit_percent FROM investors WHERE id=?", (investor_id,))
        percent = cursor.fetchone()["profit_percent"]
    cursor.execute(
        "INSERT INTO sale_item_costs (sale_item_id, cogs, is_service, investor_id, investor_percent) VALUES (?, ?, ?, ?, ?)",
        (sale_item_id, cogs, int(extras["is_service"]), investor_id, percent),
    )


def record_returned_line(cursor, sale_item_id, product_id, returned_quantity, base_quantity):
    """Put returned goods back with their owner. Returns False when the line was a service without stock."""
    cursor.execute(
        "SELECT c.*, si.quantity AS sold FROM sale_items si LEFT JOIN sale_item_costs c ON c.sale_item_id = si.id WHERE si.id=?",
        (sale_item_id,),
    )
    line = cursor.fetchone()
    current = get_extras(cursor, product_id)
    if line["is_service"] or current["is_service"]:
        return False
    seller, owner = line["investor_id"], current["investor_id"]
    if line["cogs"] is None:
        cost = base_quantity * product_state(cursor, product_id)["cost"]
    else:
        cost = line["cogs"] * returned_quantity / line["sold"]
    if seller is not None:
        _add_entry(cursor, seller, product_id, "return", base_quantity, cost)
    if seller != owner:
        # The product changed hands after the sale, so the goods join the present owner's stock.
        if seller is not None:
            _add_entry(cursor, seller, product_id, "unassign", -base_quantity, -cost)
        if owner is not None:
            _add_entry(cursor, owner, product_id, "assign", base_quantity, cost)
    return True


# ---------------------------------------------------------------- investors


def _clean_investor(name, phone, notes, profit_percent):
    name = " ".join(str(name or "").split())
    if not name:
        return None, "اسم الممول مطلوب."
    if len(name) > 80:
        return None, "اسم الممول أطول من 80 حرفاً."
    try:
        percent = Decimal(str(profit_percent).strip())
    except InvalidOperation:
        percent = Decimal("NaN")
    if not percent.is_finite() or not 0 <= percent <= 100:
        return None, "نسبة الممول من الربح رقم من 0 إلى 100."
    return (name, str(phone or "").strip()[:40], str(notes or "").strip()[:300], float(percent)), None


def save_investor(db_path, name, phone, notes, profit_percent, investor_id=None):
    """Add or edit an investor. A new percentage applies to later sales only."""
    fields, error = _clean_investor(name, phone, notes, profit_percent)
    if error:
        return False, error
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT id, name FROM investors")
        if any(row["id"] != investor_id and category_name_key(row["name"]) == category_name_key(fields[0]) for row in cursor.fetchall()):
            return False, "يوجد ممول بنفس الاسم."
        if investor_id is None:
            cursor.execute("INSERT INTO investors (name, phone, notes, profit_percent, created_at) VALUES (?, ?, ?, ?, ?)", (*fields, _now_str()))
            investor_id = cursor.lastrowid
        else:
            cursor.execute("UPDATE investors SET name=?, phone=?, notes=?, profit_percent=? WHERE id=?", (*fields, investor_id))
            if cursor.rowcount != 1:
                return False, "الممول غير موجود."
        connection.commit()
        return True, {"id": investor_id}
    finally:
        connection.rollback()
        connection.close()


def delete_investor(investor_id, db_path):
    connection = get_connection(db_path)
    try:
        cursor = connection.execute("DELETE FROM investors WHERE id=?", (investor_id,))
        if cursor.rowcount != 1:
            return False, "الممول غير موجود."
        connection.commit()
        return True, {"id": investor_id}
    except sqlite3.IntegrityError:
        return False, "لا يمكن حذف ممول له منتجات أو حركات مسجلة."
    finally:
        connection.rollback()
        connection.close()


def add_entry(investor_id, kind, amount, entry_date, notes, db_path, user_id=None):
    if kind not in ENTRY_KINDS:
        return False, "نوع الحركة غير معروف."
    try:
        value = Decimal(str(amount).strip()).quantize(Decimal("0.01"))
    except InvalidOperation:
        return False, "المبلغ غير صحيح."
    if not value.is_finite() or not 0 < value <= MAX_AMOUNT:
        return False, "المبلغ لازم يكون أكبر من صفر."
    try:
        day = date.fromisoformat(str(entry_date or datetime.now().date().isoformat()))
    except ValueError:
        return False, "التاريخ غير صحيح."
    connection = get_connection(db_path)
    try:
        cursor = connection.execute(
            "INSERT INTO investor_entries (investor_id, kind, amount, entry_date, notes, user_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (investor_id, kind, float(value), day.isoformat(), str(notes or "").strip()[:300], user_id, _now_str()),
        )
        connection.commit()
        return True, {"id": cursor.lastrowid}
    except sqlite3.IntegrityError:
        return False, "الممول غير موجود."
    finally:
        connection.rollback()
        connection.close()


def delete_entry(investor_id, entry_id, db_path):
    connection = get_connection(db_path)
    try:
        cursor = connection.execute("DELETE FROM investor_entries WHERE id=? AND investor_id=?", (entry_id, investor_id))
        connection.commit()
        return (True, {"id": entry_id}) if cursor.rowcount == 1 else (False, "الحركة غير موجودة.")
    finally:
        connection.close()


# ---------------------------------------------------------------- accounts


def _accounts(cursor):
    from core.sections import sale_lines

    accounts = {}
    cursor.execute("SELECT * FROM investors ORDER BY name")
    for row in cursor.fetchall():
        accounts[row["id"]] = {**dict(row), "deposit": 0.0, "profit_payment": 0.0, "capital_return": 0.0, "goods_in": 0.0, "adjustments": 0.0, "goods_now": 0.0, "net_sales": 0.0, "net_cogs": 0.0, "investor_profit": 0.0}
    cursor.execute("SELECT investor_id, kind, SUM(amount) FROM investor_entries GROUP BY investor_id, kind")
    for investor_id, kind, amount in cursor.fetchall():
        accounts[investor_id][kind] = amount
    cursor.execute("SELECT investor_id, kind, SUM(amount) FROM investor_stock_entries GROUP BY investor_id, kind")
    for investor_id, kind, amount in cursor.fetchall():
        account = accounts[investor_id]
        account["goods_now"] += amount
        if kind == "adjustment":
            account["adjustments"] += amount
        elif kind not in ("sale", "return"):
            account["goods_in"] += amount
    for line in sale_lines(cursor):
        if line["investor_id"] is not None:
            _add_line(accounts[line["investor_id"]], line)
    for account in accounts.values():
        profit = account["net_sales"] - account["net_cogs"]
        account["profit"] = profit
        account["shop_profit"] = profit - account["investor_profit"]
        # Money of the investor that is not in goods now. Count corrections are carried by the shop.
        account["capital_cash"] = account["deposit"] - account["capital_return"] - account["goods_in"] - account["adjustments"] + account["net_cogs"]
        account["profit_due"] = account["investor_profit"] - account["profit_payment"]
        account["total_due"] = account["capital_cash"] + account["goods_now"] + account["profit_due"]
        for key, value in account.items():
            if isinstance(value, float) and key != "profit_percent":
                account[key] = round_amount(value) + 0.0
    return accounts


def _add_line(totals, line):
    totals["net_sales"] += line["revenue"]
    totals["net_cogs"] += line["cogs"]
    totals["investor_profit"] += line["investor_profit"]


def list_investors(db_path):
    connection = get_connection(db_path)
    try:
        return list(_accounts(connection.cursor()).values())
    finally:
        connection.close()


def investor_details(investor_id, db_path, date_from=None, date_to=None):
    """The all-time account, plus sales by product for the chosen period."""
    from core.sections import sale_lines

    ok, bounds = financial_period_bounds(date_from, date_to)
    if not ok:
        return False, bounds
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        account = _accounts(cursor).get(investor_id)
        if account is None:
            return False, "الممول غير موجود."
        products = {}
        cursor.execute(
            """
            SELECT p.id, p.sku, p.name, SUM(e.quantity) AS stock, SUM(e.amount) AS goods_now
            FROM investor_stock_entries e JOIN products p ON p.id = e.product_id
            WHERE e.investor_id=? GROUP BY p.id
            UNION ALL
            SELECT p.id, p.sku, p.name, 0, 0 FROM product_extras x JOIN products p ON p.id = x.product_id
            WHERE x.investor_id=? AND NOT EXISTS (SELECT 1 FROM investor_stock_entries e WHERE e.product_id = p.id AND e.investor_id = x.investor_id)
            ORDER BY 3
            """,
            (investor_id, investor_id),
        )
        for row in cursor.fetchall():
            products[row["id"]] = {**dict(row), "sold": 0.0, "net_sales": 0.0, "net_cogs": 0.0, "investor_profit": 0.0}
        period = {"net_sales": 0.0, "net_cogs": 0.0, "investor_profit": 0.0}
        for line in sale_lines(cursor, bounds):
            if line["investor_id"] == investor_id:
                product = products[line["product_id"]]
                product["sold"] += line["quantity"]
                _add_line(product, line)
                _add_line(period, line)
        for totals in (period, *products.values()):
            totals["profit"] = totals["net_sales"] - totals["net_cogs"]
            for key, value in totals.items():
                if isinstance(value, float):
                    totals[key] = round_amount(value) + 0.0
        cursor.execute("SELECT id, kind, amount, entry_date, notes FROM investor_entries WHERE investor_id=? ORDER BY entry_date DESC, id DESC", (investor_id,))
        entries = [dict(row) for row in cursor.fetchall()]
        return True, {"account": account, "period": period, "products": list(products.values()), "entries": entries}
    finally:
        connection.close()
