"""Point-of-sale analysis over a period, for the manager.

Sales and discounts count on the sale date and returns on the return date. Money
includes tax, as in the session report, except the profit. A drawer difference
counts on the day its session was closed.
"""

from datetime import date, datetime, timedelta

from core.db import financial_period_bounds, get_connection, period_sql, round_amount
from core.pos_sessions import LONG_SESSION_HOURS, _minutes

UNKNOWN_USER = "غير معروف"
MONTHLY_AFTER_DAYS = 92
# A cashier is flagged only after a habit shows, not after one unusual invoice.
REPEATED_SHORTAGES = 3
REPEATED_RECOUNTS = 2
MIN_FLAGGED_DOCUMENTS = 5
HIGH_RATE_TIMES = 2


def _percent(part, whole):
    return round(100 * part / whole, 1) if whole else 0.0


def _rows(connection, sql, params=()):
    return [dict(row) for row in connection.execute(sql, params)]


def _returns(connection, bounds):
    where, params = period_sql("r.return_date", bounds)
    rows = _rows(connection, f"SELECT r.total_amount, r.user_id FROM sale_returns r WHERE {where}", params)
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(phase4_customer_returns)")}
    if "session_id" in columns:
        user = "r.user_id" if "user_id" in columns else "NULL"
        rows += _rows(connection, f"SELECT r.total_amount, {user} AS user_id FROM phase4_customer_returns r WHERE {where}", params)
    return [{**row, "total_amount": float(row["total_amount"])} for row in rows]


def _closed_in(session, bounds):
    start, end = bounds
    return session["status"] == "CLOSED" and (not start or session["closed_at"] >= start) and (not end or session["closed_at"] < end)


def _sessions(connection, bounds):
    """Sessions open at any moment of the period, newest first."""
    start, end = bounds
    rows = _rows(
        connection,
        """
        SELECT s.id, s.opened_at, s.closed_at, s.status, s.opening_balance, s.actual_closing_balance, s.balance_difference,
               s.closing_notes, s.opened_by_user_id, s.closed_by_user_id, o.username AS opened_by, c.username AS closed_by,
               (SELECT COUNT(*) FROM sales WHERE session_id = s.id) AS sales_count,
               (SELECT COALESCE(SUM(total_amount), 0) FROM sales WHERE session_id = s.id) AS total_sales,
               (SELECT COUNT(DISTINCT counted) FROM drawer_counts WHERE session_id = s.id) AS counts,
               (SELECT COUNT(*) FROM cancelled_expenses WHERE session_id = s.id) AS cancelled_expenses
        FROM pos_sessions s
        LEFT JOIN users o ON o.id = s.opened_by_user_id
        LEFT JOIN users c ON c.id = s.closed_by_user_id
        ORDER BY s.id
        """,
    )
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    previous = None
    for row in rows:
        row["duration_minutes"] = _minutes(row["opened_at"], row["closed_at"] or now)
        row["total_sales"] = round_amount(row["total_sales"])
        row["difference"] = round_amount(row["balance_difference"] or 0) + 0.0 if row["status"] == "CLOSED" else None
        row["opening_difference"] = round_amount(row["opening_balance"] - previous) + 0.0 if previous is not None else 0.0
        if row["status"] == "CLOSED" and row["actual_closing_balance"] is not None:
            previous = row["actual_closing_balance"]
        row["flags"] = _flags(row)
    return [row for row in reversed(rows) if (not end or row["opened_at"] < end) and (not start or not row["closed_at"] or row["closed_at"] >= start)]


def _flags(session):
    flags = []
    if session["difference"]:
        flags.append("عجز" if session["difference"] < 0 else "زيادة")
    if session["counts"] > 1:
        flags.append("العدّ اتغيّر")
    if session["opening_difference"]:
        flags.append("رصيد الفتح مختلف")
    if session["cancelled_expenses"]:
        flags.append("مصروف ملغي")
    if (session["duration_minutes"] or 0) > LONG_SESSION_HOURS * 60:
        flags.append("أكتر من يوم")
    return flags


def _sale_lines(connection, bounds, with_profit):
    from core.sections import sale_lines

    return sale_lines(connection.cursor(), bounds) if with_profit else None


def _losing_products(connection, lines):
    """Products sold for less than they cost, worst first. Usually a wrong cost price."""
    profit = {}
    for line in lines or ():
        if line["quantity"] > 0:
            profit[line["product_id"]] = profit.get(line["product_id"], 0) + line["revenue"] - line["cogs"]
    losing = sorted((value, key) for key, value in profit.items() if round_amount(value) < 0)
    names = {row["id"]: row["name"] for row in connection.execute("SELECT id, name FROM products")}
    return [{"name": names.get(key, "—"), "loss": round_amount(-value)} for value, key in losing]


