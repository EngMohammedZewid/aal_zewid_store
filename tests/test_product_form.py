import os
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient

from core.db import add_category, add_product, get_product_units, init_db, update_product


def units_of(product_id, db_path):
    return {
        row["unit_name"]: (row["pieces_per_unit"], row["cost_price"], row["selling_price"], row["is_default"])
        for row in get_product_units(product_id, db_path=db_path)
    }


class ProductValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "products.db")
        init_db(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def add(self, **fields):
        values = {"sku": "P1", "name": "منتج", "category_id": None, "cost": 5, "selling": 8, "stock": 0, "reorder": 1, "supplier_id": None}
        values.update(fields)
        return add_product(
            values["sku"], values["name"], values["category_id"], values["cost"], values["selling"],
            values["stock"], values["reorder"], values["supplier_id"], db_path=self.db_path, units=values.get("units"),
        )

    def test_invalid_fields_are_refused_with_the_field_named(self):
        cases = {
            "اسم المنتج مطلوب.": {"name": "   "},
            "سعر التكلفة": {"cost": -1},
            "سعر البيع": {"selling": 10**9},
            "الكمية": {"stock": -2},
            "حد التنبيه": {"reorder": -1},
            "مسافات": {"sku": "A B"},
            "المورّد": {"supplier_id": 999},
            "التصنيف": {"category_id": 999},
        }
        for expected, fields in cases.items():
            with self.subTest(expected=expected):
                ok, message = self.add(**fields)
                self.assertFalse(ok)
                self.assertIn(expected, message)

    def test_sku_is_unique_ignoring_case_and_spaces_are_trimmed(self):
        ok, created = self.add(sku="  NEW-1 ", name="  شاي   أخضر ")
        self.assertTrue(ok, created)
        self.assertEqual(created["sku"], "NEW-1")
        ok, message = self.add(sku="new-1", name="آخر")
        self.assertFalse(ok)
        self.assertIn("شاي أخضر", message)

    def test_units_are_saved_with_the_product_in_one_transaction(self):
        units = [
            {"unit_name": "Piece", "pieces_per_unit": 1, "is_default": False},
            {"unit_name": "Carton", "pieces_per_unit": 12, "is_default": True},
            {"unit_name": "Pack", "pieces_per_unit": 6, "selling_price": 45, "is_default": False},
        ]
        ok, created = self.add(sku="TEA", cost=3, selling=5, units=units)
        self.assertTrue(ok, created)
        saved = units_of(created["id"], self.db_path)
        self.assertEqual(saved["Piece"], (1.0, 3.0, 5.0, 0))
        self.assertEqual(saved["Carton"], (12.0, 36.0, 60.0, 1))
        self.assertEqual(saved["Pack"], (6.0, 18.0, 45.0, 0))

    def test_invalid_units_leave_no_product_behind(self):
        bad_units = [
            [{"unit_name": "Piece", "pieces_per_unit": 1, "is_default": True}, {"unit_name": "Piece", "pieces_per_unit": 1}],
            [{"unit_name": "Box", "pieces_per_unit": 0, "is_default": True}],
            [{"unit_name": "Piece", "pieces_per_unit": 1}, {"unit_name": "Box", "pieces_per_unit": 6}],
        ]
        for units in bad_units:
            with self.subTest(units=units):
                ok, _ = self.add(sku="BAD", units=units)
                self.assertFalse(ok)
        ok, created = self.add(sku="BAD")
        self.assertTrue(ok, created)

    def test_editing_the_base_price_keeps_larger_unit_prices(self):
        units = [
            {"unit_name": "Piece", "pieces_per_unit": 1, "is_default": False},
            {"unit_name": "Carton", "pieces_per_unit": 24, "is_default": True},
        ]
        ok, created = self.add(sku="CRT", cost=2, selling=3, units=units)
        self.assertTrue(ok, created)
        ok, message = update_product(created["id"], "CRT", "علبة", None, 2, 3.5, 0, 1, None, db_path=self.db_path)
        self.assertTrue(ok, message)
        saved = units_of(created["id"], self.db_path)
        self.assertEqual(saved["Carton"], (24.0, 48.0, 72.0, 1))
        self.assertEqual(saved["Piece"], (1.0, 2.0, 3.5, 0))

    def test_update_validates_like_create(self):
        ok, created = self.add(sku="UPD")
        product_id = created["id"]
        self.assertFalse(update_product(product_id, "", "x", None, 1, 2, 0, 1, None, db_path=self.db_path)[0])
        self.assertFalse(update_product(product_id, "UPD", " ", None, 1, 2, 0, 1, None, db_path=self.db_path)[0])
        ok, message = update_product(product_id, "sku1001", "x", None, 1, 2, 0, 1, None, db_path=self.db_path)
        self.assertFalse(ok)
        self.assertIn("SKU1001", message.upper())
        self.assertEqual(update_product(9999, "X", "x", None, 1, 2, 0, 1, None, db_path=self.db_path), (False, "المنتج غير موجود"))

    def test_category_sku_is_still_generated(self):
        add_category("مشروبات باردة", "", db_path=self.db_path, code="COLD")
        from core.db import get_all_categories

        category = next(row for row in get_all_categories(self.db_path) if row["code"] == "COLD")
        ok, created = self.add(sku="", category_id=category["id"])
        self.assertTrue(ok, created)
        self.assertEqual(created["sku"], "COLD0001")


class ProductApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        os.environ["STORE_DB_PATH"] = os.path.join(self.temp_dir.name, "api.db")
        manager_password = secrets.token_urlsafe(12)
        os.environ["STORE_MANAGER_PASSWORD"] = manager_password
        os.environ["STORE_CASHIER_PASSWORD"] = secrets.token_urlsafe(12)
        from api.app import create_app

        self.client = TestClient(create_app())
        self.client.__enter__()
        response = self.client.post("/api/auth/login", json={"username": "manager", "password": manager_password})
        self.assertEqual(response.status_code, 200, response.text)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_create_with_units_and_edit_through_the_api(self):
        payload = {
            "sku": "API-1", "name": "عصير", "cost_price": 4, "selling_price": 6, "stock_quantity": 3, "reorder_level": 2,
            "units": [
                {"unit_name": "Piece", "pieces_per_unit": 1, "is_default": True},
                {"unit_name": "Carton", "pieces_per_unit": 12},
            ],
        }
        created = self.client.post("/api/products", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        product_id = created.json()["id"]
        units = {row["unit_name"]: row for row in self.client.get(f"/api/products/{product_id}/units").json()}
        self.assertEqual((units["Carton"]["cost_price"], units["Carton"]["selling_price"]), (48.0, 72.0))
        payload["selling_price"] = 7
        payload.pop("units")
        edited = self.client.put(f"/api/products/{product_id}", json=payload)
        self.assertEqual(edited.status_code, 200, edited.text)
        units = {row["unit_name"]: row for row in self.client.get(f"/api/products/{product_id}/units").json()}
        self.assertEqual(units["Carton"]["selling_price"], 72.0)
        self.assertEqual(units["Piece"]["selling_price"], 7.0)

    def test_errors_name_the_real_problem(self):
        base = {"sku": "E1", "name": "x", "cost_price": 1, "selling_price": 2, "stock_quantity": 0}
        self.assertIn("المورّد", self.client.post("/api/products", json={**base, "supplier_id": 999}).json()["detail"])
        self.assertIn("سعر التكلفة", self.client.post("/api/products", json={**base, "cost_price": -1}).json()["detail"])
        self.assertIn("اسم المنتج", self.client.post("/api/products", json={**base, "name": " "}).json()["detail"])


if __name__ == "__main__":
    unittest.main()
