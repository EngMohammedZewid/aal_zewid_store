import os
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient

from core.db import add_expense, get_connection, get_financial_overview, get_returnable_sale_items, init_db, record_sale_return
from tests import test_financial_flows as flows


class ProfitReportTests(unittest.TestCase):
    """Product A costs 60 a piece and B costs 40. A is sold by the 12-piece carton."""

    seed_basic_data = flows.StoreDbTestCase.seed_basic_data
    open_session = flows.StoreDbTestCase.open_session
    record_sale_helper = flows.StoreDbTestCase.record_sale_helper

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "profit.db")
        init_db(self.db_path, seed_sample_data=False)
        self.seed_basic_data()
        self.session_id = self.open_session(0)
        cartons = {"product_id": self.product_a_id, "unit_name": "Carton", "pieces_per_unit": 12, "quantity": 2, "unit_price": 1000.0, "subtotal": 2000.0}
        pieces = {"product_id": self.product_b_id, "quantity": 2, "unit_price": 80.0, "subtotal": 160.0}
        self.carton_sale = self.record_sale_helper(self.session_id, [cartons], tax_amount=160.0)
        self.piece_sale = self.record_sale_helper(self.session_id, [pieces], tax_amount=12.8)
        line = get_returnable_sale_items(self.carton_sale, db_path=self.db_path)[0]
        ok, self.return_id = record_sale_return(self.carton_sale, self.session_id, [{"original_sale_item_id": line["id"], "quantity": 1}], "كاش", db_path=self.db_path)
        self.assertTrue(ok, self.return_id)
        ok, expense_id = add_expense(self.session_id, "إيجار", "إيجار", 50, db_path=self.db_path)
        self.assertTrue(ok, expense_id)
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sales SET sale_date='2026-11-30 10:00:00' WHERE id=?", (self.carton_sale,))
        conn.execute("UPDATE sales SET sale_date='2026-12-01 09:00:00' WHERE id=?", (self.piece_sale,))
        conn.execute("UPDATE sale_returns SET return_date='2026-11-30 12:00:00' WHERE id=?", (self.return_id,))
        conn.execute("UPDATE expenses SET expense_date='2026-11-30 18:00:00'")
        conn.commit()
        conn.close()

    def overview(self, **period):
        return get_financial_overview(db_path=self.db_path, **period)

    def test_cost_counts_base_pieces_and_tax_is_not_profit(self):
        result = self.overview()
        self.assertEqual(result["gross_sales"], 2160.0)
        self.assertEqual(result["tax_collected"], 92.8)
        self.assertEqual(result["returns_total"], 1000.0)
        self.assertEqual(result["net_sales"], 1160.0)
        # 24 pieces of A at 60 plus 2 pieces of B at 40, then one carton (12 x 60) back.
        self.assertEqual((result["gross_cogs"], result["returned_cogs"], result["net_cogs"]), (1520.0, 720.0, 800.0))
        self.assertEqual(result["gross_profit_after_returns"], 360.0)
        self.assertEqual((result["expenses_total"], result["operating_result"]), (50.0, 310.0))
        self.assertEqual(result["profit_margin"], 31.03)

    def test_period_uses_sale_return_and_expense_dates(self):
        first = self.overview(date_from="2026-11-30", date_to="2026-11-30")
        self.assertEqual(
            (first["net_sales"], first["net_cogs"], first["gross_profit_after_returns"], first["tax_collected"], first["operating_result"]),
            (1000.0, 720.0, 280.0, 80.0, 230.0),
        )
        second = self.overview(date_from="2026-12-01")
        self.assertEqual(
            (second["net_sales"], second["net_cogs"], second["gross_profit_after_returns"], second["tax_collected"], second["expenses_total"]),
            (160.0, 80.0, 80.0, 12.8, 0.0),
        )
        self.assertEqual(self.overview(date_to="2026-11-29")["gross_sales"], 0.0)

    def test_invalid_period_is_refused(self):
        with self.assertRaisesRegex(ValueError, "تاريخ البداية بعد"):
            self.overview(date_from="2026-12-02", date_to="2026-12-01")
        with self.assertRaises(ValueError):
            self.overview(date_from="30/11/2026")

    def test_rows_without_base_quantity_use_pieces_per_unit(self):
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sale_items SET base_quantity=0")
        conn.commit()
        conn.close()
        self.assertEqual(self.overview()["net_cogs"], 800.0)


class ProfitApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        os.environ["STORE_DB_PATH"] = os.path.join(self.temp_dir.name, "api.db")
        password = secrets.token_urlsafe(12)
        os.environ["STORE_MANAGER_PASSWORD"] = password
        os.environ["STORE_CASHIER_PASSWORD"] = secrets.token_urlsafe(12)
        from api.app import create_app

        self.client = TestClient(create_app())
        self.client.__enter__()
        response = self.client.post("/api/auth/login", json={"username": "manager", "password": password})
        self.assertEqual(response.status_code, 200, response.text)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_overview_accepts_a_period_and_rejects_bad_dates(self):
        response = self.client.get("/api/analytics/overview", params={"date_from": "2026-12-01", "date_to": "2026-12-31"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("tax_collected", response.json())
        bad = self.client.get("/api/analytics/overview", params={"date_from": "2026-12-31", "date_to": "2026-12-01"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("تاريخ البداية", bad.json()["detail"])


if __name__ == "__main__":
    unittest.main()