def _totals(bounds, sales, returns, sessions, lines):
    total = sum(row["total_amount"] for row in sales)
    discounts = sum(row["discount"] for row in sales)
    returned = sum(row["total_amount"] for row in returns)
    differences = [row["difference"] for row in sessions if _closed_in(row, bounds)]
    totals = {
        "sales": round_amount(total),
        "sales_count": len(sales),
        "average_sale": round_amount(total / len(sales)) if sales else 0.0,
        "discounts": round_amount(discounts),
        "discounts_percent": _percent(discounts, total + discounts),
        "returns": round_amount(returned),
        "returns_count": len(returns),
        "returns_percent": _percent(returned, total),
        "sessions": len(sessions),
        "closed_sessions": len(differences),
        "exact_sessions": sum(1 for value in differences if not value),
        "shortage": round_amount(-sum(value for value in differences if value < 0)) + 0.0,
        "surplus": round_amount(sum(value for value in differences if value > 0)) + 0.0,
        "profit": None,
    }
    if lines is not None:
        totals["profit"] = round_amount(sum(line["revenue"] - line["cogs"] for line in lines)) + 0.0
    return totals


def _sales(connection, bounds):
    where, params = period_sql("sale_date", bounds)
    return _rows(connection, f"SELECT sale_date, total_amount, COALESCE(discount, 0) AS discount, user_id FROM sales WHERE {where}", params)


def _over_time(sales, first, last):
    """Sales per day, or per month over a long period. Days without sales show as zero."""
    monthly = (last - first).days + 1 > MONTHLY_AFTER_DAYS
    size = 7 if monthly else 10
    buckets, day = {}, first
    while day <= last:
        buckets.setdefault(day.isoformat()[:size], {"sales": 0.0, "count": 0})
        day += timedelta(days=1)
    for sale in sales:
        bucket = buckets.setdefault(sale["sale_date"][:size], {"sales": 0.0, "count": 0})
        bucket["sales"] += sale["total_amount"]
        bucket["count"] += 1
    return {"unit": "month" if monthly else "day", "points": [{"label": key, "sales": round_amount(buckets[key]["sales"]), "count": buckets[key]["count"]} for key in sorted(buckets)]}


def _rhythm(sales):
    """Average invoices per hour and average sales per weekday, over the days that had sales."""
    days = {sale["sale_date"][:10] for sale in sales}
    hours, weekdays = {}, {}
    for sale in sales:
        hour = hours.setdefault(int(sale["sale_date"][11:13]), {"count": 0, "sales": 0.0})
        hour["count"] += 1
        hour["sales"] += sale["total_amount"]
        weekday = date.fromisoformat(sale["sale_date"][:10]).weekday()
        weekdays[weekday] = weekdays.get(weekday, 0.0) + sale["total_amount"]
    open_days = {}
    for day in days:
        weekday = date.fromisoformat(day).weekday()
        open_days[weekday] = open_days.get(weekday, 0) + 1
    return {
        "active_days": len(days),
        "hours": [
            {"hour": hour, "count": hours.get(hour, {"count": 0})["count"], "average": round(hours[hour]["count"] / len(days), 1) if hour in hours else 0.0, "sales": round_amount(hours[hour]["sales"]) if hour in hours else 0.0}
            for hour in (range(min(hours), max(hours) + 1) if hours else ())
        ],
        # The week starts on Saturday. Monday is 0 in Python.
        "weekdays": [{"weekday": day, "days": open_days[day], "average": round_amount(weekdays[day] / open_days[day])} for day in (5, 6, 0, 1, 2, 3, 4) if day in weekdays],
    }


def _cashiers(connection, bounds, sales, returns, sessions):
    names = {row["id"]: row["username"] for row in connection.execute("SELECT id, username FROM users")}
    people = {}

    def person(user_id):
        key = user_id if user_id in names else None
        return people.setdefault(key, {
            "username": names.get(key, UNKNOWN_USER), "sales": 0.0, "sales_count": 0, "discounts": 0.0, "discounts_count": 0,
            "returns": 0.0, "returns_count": 0, "closed_sessions": 0, "shortages": 0, "shortage": 0.0, "surplus": 0.0, "recounts": 0,
        })

    for sale in sales:
        row = person(sale["user_id"])
        row["sales"] += sale["total_amount"]
        row["sales_count"] += 1
        row["discounts"] += sale["discount"]
        row["discounts_count"] += sale["discount"] > 0
    for item in returns:
        row = person(item["user_id"])
        row["returns"] += item["total_amount"]
        row["returns_count"] += 1
    for session in sessions:
        if not _closed_in(session, bounds):
            continue
        row = person(session["closed_by_user_id"])
        row["closed_sessions"] += 1
        row["shortages"] += session["difference"] < 0
        row["shortage"] += max(0, -session["difference"])
        row["surplus"] += max(0, session["difference"])
        row["recounts"] += session["counts"] > 1
    for row in people.values():
        for key in ("sales", "discounts", "returns", "shortage", "surplus"):
            row[key] = round_amount(row[key]) + 0.0
        row["average_sale"] = round_amount(row["sales"] / row["sales_count"]) if row["sales_count"] else 0.0
        row["discounts_percent"] = _percent(row["discounts"], row["sales"] + row["discounts"])
        row["returns_percent"] = _percent(row["returns"], row["sales"])
    return sorted(people.values(), key=lambda row: -row["sales"])


