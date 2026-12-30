import os
import secrets
import sqlite3
import tempfile
import unittest
from io import BytesIO
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from core.db import add_category, add_supplier, get_active_pos_session, get_financial_overview, get_low_stock_products, get_product_units, init_db, open_pos_session, record_sale, record_sale_return
from core.product_import import COLUMNS, DATA_SHEET, apply_import, build_workbook, preview_import


class InvestorTests(unittest.TestCase):
    """Sections, services and investor accounts on the legacy stock the shop uses."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "shop.db")
        init_db(self.db_path, seed_sample_data=False)
        self.packaging = add_category("أكواب", "", db_path=self.db_path)[1]["id"]
        self.printing = add_category("تصوير", "", db_path=self.db_path)[1]["id"]
        add_supplier("مورد", "", "1", "", "", db_path=self.db_path)
        self.passwords = {"manager": secrets.token_urlsafe(16), "cashier": secrets.token_urlsafe(16)}
        patcher = patch.dict(os.environ, {
            "STORE_DB_PATH": self.db_path,
            "STORE_MANAGER_PASSWORD": self.passwords["manager"],
            "STORE_CASHIER_PASSWORD": self.passwords["cashier"],
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.login("manager")
        self.ahmed = self.call("POST", "/api/investors", name="أحمد", profit_percent="50")["id"]
        self.call("POST", f"/api/investors/{self.ahmed}/entries", kind="deposit", amount="20000")

    def login(self, username):
        from api.app import create_app

        client = TestClient(create_app())
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        response = client.post("/api/auth/login", json={"username": username, "password": self.passwords[username]})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    def call(self, method, path, status=200, **body):
        response = self.client.request(method, path, json=body or None)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def add(self, sku, cost, price, stock=0, category=None, **extras):
        body = {"sku": sku, "name": sku, "category_id": category or self.packaging, "cost_price": cost, "selling_price": price, "stock_quantity": stock, "reorder_level": 0, **extras}
        return self.call("POST", "/api/products", **body)["id"]

    def edit(self, product_id, status=200, **changes):
        product = self.product(product_id)
        body = {key: product[key] for key in ("sku", "name", "category_id", "cost_price", "selling_price", "stock_quantity", "reorder_level")}
        return self.call("PUT", f"/api/products/{product_id}", status, **{**body, **changes})

    def product(self, product_id):
        return next(row for row in self.client.get("/api/products").json() if row["id"] == product_id)

    def sell(self, *lines, discount=0, tax=0):
        items = [
            {"product_id": product, "product_unit_id": get_product_units(product, self.db_path)[0]["id"], "quantity": quantity, "unit_price": price, "subtotal": quantity * price}
            for product, quantity, price in lines
        ]
        total = sum(item["subtotal"] for item in items) + tax - discount
        ok, result = record_sale(None, items, total, discount, tax, "نقداً", db_path=self.db_path)
        self.assertTrue(ok, result)
        connection = sqlite3.connect(self.db_path)
        try:
            sale = connection.execute("SELECT MAX(id) FROM sales").fetchone()[0]
            return sale, [row[0] for row in connection.execute("SELECT id FROM sale_items WHERE sale_id=? ORDER BY id", (sale,))]
        finally:
            connection.close()

    def give_back(self, sale, item, quantity):
        session = get_active_pos_session(self.db_path)
        if session is None:
            self.assertTrue(open_pos_session(100000, db_path=self.db_path)[0])
            session = get_active_pos_session(self.db_path)
        ok, result = record_sale_return(sale, session["id"], [{"original_sale_item_id": item, "quantity": quantity}], "نقداً", reason="عيب", db_path=self.db_path)
        self.assertTrue(ok, result)

    def account(self, investor=None):
        return self.call("GET", f"/api/investors/{investor or self.ahmed}")["account"]

    def check(self, **expected):
        account = self.account()
        self.assertEqual({key: account[key] for key in expected}, expected)

    def test_the_agreed_example(self):
        cup = self.add("CUP", 6, 8, stock=3000, investor_id=self.ahmed)
        own = self.add("OWN", 6, 8, stock=100)
        self.sell((cup, 1000, 8), (own, 10, 8))
        self.check(goods_in=18000, net_sales=8000, net_cogs=6000, profit=2000, investor_profit=1000, shop_profit=1000, goods_now=12000, capital_cash=8000, profit_due=1000, total_due=21000)
        self.call("POST", f"/api/investors/{self.ahmed}/entries", kind="profit_payment", amount="400")
        self.call("POST", f"/api/investors/{self.ahmed}/entries", kind="capital_return", amount="3000")
        self.check(profit_due=600, capital_cash=5000, total_due=17600)

    def test_past_profit_does_not_follow_later_changes(self):
        cup = self.add("CUP", 6, 8, stock=100, investor_id=self.ahmed)
        sara = self.call("POST", "/api/investors", name="سارة", profit_percent="30")["id"]
        self.sell((cup, 10, 8))
        self.edit(cup, cost_price=7)
        self.call("PUT", f"/api/investors/{self.ahmed}", name="أحمد", profit_percent="10")
        self.check(profit=20, investor_profit=10, goods_now=630, capital_cash=20000 - 600 - 90 + 60)
        self.assertEqual(get_financial_overview(self.db_path)["net_cogs"], 60)
        self.edit(cup, investor_id=sara)
        self.sell((cup, 10, 8))
        self.check(profit=20, goods_now=0, goods_in=60, capital_cash=20000)
        other = self.account(sara)
        self.assertEqual((other["net_sales"], other["profit"], other["investor_profit"], other["goods_now"]), (80, 10, 3, 560))

    def test_discount_and_tax_are_not_profit_and_returns_reverse_it(self):
        cup = self.add("CUP", 6, 10, stock=100, investor_id=self.ahmed)
        own = self.add("OWN", 6, 10, stock=100)
        sale, items = self.sell((cup, 10, 10), (own, 10, 10), discount=20, tax=16)
        self.check(net_sales=90, net_cogs=60, investor_profit=15)
        self.edit(cup, cost_price=9)
        self.give_back(sale, items[0], 4)
        self.check(net_sales=54, net_cogs=36, investor_profit=9)
        self.give_back(sale, items[0], 6)
        self.check(net_sales=0, net_cogs=0, investor_profit=0, capital_cash=20000 - 600 - 270)
        self.assertEqual(self.product(cup)["stock_quantity"], 100)
        self.assertEqual(self.call("GET", f"/api/investors/{self.ahmed}")["products"][0]["stock"], 100)

    def test_a_return_after_the_product_changed_owner(self):
        cup = self.add("CUP", 6, 8, stock=10, investor_id=self.ahmed)
        sale, items = self.sell((cup, 10, 8))
        self.edit(cup, investor_id=None)
        self.give_back(sale, items[0], 10)
        self.check(net_sales=0, goods_now=0, capital_cash=20000, total_due=20000)
        self.assertEqual(self.product(cup)["stock_quantity"], 10)

    def test_purchases_join_the_goods_at_their_average_cost(self):
        cup = self.add("CUP", 1, 3, investor_id=self.ahmed)
        for quantity, cost in ((100, "1"), (100, "2")):
            unit = get_product_units(cup, self.db_path)[0]["id"]
            order = self.call("POST", "/api/purchase-orders/decimal", supplier_id=1, items=[{"product_id": cup, "purchase_unit_id": unit, "quantity": str(quantity), "conversion_factor": "1", "purchase_unit_cost": cost}])
            self.call("POST", f"/api/purchase-orders/{order['purchase_order_id']}/receive")
        self.check(goods_in=300, goods_now=300)
        self.sell((cup, 100, 3))
        self.check(net_cogs=150, goods_now=150, investor_profit=75)
        self.sell((cup, 100, 3))
        self.check(net_cogs=300, goods_now=0)

    def test_stock_counts_do_not_change_what_the_investor_is_owed(self):
        cup = self.add("CUP", 5, 8, stock=100, investor_id=self.ahmed)
        for count in (90, 120):
            self.call("POST", f"/api/products/{cup}/stock", new_quantity=count)
            self.check(goods_in=500, goods_now=count * 5, total_due=20000)
        self.check(adjustments=100)

    def test_services_sell_without_stock(self):
        copy = self.add("COPY", 0.25, 1, category=self.printing, is_service=True)
        self.assertEqual(get_low_stock_products(self.db_path), [])
        sale, items = self.sell((copy, 100, 1))
        self.assertEqual(self.product(copy)["stock_quantity"], 0)
        report = self.call("GET", "/api/analytics/sections")
        self.assertEqual([(row["quantity"], row["net_sales"], row["net_cogs"], row["profit"]) for row in report["services"]], [(100, 100, 25, 75)])
        self.give_back(sale, items[0], 20)
        self.assertEqual(self.product(copy)["stock_quantity"], 0)
        row = self.call("GET", "/api/analytics/sections")["services"][0]
        self.assertEqual((row["quantity"], row["net_sales"], row["net_cogs"]), (80, 80, 25))
        self.assertEqual(get_financial_overview(self.db_path)["gross_profit_after_returns"], 55)
        self.edit(copy, 400, investor_id=self.ahmed)
        self.edit(copy, 400, stock_quantity=5)
        self.call("POST", f"/api/products/{copy}/stock", 400, new_quantity=5)

    def test_sections_add_up_to_the_overview(self):
        cup = self.add("CUP", 6, 8, stock=100, investor_id=self.ahmed)
        copy = self.add("COPY", 0.25, 1, category=self.printing, is_service=True)
        loose = self.add("LOOSE", 1, 3, stock=50, category=add_category("متنوع", "", db_path=self.db_path)[1]["id"])
        section = self.call("POST", "/api/sections", name="تعبئة")["id"]
        self.call("POST", "/api/sections", 400, name=" تعبئه ")
        sale, items = self.sell((cup, 3, 8), (copy, 7, 1), (loose, 3, 3), discount=1, tax=3)
        self.give_back(sale, items[2], 1)
        self.call("PUT", f"/api/categories/{self.packaging}/section", section_id=section)
        report, overview = self.call("GET", "/api/analytics/sections"), get_financial_overview(self.db_path)
        self.assertEqual([row["name"] for row in report["sections"]], ["تعبئة", "بدون مجال"])
        for key, total in (("net_sales", "net_sales"), ("net_cogs", "net_cogs"), ("profit", "gross_profit_after_returns")):
            self.assertAlmostEqual(sum(row[key] for row in report["sections"]), overview[total], 2)
        empty = self.call("GET", "/api/analytics/sections?date_from=2001-01-01&date_to=2001-01-02")
        self.assertEqual([row["net_sales"] for row in empty["sections"]], [0])
        self.call("DELETE", f"/api/sections/{section}")
        self.assertEqual([row["name"] for row in self.call("GET", "/api/analytics/sections")["sections"]], ["بدون مجال"])

    def test_old_sales_without_a_saved_cost_use_the_present_cost(self):
        own = self.add("OWN", 6, 8, stock=100)
        self.sell((own, 10, 8))
        connection = sqlite3.connect(self.db_path)
        connection.execute("DELETE FROM sale_item_costs")
        connection.commit()
        connection.close()
        self.edit(own, cost_price=7)
        self.assertEqual(get_financial_overview(self.db_path)["net_cogs"], 70)
        self.assertEqual(self.call("GET", "/api/analytics/sections")["sections"][0]["net_cogs"], 70)

    def test_wrong_input_is_refused(self):
        for percent in ("", "-1", "101", "nan", "x"):
            self.call("POST", "/api/investors", 400, name="جديد", profit_percent=percent)
        self.call("POST", "/api/investors", 400, name="احمد", profit_percent="5")
        for amount in ("0", "-5", "nan", "Infinity", "x"):
            self.call("POST", f"/api/investors/{self.ahmed}/entries", 400, kind="deposit", amount=amount)
        self.call("POST", "/api/investors/999/entries", 400, kind="deposit", amount="5")
        self.call("DELETE", f"/api/investors/{self.ahmed}", 400)
        entry = self.call("GET", f"/api/investors/{self.ahmed}")["entries"][0]["id"]
        self.call("DELETE", f"/api/investors/{self.ahmed}/entries/{entry}")
        self.call("DELETE", f"/api/investors/{self.ahmed}")

    def test_an_edit_without_the_new_fields_keeps_them(self):
        cup = self.add("CUP", 6, 8, stock=1, investor_id=self.ahmed)
        self.edit(cup, name="اسم جديد")
        self.assertEqual(self.product(cup)["investor_id"], self.ahmed)

    def test_cashiers_do_not_see_investors(self):
        self.add("CUP", 6, 8, stock=1, investor_id=self.ahmed)
        cashier = self.login("cashier")
        for query in ("", "?q=CUP", "?low_stock=true"):
            response = cashier.get(f"/api/products{query}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("investor", response.text)
        for path in ("/api/investors", f"/api/investors/{self.ahmed}", "/api/sections", "/api/analytics/sections"):
            self.assertEqual(cashier.get(path).status_code, 403, path)

    def import_file(self, content, errors=0):
        ok, preview = preview_import(content, self.db_path)
        self.assertTrue(ok, preview)
        self.assertEqual(preview["counts"]["error"], errors, preview["rows"])
        if not errors:
            ok, saved = apply_import(content, preview["digest"], self.db_path)
            self.assertTrue(ok, saved)

    def test_excel_sets_the_investor(self):
        keys = [key for key, _, _ in COLUMNS]

        def content(investor):
            book = Workbook()
            book.active.title = DATA_SHEET
            book.active.append([header for _, header, _ in COLUMNS])
            row = {"name": "كوب 12", "sku": "C1", "category": "أكواب", "cost": 2, "price": 3, "stock": 100, "investor": investor}
            book.active.append([row.get(key) for key in keys])
            return self.save(book)

        self.import_file(content("مجهول"), errors=1)
        self.import_file(content("احمد"))
        self.check(goods_in=200, goods_now=200)
        book = load_workbook(BytesIO(build_workbook(self.db_path, True)))
        sheet = book[DATA_SHEET]
        self.assertEqual(sheet.cell(2, keys.index("investor") + 1).value, "أحمد")
        sheet.cell(2, keys.index("stock") + 1).value = 80
        self.import_file(self.save(book))
        self.check(goods_now=160, adjustments=-40, total_due=20000)

    @staticmethod
    def save(book):
        output = BytesIO()
        book.save(output)
        return output.getvalue()


if __name__ == "__main__":
    unittest.main()
