import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.db import add_category, get_financial_overview, get_product_units, init_db


class PosSessionTests(unittest.TestCase):
    """Drawer control and the session report, on the legacy stock the shop uses."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "shop.db")
        init_db(self.db_path, seed_sample_data=False)
        self.category = add_category("أكواب", "", db_path=self.db_path)[1]["id"]
        self.passwords = {"manager": secrets.token_urlsafe(16), "cashier": secrets.token_urlsafe(16)}
        patcher = patch.dict(os.environ, {
            "STORE_DB_PATH": self.db_path,
            "STORE_MANAGER_PASSWORD": self.passwords["manager"],
            "STORE_CASHIER_PASSWORD": self.passwords["cashier"],
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager, self.cashier = self.login("manager"), self.login("cashier")
        self.call(self.manager, "PUT", "/api/settings", **{**self.manager.get("/api/settings").json(), "tax_percent": "10"})
        product = {"sku": "CUP1", "name": "كوب", "category_id": self.category, "cost_price": 6, "selling_price": 10, "stock_quantity": 100, "reorder_level": 0}
        self.product = self.call(self.manager, "POST", "/api/products", **product)["id"]
        self.unit = get_product_units(self.product, self.db_path)[0]["id"]

    def login(self, username):
        from api.app import create_app

        client = TestClient(create_app())
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        response = client.post("/api/auth/login", json={"username": username, "password": self.passwords[username]})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    def call(self, client, method, path, status=200, **body):
        response = client.request(method, path, json=body or None)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def sell(self, quantity, payment="كاش (نقدي)", discount=0):
        subtotal, tax = quantity * 10, quantity
        body = {
            "customer_id": None, "discount": discount, "tax_amount": tax, "total_amount": subtotal + tax - discount, "payment_method": payment,
            "items": [{"product_id": self.product, "product_unit_id": self.unit, "quantity": quantity, "unit_price": 10}],
        }
        return self.call(self.cashier, "POST", "/api/pos/sales", **body)

    def close(self, amount, notes="", client=None):
        return self.call(client or self.cashier, "POST", "/api/pos/session/close", actual_balance=amount, notes=notes)

    def report(self, session, client=None, status=200):
        return self.call(client or self.manager, "GET", f"/api/pos/sessions/{session}/report", status)

    def test_a_full_day(self):
        session = self.call(self.cashier, "POST", "/api/pos/session", opening_balance=500)["id"]
        self.sell(10, discount=5)  # 105 cash
        self.sell(2, payment="بطاقة ائتمان")  # 22 card
        move = "/api/pos/session/movements"
        self.call(self.cashier, "POST", move, kind="withdrawal", amount=200, reason="صاحب المحل")
        self.call(self.manager, "POST", move, kind="deposit", amount=50, reason="فكة")
        self.call(self.cashier, "POST", "/api/pos/expenses", category="ضيافة", description="شاي", amount=15)
        cancelled = self.call(self.cashier, "POST", "/api/pos/expenses", category="صيانة", description="غلط", amount=40)["id"]
        self.call(self.cashier, "DELETE", f"/api/pos/expenses/{cancelled}")
        expected = 500 + 105 - 200 + 50 - 15
        self.assertEqual(self.close(expected - 20), {"ok": False, "difference": -20.0})
        self.assertEqual(self.close(expected, notes=""), {"ok": True, "id": session, "difference": 0.0})

        report = self.report(session)
        self.assertEqual((report["expected_cash_balance"], report["difference"], report["total_sales"]), (expected, 0.0, 127.0))
        self.assertEqual((report["opened_by"], report["closed_by"], report["average_sale"]), ("cashier", "cashier", 63.5))
        self.assertEqual([row["username"] for row in report["movements"]], ["cashier", "manager"])
        self.assertEqual([row["counted"] for row in report["counts"]], [expected - 20, expected])
        self.assertEqual([(row["description"], row["cancelled_by"]) for row in report["cancelled_expenses"]], [("غلط", "cashier")])
        self.assertEqual(report["total_expenses"], 15.0)
        self.assertEqual(sum(row["count"] for row in report["hours"]), 2)
        self.assertEqual((report["performance"]["net_sales"], report["performance"]["profit"]), (115.0, 43.0))
        self.assertEqual(report["performance"]["top_products"], [{"name": "كوب", "quantity": 12, "sales": 115.0, "profit": 43.0}])
        self.assertEqual(len(report["alerts"]), 3)  # changed count, cancelled expense, discount
        overview = get_financial_overview(self.db_path)
        self.assertEqual((overview["gross_profit_after_returns"], overview["expenses_total"]), (43.0, 15.0))

    def test_a_difference_needs_a_reason(self):
        session = self.call(self.cashier, "POST", "/api/pos/session", opening_balance=100)["id"]
        self.assertFalse(self.close(90)["ok"])
        self.assertFalse(self.close(90, notes="  ")["ok"])
        self.assertEqual(self.cashier.get("/api/pos/session").json()["session"]["id"], session)
        self.assertEqual(self.close(90, notes="فكة ناقصة")["difference"], -10.0)
        report = self.report(session)
        self.assertEqual((len(report["counts"]), report["closing_notes"]), (1, "فكة ناقصة"))
        self.assertIn("عجز", report["alerts"][0])
        self.assertEqual(self.manager.get("/api/pos/sessions").json()[0]["balance_difference"], -10.0)

    def test_opening_is_compared_with_the_last_closing(self):
        self.call(self.cashier, "POST", "/api/pos/session", opening_balance=100)
        self.close(100)
        self.assertEqual(
            self.call(self.cashier, "POST", "/api/pos/session", opening_balance=60),
            {"ok": False, "previous_closing": 100.0, "difference": -40.0},
        )
        self.assertIsNone(self.cashier.get("/api/pos/session").json()["session"])
        session = self.call(self.cashier, "POST", "/api/pos/session", opening_balance=60, confirmed=True)["id"]
        self.assertEqual(self.report(session)["opening_difference"], -40.0)
        self.close(60)
        self.assertTrue(self.call(self.cashier, "POST", "/api/pos/session", opening_balance=60)["ok"])

    def test_a_return_belongs_to_the_session_that_refunded_it(self):
        self.call(self.cashier, "POST", "/api/pos/session", opening_balance=0)
        sale = self.sell(10)["id"]
        self.close(110)
        session = self.call(self.cashier, "POST", "/api/pos/session", opening_balance=110)["id"]
        line = self.cashier.get(f"/api/pos/returns/lookup/{sale}").json()["items"][0]["id"]
        self.call(self.cashier, "POST", "/api/pos/returns", original_sale_id=sale, refund_method="كاش", items=[{"original_sale_item_id": line, "quantity": 5}])
        report = self.report(session)
        self.assertEqual((report["cash_returns"], report["expected_cash_balance"], report["performance"]["profit"]), (55.0, 55.0, -20.0))
        self.assertEqual(report["performance"]["top_products"], [])

    def test_what_a_cashier_may_see(self):
        session = self.call(self.cashier, "POST", "/api/pos/session", opening_balance=100)["id"]
        self.assertIsNone(self.cashier.get("/api/pos/session").json()["summary"])
        self.assertIsNone(self.cashier.get("/api/dashboard/summary").json()["current_session_expected_cash"])
        self.assertEqual(self.manager.get("/api/dashboard/summary").json()["current_session_expected_cash"], 100.0)
        self.report(session, self.cashier, 403)
        self.call(self.cashier, "GET", "/api/pos/sessions", 403)
        self.call(self.cashier, "GET", f"/api/pos/sessions/{session}/summary", 403)
        self.close(100)
        self.assertIsNone(self.report(session, self.cashier)["performance"])
        self.call(self.cashier, "GET", f"/api/pos/sessions/{session}/expenses", 400)
        other = self.call(self.manager, "POST", "/api/pos/session", opening_balance=100)["id"]
        self.close(100, client=self.manager)
        self.report(other, self.cashier, 403)
        self.report(999, status=404)

    def test_wrong_movements_are_refused(self):
        move = "/api/pos/session/movements"
        self.call(self.cashier, "POST", move, 400, kind="withdrawal", amount=5, reason="بدون جلسة")
        self.call(self.cashier, "POST", "/api/pos/session", opening_balance=100)
        for body in ({"kind": "other", "amount": 5, "reason": "س"}, {"kind": "deposit", "amount": 0, "reason": "س"}, {"kind": "deposit", "amount": 5, "reason": " "}):
            self.call(self.cashier, "POST", move, 400, **body)
        self.assertEqual(self.cashier.get(move).json(), [])


if __name__ == "__main__":
    unittest.main()
