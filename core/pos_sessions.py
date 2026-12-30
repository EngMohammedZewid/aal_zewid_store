"""Cash drawer control and the end-of-session report.

The cashier counts the drawer before seeing what it should hold. Every count is
kept, so changing the number after seeing the difference shows in the report.
Money put in or taken out by the owner is recorded apart from expenses, and a
cancelled expense keeps a trace.
"""

from datetime import datetime

from core.db import (
    TIMESTAMP_FORMAT,
    _ensure_non_negative_amount,
    _get_open_session_or_error,
    _now_str,
    calculate_session_summary,
    close_pos_session,
    get_active_pos_session,
    get_connection,
    open_pos_session,
    round_amount,
)

MOVEMENT_KINDS = ("withdrawal", "deposit")
LONG_SESSION_HOURS = 24
TOP_PRODUCTS = 10


def create_tables(cursor):
    statements = (
        """
        CREATE TABLE IF NOT EXISTS cash_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES pos_sessions(id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK (kind IN ('withdrawal', 'deposit')),
            amount REAL NOT NULL CHECK (amount > 0),
            reason TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_cash_movements_session ON cash_movements(session_id)",
        """
        CREATE TABLE IF NOT EXISTS drawer_counts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES pos_sessions(id) ON DELETE RESTRICT,
            counted REAL NOT NULL,
            expected REAL NOT NULL,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_drawer_counts_session ON drawer_counts(session_id)",
        """
        CREATE TABLE IF NOT EXISTS cancelled_expenses (
            expense_id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL REFERENCES pos_sessions(id) ON DELETE RESTRICT,
            expense_date TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            amount REAL NOT NULL,
            payment_method TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            cancelled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            cancelled_at TEXT NOT NULL
        )
        """,
    )
    for statement in statements:
        cursor.execute(statement)


# ---------------------------------------------------------------- drawer


def add_cash_movement(session_id, kind, amount, reason, db_path, user_id=None):
    """Record money the owner took from the drawer or added to it. It is not an expense."""
    reason = " ".join(str(reason or "").split())
    if kind not in MOVEMENT_KINDS:
        return False, "نوع الحركة غير صحيح."
    if not reason:
        return False, "اكتب السبب."
    try:
        amount = _ensure_non_negative_amount(amount, allow_zero=False)
    except ValueError:
        return False, "المبلغ لازم يكون أكبر من صفر."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        if _get_open_session_or_error(cursor, session_id)[1]:
            return False, "لا توجد جلسة كاشير مفتوحة"
        cursor.execute(
            "INSERT INTO cash_movements (session_id, kind, amount, reason, user_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, kind, amount, reason, user_id, _now_str()),
        )
        connection.commit()
        return True, cursor.lastrowid
    finally:
        connection.rollback()
        connection.close()


def get_cash_movements(session_id, db_path):
    connection = get_connection(db_path)
    try:
        return _movements(connection, session_id)
    finally:
        connection.close()


def _movements(connection, session_id):
    return [
        dict(row)
        for row in connection.execute(
            """
            SELECT m.id, m.kind, m.amount, m.reason, m.created_at, u.username
            FROM cash_movements m LEFT JOIN users u ON u.id = m.user_id
            WHERE m.session_id=? ORDER BY m.id
            """,
            (session_id,),
        )
    ]


def _previous_closing(connection, session_id=None):
    """The counted cash of the last session closed before this one, if any."""
    row = connection.execute(
        "SELECT actual_closing_balance FROM pos_sessions WHERE status='CLOSED' AND id < ? ORDER BY id DESC LIMIT 1",
        (session_id if session_id is not None else 2**62,),
    ).fetchone()
    return round_amount(row[0]) if row and row[0] is not None else None


def open_session(opening_balance, notes, confirmed, db_path, user_id=None):
    """Open a session. An opening different from the last closing has to be confirmed."""
    if not confirmed and get_active_pos_session(db_path=db_path) is None:
        try:
            opening = _ensure_non_negative_amount(opening_balance)
        except ValueError:
            return False, "الرصيد الافتتاحي غير صحيح"
        connection = get_connection(db_path)
        try:
            previous = _previous_closing(connection)
        finally:
            connection.close()
        if previous is not None and round_amount(opening - previous) != 0:
            return True, {"ok": False, "previous_closing": previous, "difference": round_amount(opening - previous)}
    return open_pos_session(opening_balance, notes, db_path=db_path, opened_by_user_id=user_id)


