import os
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient

from core.db import get_connection, get_returnable_sale_items, get_sale_return_history, init_db, record_sale_return, search_sales
from tests import test_financial_flows as flows


class SalesSearchTests(unittest.TestCase):
    # Reuse the seed and sale helpers without inheriting that suite's tests.
    seed_basic_data = flows.StoreDbTestCase.seed_basic_data
    open_session = flows.StoreDbTestCase.open_session
    record_sale_helper = flows.StoreDbTestCase.record_sale_helper

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "sales.db")
        init_db(self.db_path, seed_sample_data=False)
        self.seed_basic_data()
        self.session_id = self.open_session(0)
        line_a = {"product_id": self.product_a_id, "quantity": 2, "unit_price": 100.0, "subtotal": 200.0}
        line_b = {"product_id": self.product_b_id, "quantity": 1, "unit_price": 80.0, "subtotal": 80.0}
        self.first = self.record_sale_helper(self.session_id, [line_a], customer_id=self.customer_id)
        self.second = self.record_sale_helper(self.session_id, [line_b], payment_method="بطاقة", customer_id=self.generic_customer_id)
        self.third = self.record_sale_helper(self.session_id, [line_a, line_b], customer_id=self.customer_id)
        self.set_date(self.first, "2026-11-30 23:59:59")
        self.set_date(self.second, "2026-12-01 00:00:00")
        self.set_date(self.third, "2026-12-02 10:15:00")

    def set_date(self, sale_id, value):
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sales SET sale_date=? WHERE id=?", (value, sale_id))
        conn.commit()
        conn.close()

    def search(self, **filters):
        ok, result = search_sales(db_path=self.db_path, **filters)
        self.assertTrue(ok, result)
        return result

    def ids(self, **filters):
        return [row["id"] for row in self.search(**filters)["items"]]

    def test_lists_newest_first_with_summary(self):
        result = self.search()
        self.assertEqual([row["id"] for row in result["items"]], [self.third, self.second, self.first])
        self.assertEqual(result["summary"], {"count": 3, "total_amount": 560.0, "returned_amount": 0.0, "net_amount": 560.0})
        third = result["items"][0]
        self.assertEqual((third["line_count"], third["customer_name"], third["return_status"]), (2, "عميل اختبار", "none"))
        self.assertEqual(sorted(result["payment_methods"]), ["بطاقة", "كاش (نقدي)"])

    def test_date_range_is_inclusive_by_calendar_day(self):
        self.assertEqual(self.ids(date_from="2026-12-01", date_to="2026-12-01"), [self.second])
        self.assertEqual(self.ids(date_to="2026-11-30"), [self.first])
        self.assertEqual(self.ids(date_from="2026-12-01"), [self.third, self.second])

    def test_search_by_number_customer_phone_and_product(self):
        self.assertEqual(self.ids(query=f"#{self.second}"), [self.second])
        self.assertEqual(self.ids(query="0551111111"), [self.third, self.first])
        self.assertEqual(self.ids(query="عميل اختبار"), [self.third, self.first])
        self.assertEqual(self.ids(query="sku-b"), [self.third, self.second])
        self.assertEqual(self.ids(query="لا يوجد"), [])

    def test_payment_filter_and_pagination(self):
        self.assertEqual(self.ids(payment_method="بطاقة"), [self.second])
        page = self.search(page=2, page_size=2)
        self.assertEqual(([row["id"] for row in page["items"]], page["pages"], page["summary"]["count"]), ([self.first], 2, 3))

    def test_returns_are_counted_and_filterable(self):
        line = get_returnable_sale_items(self.first, db_path=self.db_path)[0]
        ok, result = record_sale_return(self.first, self.session_id, [{"original_sale_item_id": line["id"], "quantity": 1}], "كاش", reason="تالف", db_path=self.db_path)
        self.assertTrue(ok, result)
        first = next(row for row in self.search()["items"] if row["id"] == self.first)
        self.assertEqual((first["returned_amount"], first["net_amount"], first["return_status"]), (100.0, 100.0, "partial"))
        self.assertEqual(self.ids(returns="with"), [self.first])
        self.assertEqual(self.ids(returns="without"), [self.third, self.second])
        self.assertEqual(self.search()["summary"]["net_amount"], 460.0)
        history = get_sale_return_history(self.first, db_path=self.db_path)["returns"]
        self.assertEqual([(row["total_amount"], row["reason"]) for row in history], [(100.0, "تالف")])

    def test_invalid_filters_are_refused(self):
        self.assertFalse(search_sales(date_from="2026-02-30", db_path=self.db_path)[0])
        self.assertFalse(search_sales(date_from="01/12/2026", db_path=self.db_path)[0])
        ok, message = search_sales(date_from="2026-12-02", date_to="2026-12-01", db_path=self.db_path)
        self.assertEqual((ok, message), (False, "تاريخ البداية بعد تاريخ النهاية."))
        self.assertFalse(search_sales(returns="maybe", db_path=self.db_path)[0])


class SalesApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        os.environ["STORE_DB_PATH"] = os.path.join(self.temp_dir.name, "api.db")
        self.passwords = {"manager": secrets.token_urlsafe(12), "cashier": secrets.token_urlsafe(12)}
        os.environ["STORE_MANAGER_PASSWORD"] = self.passwords["manager"]
        os.environ["STORE_CASHIER_PASSWORD"] = self.passwords["cashier"]
        from api.app import create_app

        self.client = TestClient(create_app())
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def login(self, username):
        response = self.client.post("/api/auth/login", json={"username": username, "password": self.passwords[username]})
        self.assertEqual(response.status_code, 200, response.text)

    def test_manager_can_search_and_bad_dates_are_400(self):
        self.login("manager")
        response = self.client.get("/api/sales", params={"date_from": "2026-12-01", "date_to": "2026-12-31"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["summary"]["count"], len(body["items"]))
        self.assertTrue(all("2026-12-01" <= row["sale_date"] < "2027-01-01" for row in body["items"]))
        self.assertEqual(self.client.get("/api/sales", params={"date_from": "bad"}).status_code, 400)
        self.assertEqual(self.client.get("/api/sales/9999").status_code, 404)

    def test_cashier_cannot_browse_all_invoices(self):
        self.login("cashier")
        self.assertEqual(self.client.get("/api/sales").status_code, 403)
        self.assertEqual(self.client.get("/api/sales/recent").status_code, 200)


if __name__ == "__main__":
    unittest.main()