def _alerts(cashiers, sessions, losing):
    alerts = []
    if losing:
        names = "، ".join(f"{row['name']} ({row['loss']:,.2f})" for row in losing[:3])
        alerts.append(f"منتجات اتباعت بأقل من تكلفتها، راجع سعر التكلفة: {names}{f' و{len(losing) - 3} غيرها' if len(losing) > 3 else ''}")
    for row in cashiers:
        name = row["username"]
        if row["shortages"] >= REPEATED_SHORTAGES:
            alerts.append(f"عجز متكرر مع {name}: {row['shortages']} جلسات من {row['closed_sessions']}، بإجمالي {row['shortage']:,.2f}")
        if row["recounts"] >= REPEATED_RECOUNTS:
            alerts.append(f"المبلغ المعدود اتغيّر بعد ما الفرق ظهر مع {name}: {row['recounts']} جلسات")
        others = [other for other in cashiers if other is not row]
        for part, count, label, base in (("discounts", "discounts_count", "خصومات", lambda r: r["sales"] + r["discounts"]), ("returns", "returns_count", "مرتجعات", lambda r: r["sales"])):
            rate = _percent(row[part], base(row))
            usual = _percent(sum(other[part] for other in others), sum(base(other) for other in others))
            if row[count] >= MIN_FLAGGED_DOCUMENTS and any(other["sales_count"] for other in others) and rate > HIGH_RATE_TIMES * usual:
                alerts.append(f"{label} مسجلة باسم {name} أعلى من الباقي: {rate}% من المبيعات، والباقي {usual}%")
    for flag, label in (("رصيد الفتح مختلف", "جلسات رصيد فتحها مختلف عن آخر قفل"), ("مصروف ملغي", "جلسات فيها مصروف ملغي"), ("أكتر من يوم", "جلسات فضلت مفتوحة أكتر من يوم")):
        found = [str(row['id']) for row in sessions if flag in row["flags"]]
        if found:
            alerts.append(f"{label}: {'، '.join(found[:5])}{f' و{len(found) - 5} غيرها' if len(found) > 5 else ''}")
    return alerts


def _previous_period(bounds):
    """The period of the same length just before this one. None for an open-ended period."""
    if not all(bounds):
        return None
    start, end = (datetime.strptime(value, "%Y-%m-%d %H:%M:%S") for value in bounds)
    return (start - (end - start)).strftime("%Y-%m-%d %H:%M:%S"), bounds[0]


def pos_analysis(db_path, date_from=None, date_to=None):
    from core.cutover import DECIMAL_ACTIVE, current_cutover_state

    ok, bounds = financial_period_bounds(date_from, date_to)
    if not ok:
        raise ValueError(bounds)
    # Costs of the decimal system are kept elsewhere, so no profit is shown rather than a wrong one.
    with_profit = current_cutover_state(db_path) != DECIMAL_ACTIVE
    connection = get_connection(db_path)
    try:
        sales, returns, sessions = _sales(connection, bounds), _returns(connection, bounds), _sessions(connection, bounds)
        before, previous = _previous_period(bounds), None
        if before:
            old_sales = _sales(connection, before)
            if old_sales:
                last = datetime.strptime(before[1], "%Y-%m-%d %H:%M:%S") - timedelta(days=1)
                previous = {"date_from": before[0][:10], "date_to": last.date().isoformat(), **_totals(before, old_sales, _returns(connection, before), _sessions(connection, before), _sale_lines(connection, before, with_profit))}
        cashiers = _cashiers(connection, bounds, sales, returns, sessions)
        lines = _sale_lines(connection, bounds, with_profit)
        totals, losing = _totals(bounds, sales, returns, sessions, lines), _losing_products(connection, lines)
    finally:
        connection.close()
    dates = [date.fromisoformat(row["sale_date"][:10]) for row in sales]
    first = date.fromisoformat(bounds[0][:10]) if bounds[0] else min(dates, default=date.today())
    last = date.fromisoformat(bounds[1][:10]) - timedelta(days=1) if bounds[1] else max(dates, default=date.today())
    if dates:  # A period typed far past the data does not draw years of zeros.
        first, last = max(first, min(dates) if (min(dates) - first).days > MONTHLY_AFTER_DAYS else first), min(last, max(max(dates), date.today()))
    return {
        "totals": totals,
        "previous": previous,
        "over_time": _over_time(sales, first, last) if dates else {"unit": "day", "points": []},
        **_rhythm(sales),
        "cashiers": cashiers,
        "sessions": [
            {key: row[key] for key in ("id", "opened_at", "closed_at", "status", "opened_by", "closed_by", "duration_minutes", "sales_count", "total_sales", "difference", "closing_notes", "flags")}
            for row in sessions
        ],
        "alerts": _alerts(cashiers, sessions, losing),
    }