def count_and_close(session_id, counted, notes, db_path, user_id=None):
    """Save the count, then close. A difference needs a reason before the session closes."""
    try:
        counted = _ensure_non_negative_amount(counted)
    except ValueError:
        return False, "أدخل الرصيد الفعلي الموجود في الدرج"
    summary = calculate_session_summary(session_id, db_path=db_path)
    if summary is None or summary["status"] != "OPEN":
        return False, "لا توجد جلسة كاشير مفتوحة"
    expected = summary["expected_cash_balance"]
    connection = get_connection(db_path)
    try:
        last = connection.execute("SELECT counted, expected FROM drawer_counts WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        if last is None or (last["counted"], last["expected"]) != (counted, expected):
            connection.execute(
                "INSERT INTO drawer_counts (session_id, counted, expected, user_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, counted, expected, user_id, _now_str()),
            )
            connection.commit()
    finally:
        connection.close()
    difference = round_amount(counted - expected)
    if difference and not (notes or "").strip():
        return True, {"ok": False, "difference": difference}
    ok, result = close_pos_session(session_id, counted, notes, db_path=db_path, closed_by_user_id=user_id)
    return (True, {"ok": True, "id": session_id, "difference": difference}) if ok else (False, result)


# ---------------------------------------------------------------- report


def list_sessions(db_path, limit=200):
    connection = get_connection(db_path)
    try:
        return [
            dict(row)
            for row in connection.execute(
                """
                SELECT s.id, s.opened_at, s.closed_at, s.status, s.balance_difference, o.username AS opened_by, c.username AS closed_by,
                       (SELECT COUNT(*) FROM sales WHERE session_id = s.id) AS sales_count,
                       (SELECT COALESCE(SUM(total_amount), 0) FROM sales WHERE session_id = s.id) AS total_sales
                FROM pos_sessions s
                LEFT JOIN users o ON o.id = s.opened_by_user_id
                LEFT JOIN users c ON c.id = s.closed_by_user_id
                ORDER BY s.id DESC LIMIT ?
                """,
                (limit,),
            )
        ]
    finally:
        connection.close()


def _minutes(start, end):
    try:
        return max(0, int((datetime.strptime(end, TIMESTAMP_FORMAT) - datetime.strptime(start, TIMESTAMP_FORMAT)).total_seconds() // 60))
    except (TypeError, ValueError):
        return None


def _performance(cursor, session_id):
    """Profit, sections and best sellers. Money is without tax and after discounts and returns."""
    from core.sections import NO_SECTION, sale_lines

    lines = sale_lines(cursor, session_id=session_id)
    products = {row["id"]: row["name"] for row in cursor.execute("SELECT id, name FROM products")}
    sections = {
        row["category_id"]: row["name"]
        for row in cursor.execute("SELECT cs.category_id, s.name FROM category_sections cs JOIN sections s ON s.id = cs.section_id")
    }
    by_product, by_section = {}, {}
    for line in lines:
        for groups, key, name in (
            (by_product, line["product_id"], products.get(line["product_id"], "—")),
            (by_section, sections.get(line["category_id"], NO_SECTION), sections.get(line["category_id"], NO_SECTION)),
        ):
            group = groups.setdefault(key, {"name": name, "quantity": 0, "sales": 0, "profit": 0})
            group["quantity"] += line["quantity"]
            group["sales"] += line["revenue"]
            group["profit"] += line["revenue"] - line["cogs"]

    def ranked(groups):
        rows = sorted(groups.values(), key=lambda group: -group["sales"])
        return [{**row, "quantity": round(row["quantity"], 4), "sales": round_amount(row["sales"]), "profit": round_amount(row["profit"])} for row in rows]

    return {
        "net_sales": round_amount(sum(line["revenue"] for line in lines)),
        "profit": round_amount(sum(line["revenue"] - line["cogs"] for line in lines)),
        "top_products": [row for row in ranked(by_product) if row["sales"] > 0][:TOP_PRODUCTS],
        "sections": ranked(by_section),
    }


def _alerts(report):
    alerts = []
    difference = report["difference"] if report["status"] == "CLOSED" else None
    if difference:
        alerts.append(f"{'عجز' if difference < 0 else 'زيادة'} في الدرج: {abs(difference):,.2f}")
    if len({count["counted"] for count in report["counts"]}) > 1:
        alerts.append(f"المبلغ المعدود اتغيّر بعد ما الفرق ظهر. أول عدّ: {report['counts'][0]['counted']:,.2f}")
    if report["opening_difference"]:
        alerts.append(f"رصيد الفتح {'أقل' if report['opening_difference'] < 0 else 'أكتر'} من آخر قفل بـ {abs(report['opening_difference']):,.2f}")
    if report["cancelled_expenses"]:
        alerts.append(f"مصروفات ملغية: {len(report['cancelled_expenses'])} بقيمة {sum(row['amount'] for row in report['cancelled_expenses']):,.2f}")
    if report["returns_count"]:
        alerts.append(f"مرتجعات: {report['returns_count']} بقيمة {report['total_returns']:,.2f}")
    if report["discounts_count"]:
        alerts.append(f"خصومات (عدد الفواتير {report['discounts_count']}) بقيمة {report['total_discounts']:,.2f}")
    if (report["duration_minutes"] or 0) > LONG_SESSION_HOURS * 60:
        alerts.append("الجلسة فضلت مفتوحة أكتر من يوم.")
    return alerts


def session_report(session_id, db_path, include_profit):
    """Everything about one session, or None. Profit figures are only for the manager."""
    from core.cutover import DECIMAL_ACTIVE, current_cutover_state

    summary = calculate_session_summary(session_id, db_path=db_path)
    if summary is None:
        return None
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        users = {row["id"]: row["username"] for row in cursor.execute("SELECT id, username FROM users")}
        session = cursor.execute("SELECT * FROM pos_sessions WHERE id=?", (session_id,)).fetchone()
        sales = cursor.execute("SELECT sale_date, total_amount, discount, tax_amount FROM sales WHERE session_id=?", (session_id,)).fetchall()
        hours = {}
        for sale in sales:
            bucket = hours.setdefault(int(sale["sale_date"][11:13]), {"count": 0, "total": 0})
            bucket["count"] += 1
            bucket["total"] = round_amount(bucket["total"] + sale["total_amount"])
        discounts = [sale["discount"] for sale in sales if (sale["discount"] or 0) > 0]
        previous = _previous_closing(connection, session_id)
        report = {
            **summary,
            "opened_by": users.get(session["opened_by_user_id"]),
            "closed_by": users.get(session["closed_by_user_id"]),
            "closed_by_user_id": session["closed_by_user_id"],
            "duration_minutes": _minutes(session["opened_at"], session["closed_at"] or _now_str()),
            "previous_closing": previous,
            "opening_difference": round_amount(session["opening_balance"] - previous) if previous is not None else None,
            "average_sale": round_amount(summary["total_sales"] / len(sales)) if sales else 0.0,
            "total_discounts": round_amount(sum(discounts)),
            "discounts_count": len(discounts),
            "total_tax": round_amount(sum(sale["tax_amount"] or 0 for sale in sales)),
            "hours": [{"hour": hour, **hours[hour]} for hour in sorted(hours)],
            "movements": _movements(connection, session_id),
            "counts": [
                {"counted": row["counted"], "expected": row["expected"], "created_at": row["created_at"], "username": users.get(row["user_id"])}
                for row in cursor.execute("SELECT * FROM drawer_counts WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
            ],
            "expenses": [
                {key: row[key] for key in ("category", "description", "amount", "payment_method")}
                for row in cursor.execute("SELECT * FROM expenses WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
            ],
            "cancelled_expenses": [
                {**{key: row[key] for key in ("category", "description", "amount", "cancelled_at")}, "cancelled_by": users.get(row["cancelled_by_user_id"])}
                for row in cursor.execute("SELECT * FROM cancelled_expenses WHERE session_id=? ORDER BY cancelled_at", (session_id,)).fetchall()
            ],
            "performance": None,
        }
        # Costs of the decimal system are kept elsewhere, so no profit is shown rather than a wrong one.
        if include_profit and current_cutover_state(db_path) != DECIMAL_ACTIVE:
            report["performance"] = _performance(cursor, session_id)
    finally:
        connection.close()
    report["alerts"] = _alerts(report)
    return report
