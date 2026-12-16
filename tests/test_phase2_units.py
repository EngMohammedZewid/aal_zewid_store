import inspect
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal

from fastapi.testclient import TestClient

from core.db import (
    ensure_product_unit,
    get_financial_overview,
    get_unit_configuration,
    init_db,
    record_sale,
    set_product_base_unit,
    set_unit_conversion_factor,
)
from core.decimals import (
    FRACTIONAL_POSTING_ENABLED,
    WEIGHTED_AVERAGE_COST_ENABLED,
    DecimalInputError,
    convert_to_base_quantity,
)


class ConversionTests(unittest.TestCase):
    def test_sheet_pack_and_weight_conversions_stay_exact(self):
        self.assertEqual(convert_to_base_quantity("1", "1"), Decimal("1"))
        self.assertEqual(convert_to_base_quantity("1", "0.5"), Decimal("0.5"))
        self.assertEqual(convert_to_base_quantity("1", "0.25"), Decimal("0.25"))
        self.assertEqual(convert_to_base_quantity("2", "0.5"), Decimal("1"))
        self.assertEqual(convert_to_base_quantity("1", "6"), Decimal("6"))
        self.assertEqual(convert_to_base_quantity("2", "24"), Decimal("48"))
        self.assertEqual(convert_to_base_quantity("4", "0.25"), Decimal("1"))
        self.assertEqual(convert_to_base_quantity("0.5", "1"), Decimal("0.5"))
        self.assertEqual(convert_to_base_quantity("0.25", "4"), Decimal("1"))
        self.assertEqual(convert_to_base_quantity("1.0001", "2.5"), Decimal("2.50025"))
        exact_product = convert_to_base_quantity("0.0001", "0.0001")
        self.assertEqual(exact_product, Decimal("0.00000001"))
        self.assertEqual(exact_product.as_tuple().exponent, -8)
        self.assertEqual(convert_to_base_quantity("2", "24"), Decimal("48"))
        self.assertEqual(convert_to_base_quantity("1.00000", "1"), Decimal("1"))
        self.assertEqual(convert_to_base_quantity("0.250000", "1"), Decimal("0.25"))

    def test_unsupported_precision_is_rejected(self):
        for quantity, factor in (("1.00015", "1"), ("1", "1.00015"), ("0.00001", "1"), ("1", "0.00001")):
            with self.assertRaises(DecimalInputError):
                convert_to_base_quantity(quantity, factor)

    def test_zero_and_negative_conversions_are_rejected(self):
        for value in ("0", "-1", "-0.25"):
            with self.assertRaises(DecimalInputError):
                convert_to_base_quantity("1", value)
        with self.assertRaises(DecimalInputError):
            convert_to_base_quantity("0", "1")
        with self.assertRaises(DecimalInputError):
            convert_to_base_quantity(0.5, "1")

    def test_costing_and_fractional_posting_stay_inactive(self):
        self.assertFalse(FRACTIONAL_POSTING_ENABLED)
        self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)
        self.assertNotIn("average_cost", inspect.getsource(get_financial_overview))
        self.assertIn('int(item["quantity"])', inspect.getsource(record_sale))


class ExistingCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "phase2.db")
        os.environ["STORE_DB_PATH"] = self.db_path
        os.environ["STORE_MANAGER_PASSWORD"] = "manager123"
        os.environ["STORE_CASHIER_PASSWORD"] = "cashier123"
        init_db(self.db_path, seed_sample_data=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _product(self, sku):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                """
                SELECT p.id, p.stock_quantity, p.cost_price, p.selling_price, p.base_unit_id, p.average_cost,
                       pu.id AS unit_row_id, pu.pieces_per_unit, pu.cost_price AS unit_cost, pu.selling_price AS unit_price
                FROM products p
                JOIN product_units pu ON pu.product_id = p.id
                WHERE p.sku = ?
                ORDER BY pu.id
                LIMIT 1
                """,
                (sku,),
            ).fetchone()
        finally:
            connection.close()

    def test_configuration_does_not_change_legacy_records(self):
        connection = sqlite3.connect(self.db_path)
        try:
            assigned = connection.execute("SELECT COUNT(*) FROM products WHERE base_unit_id IS NOT NULL").fetchone()[0]
            sale_before = connection.execute(
                """
                SELECT si.id, s.total_amount, si.base_unit_cost, si.cogs_amount
                FROM sale_items si
                JOIN sales s ON s.id = si.sale_id
                ORDER BY si.id
                """
            ).fetchall()
            product_count = connection.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            unit_count = connection.execute("SELECT COUNT(*) FROM product_units").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(assigned, 0)
        self.assertGreater(product_count, 0)
        self.assertTrue(all(row[2] is None and row[3] is None for row in sale_before))

        connection = sqlite3.connect(self.db_path)
        try:
            header = connection.execute(
                "SELECT id, stock_quantity, cost_price, selling_price FROM products WHERE sku = ?",
                ("SKU1001",),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(header)
        success, message = ensure_product_unit(
            header[0], "Piece", 6, cost_price=31.875, selling_price=50, is_default=True, db_path=self.db_path
        )
        self.assertTrue(success, message)
        original = self._product("SKU1001")
        success, payload = set_product_base_unit(original[0], "Sheet", db_path=self.db_path)
        self.assertTrue(success, payload)
        success, payload = set_unit_conversion_factor(original[6], "0.25", db_path=self.db_path)
        self.assertTrue(success, payload)
        self.assertFalse(set_unit_conversion_factor(original[6], "0", db_path=self.db_path)[0])
        self.assertFalse(set_unit_conversion_factor(original[6], "-6", db_path=self.db_path)[0])

        updated = self._product("SKU1001")
        self.assertEqual(updated[1], original[1])
        self.assertEqual(updated[2], original[2])
        self.assertEqual(updated[3], original[3])
        self.assertEqual(updated[7], original[7])
        self.assertEqual(updated[8], original[8])
        self.assertEqual(updated[9], original[9])
        self.assertIsNone(updated[5])
        self.assertIsNotNone(updated[4])

        configuration = get_unit_configuration(original[0], db_path=self.db_path)[1]
        self.assertEqual(configuration["base_unit_name"], "Sheet")
        self.assertFalse(configuration["fractional_posting_enabled"])
        self.assertFalse(configuration["weighted_average_cost_enabled"])
        self.assertEqual(configuration["stock_quantity"], original[1])
        saved_unit = next(unit for unit in configuration["units"] if unit["id"] == original[6])
        self.assertEqual(saved_unit["conversion_factor"], "0.2500")
        self.assertEqual(saved_unit["legacy_unit_cost"], original[8])
        self.assertEqual(saved_unit["legacy_conversion"], original[7])
        self.assertIsNone(saved_unit["calculated_unit_cost"])
        self.assertFalse(saved_unit["costing_verified"])

        connection = sqlite3.connect(self.db_path)
        try:
            untouched = connection.execute(
                "SELECT COUNT(*) FROM products WHERE sku != ? AND base_unit_id IS NOT NULL",
                ("SKU1001",),
            ).fetchone()[0]
            sale_after = connection.execute(
                """
                SELECT si.id, s.total_amount, si.base_unit_cost, si.cogs_amount
                FROM sale_items si
                JOIN sales s ON s.id = si.sale_id
                ORDER BY si.id
                """
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(untouched, 0)
        self.assertEqual(sale_after, sale_before)

    def test_rejected_conversion_does_not_change_stored_rows(self):
        connection = sqlite3.connect(self.db_path)
        try:
            header = connection.execute(
                "SELECT id, stock_quantity, cost_price, selling_price FROM products WHERE sku = ?",
                ("SKU1001",),
            ).fetchone()
            sales_before = connection.execute("SELECT id, total_amount FROM sales ORDER BY id").fetchall()
        finally:
            connection.close()
        self.assertTrue(ensure_product_unit(
            header[0], "Piece", 6, cost_price=31.875, selling_price=50, is_default=True, db_path=self.db_path
        )[0])
        unit_id = self._product("SKU1001")[6]
        success, payload = set_unit_conversion_factor(unit_id, "1.00000", db_path=self.db_path)
        self.assertTrue(success, payload)
        self.assertEqual(payload["conversion_factor"], "1.0000")
        original = self._product("SKU1001")
        for rejected in ("1.00015", "0.00001", "0", "-1", 0.25):
            self.assertFalse(set_unit_conversion_factor(unit_id, rejected, db_path=self.db_path)[0])
        updated = self._product("SKU1001")
        self.assertEqual(updated, original)
        saved = get_unit_configuration(header[0], db_path=self.db_path)[1]
        factor = next(unit for unit in saved["units"] if unit["id"] == unit_id)
        self.assertEqual(factor["conversion_factor"], "1.0000")
        self.assertEqual(factor["legacy_unit_cost"], original[8])
        self.assertEqual(factor["legacy_conversion"], original[7])
        connection = sqlite3.connect(self.db_path)
        try:
            sales_after = connection.execute("SELECT id, total_amount FROM sales ORDER BY id").fetchall()
        finally:
            connection.close()
        self.assertEqual(sales_after, sales_before)
        self.assertEqual(updated[1], header[1])
        self.assertEqual(updated[2], header[2])
        self.assertEqual(updated[3], header[3])

    def test_missing_schema_writes_no_business_rows(self):
        bare_path = os.path.join(self.temp_dir.name, "bare.db")
        connection = sqlite3.connect(bare_path)
        connection.execute(
            "CREATE TABLE products (id INTEGER PRIMARY KEY, stock_quantity INTEGER, cost_price REAL, selling_price REAL)"
        )
        connection.execute("INSERT INTO products VALUES (1, 10, 5.5, 9)")
        connection.execute(
            "CREATE TABLE product_units (id INTEGER PRIMARY KEY, product_id INTEGER, pieces_per_unit REAL, cost_price REAL, selling_price REAL)"
        )
        connection.execute("INSERT INTO product_units VALUES (1, 1, 6, 31.875, 50)")
        connection.commit()
        connection.close()
        self.assertFalse(set_product_base_unit(1, "Sheet", db_path=bare_path)[0])
        self.assertFalse(set_unit_conversion_factor(1, "0.25", db_path=bare_path)[0])
        self.assertFalse(set_unit_conversion_factor(1, "1.00015", db_path=bare_path)[0])
        connection = sqlite3.connect(bare_path)
        try:
            product = connection.execute("SELECT stock_quantity, cost_price, selling_price FROM products").fetchone()
            unit = connection.execute("SELECT pieces_per_unit, cost_price, selling_price FROM product_units").fetchone()
            tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        finally:
            connection.close()
        self.assertEqual(product, (10, 5.5, 9))
        self.assertEqual(unit, (6, 31.875, 50))
        self.assertEqual(tables, ["product_units", "products"])

    def test_existing_sale_api_still_rejects_fractional_quantities(self):
        from api.app import create_app

        with TestClient(create_app()) as client:
            login = client.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"})
            self.assertEqual(login.status_code, 200, login.text)
            products = client.get("/api/products")
            self.assertEqual(products.status_code, 200, products.text)
            rejected = client.post(
                "/api/pos/sales",
                json={
                    "customer_id": None,
                    "discount": 0,
                    "tax_amount": 0,
                    "total_amount": 1,
                    "payment_method": "كاش (نقدي)",
                    "items": [{"product_id": 1, "quantity": 0.25, "unit_price": 1}],
                },
            )
            self.assertEqual(rejected.status_code, 422)
            manager = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
            self.assertEqual(manager.status_code, 200, manager.text)
            product = next(item for item in products.json() if item["sku"] == "SKU1001")
            saved = client.put(
                f"/api/products/{product['id']}/base-unit",
                json={"unit_name": "Kilogram"},
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            configuration = client.get(f"/api/products/{product['id']}/unit-configuration")
            self.assertEqual(configuration.status_code, 200, configuration.text)
            self.assertEqual(configuration.json()["base_unit_name"], "Kilogram")
            self.assertFalse(configuration.json()["weighted_average_cost_enabled"])
            units = client.get(f"/api/products/{product['id']}/units")
            self.assertEqual(units.status_code, 200, units.text)
            unit_id = units.json()[0]["id"]
            cashier = client.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"})
            self.assertEqual(cashier.status_code, 200, cashier.text)
            denied = client.put(
                f"/api/products/{product['id']}/units/{unit_id}/conversion",
                json={"conversion_factor": "0.25"},
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            manager_again = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
            self.assertEqual(manager_again.status_code, 200, manager_again.text)
            stored = client.put(
                f"/api/products/{product['id']}/units/{unit_id}/conversion",
                json={"conversion_factor": "0.250000"},
            )
            self.assertEqual(stored.status_code, 200, stored.text)
            self.assertEqual(stored.json()["conversion_factor"], "0.2500")
            for invalid in ("1.00015", "0.00001", "0", "-1"):
                rejected_factor = client.put(
                    f"/api/products/{product['id']}/units/{unit_id}/conversion",
                    json={"conversion_factor": invalid},
                )
                self.assertEqual(rejected_factor.status_code, 422, rejected_factor.text)
            numeric = client.put(
                f"/api/products/{product['id']}/units/{unit_id}/conversion",
                json={"conversion_factor": 1.00015},
            )
            self.assertEqual(numeric.status_code, 422, numeric.text)
            confirmed = client.get(f"/api/products/{product['id']}/unit-configuration")
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            saved_factor = next(unit for unit in confirmed.json()["units"] if unit["id"] == unit_id)
            self.assertEqual(saved_factor["conversion_factor"], "0.2500")
            self.assertEqual(confirmed.json()["stock_quantity"], product["stock_quantity"])
            self.assertIsNone(saved_factor["calculated_unit_cost"])


if __name__ == "__main__":
    unittest.main()
