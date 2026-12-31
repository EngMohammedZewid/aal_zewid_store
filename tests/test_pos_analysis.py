import sqlite3
from datetime import date, timedelta

from core.db import get_product_units
from core.pos_analysis import pos_analysis
from tests.test_pos_sessions import PosSessionTests as _Shop


class PosAnalysisTests(_Shop):
    """The manager's analysis over a period, on the legacy stock the shop uses."""

    def setUp(self):
        super().setUp()
        self.today = date.today()

    def open(self, opening, **body):
        return self.call(self.cashier, "POST", "/api/pos/session", opening_balance=opening, **body)["id"]

    def execute(self, sql, *params):
        connection = sqlite3.connect(self.db_path)
        connection.execute(sql, params)
        connection.commit()
        connection.close()

    def analysis(self, date_from=None, date_to=None):
        return pos_analysis(self.db_path, date_from and date_from.isoformat(), date_to and date_to.isoformat())

    def move_back(self, session, days):
        """Pretend a whole session happened some days ago."""
        shift = f"-{days} days"
        self.execute("UPDATE sales SET sale_date=datetime(sale_date, ?) WHERE session_id=?", shift, session)
        self.execute("UPDATE sale_returns SET return_date=datetime(return_date, ?) WHERE session_id=?", shift, session)
        self.execute("UPDATE pos_sessions SET opened_at=datetime(opened_at, ?), closed_at=datetime(closed_at, ?) WHERE id=?", shift, shift, session)

    def test_totals_match_the_session_report(self):
        session = self.open(100)
        self.sell(10, discount=5)
        sale = self.sell(2, payment="بطاقة ائتمان")["id"]
        item = self.cashier.get(f"/api/pos/returns/lookup/{sale}").json()["items"][0]
        self.call(self.cashier, "POST", "/api/pos/returns", original_sale_id=sale, refund_method="كاش", items=[{"original_sale_item_id": item["id"], "quantity": 1}])
        self.close(180, notes="فكة")
        report, result = self.report(session), self.analysis(self.today, self.today)
        totals = result["totals"]
        self.assertEqual((totals["sales"], totals["sales_count"], totals["average_sale"]), (report["total_sales"], 2, report["average_sale"]))
        self.assertEqual((totals["returns"], totals["discounts"]), (report["total_returns"], 5.0))
        self.assertEqual(totals["profit"], report["performance"]["profit"])
        self.assertEqual((totals["shortage"], totals["surplus"], totals["exact_sessions"]), (-report["difference"], 0.0, 0))
        self.assertEqual([(row["username"], row["sales_count"], row["shortages"]) for row in result["cashiers"]], [("cashier", 2, 1)])
        self.assertEqual([(row["id"], row["flags"]) for row in result["sessions"]], [(session, ["عجز"])])
        self.assertEqual(sum(row["count"] for row in result["hours"]), 2)
        self.assertEqual([(row["days"], row["average"]) for row in result["weekdays"]], [(1, 127.0)])

    def test_a_period_is_compared_with_the_one_before_it(self):
        old = self.open(0)
        self.sell(5)
        self.close(55)
        self.move_back(old, 3)
        self.open(55)
        self.sell(10)
        self.close(165)
        result = self.analysis(self.today - timedelta(days=1), self.today)
        self.assertEqual((result["totals"]["sales"], result["previous"]["sales"], result["previous"]["sessions"]), (110.0, 55.0, 1))
        self.assertEqual((result["previous"]["date_from"], result["previous"]["date_to"]), ((self.today - timedelta(days=3)).isoformat(), (self.today - timedelta(days=2)).isoformat()))
        self.assertEqual([point["sales"] for point in result["over_time"]["points"]], [0.0, 110.0])
        everything = self.analysis()
        self.assertIsNone(everything["previous"])
        self.assertEqual([point["sales"] for point in everything["over_time"]["points"]], [55.0, 0.0, 0.0, 110.0])

    def test_a_long_session_shows_on_each_day_but_its_difference_only_when_closed(self):
        session = self.open(100)
        self.close(90, notes="فكة")
        self.execute("UPDATE pos_sessions SET opened_at=datetime(opened_at, '-2 days') WHERE id=?", session)
        yesterday = self.today - timedelta(days=1)
        self.assertEqual([(row["id"], row["flags"]) for row in self.analysis(yesterday, yesterday)["sessions"]], [(session, ["عجز", "أكتر من يوم"])])
        self.assertEqual(self.analysis(yesterday, yesterday)["totals"]["shortage"], 0.0)
        self.assertEqual(self.analysis(self.today, self.today)["totals"]["shortage"], 10.0)

    def test_alerts_need_a_habit(self):
        self.open(100)
        self.close(90, notes="فكة")
        self.open(90)
        self.close(80, notes="فكة")
        self.assertEqual(self.analysis()["alerts"], [])
        self.open(80)
        self.close(70, notes="فكة")
        alerts = self.analysis()["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertIn("عجز متكرر مع cashier: 3 جلسات من 3، بإجمالي 30.00", alerts[0])

    def test_a_product_sold_below_cost_is_flagged(self):
        self.open(0)
        self.sell(1)
        self.assertEqual(self.analysis()["alerts"], [])
        body = {"sku": "CUP2", "name": "كوب غالي", "category_id": self.category, "cost_price": 12, "selling_price": 10, "stock_quantity": 9, "reorder_level": 0}
        self.product = self.call(self.manager, "POST", "/api/products", **body)["id"]
        self.unit = get_product_units(self.product, self.db_path)[0]["id"]
        self.sell(2)
        alerts = self.analysis()["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertIn("كوب غالي (4.00)", alerts[0])

    def test_empty_shop_bad_dates_and_cashiers(self):
        result = self.manager.get("/api/analytics/pos").json()
        self.assertEqual((result["totals"]["sales"], result["sessions"], result["over_time"]["points"]), (0.0, [], []))
        self.assertEqual(self.manager.get("/api/analytics/pos?date_from=2026-02-02&date_to=2026-02-01").status_code, 400)
        self.assertEqual(self.cashier.get("/api/analytics/pos").status_code, 403)


# Only the helpers are shared; the inherited tests already run in their own file.
for _name in [name for name in dir(_Shop) if name.startswith("test_")]:
    setattr(PosAnalysisTests, _name, None)
del _Shop
