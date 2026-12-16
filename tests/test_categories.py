import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from core.db import add_category, category_name_key, delete_category, get_all_categories, init_db, update_category


class CategoryRulesTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "categories.db")
        init_db(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _category(self, name):
        return next(row for row in get_all_categories(self.db_path) if row["name"] == name)

    def test_blank_and_overlong_names_are_refused(self):
        self.assertEqual(add_category("   ", "", db_path=self.db_path), (False, "اسم التصنيف مطلوب."))
        ok, _ = add_category("x" * 81, "", db_path=self.db_path)
        self.assertFalse(ok)
        ok, _ = add_category("وصف طويل", "y" * 201, db_path=self.db_path)
        self.assertFalse(ok)

    def test_whitespace_is_collapsed_and_spelling_variants_are_duplicates(self):
        ok, _ = add_category("  أدوات   منزلية ", "  أكواب  وأطباق ", db_path=self.db_path)
        self.assertTrue(ok)
        stored = self._category("أدوات منزلية")
        self.assertEqual(stored["description"], "أكواب وأطباق")
        ok, message = add_category("ادوات منزليه", "", db_path=self.db_path)
        self.assertFalse(ok)
        self.assertIn("أدوات منزلية", message)
        self.assertEqual(category_name_key("إِلكترونيات"), category_name_key("الكترونيات"))

    def test_code_is_normalized_validated_and_unique(self):
        ok, payload = add_category("مشروبات باردة", "", db_path=self.db_path, code=" bev ")
        self.assertTrue(ok)
        self.assertEqual(payload["code"], "BEV")
        ok, _ = add_category("أي شيء", "", db_path=self.db_path, code="مشر")
        self.assertFalse(ok)
        ok, message = add_category("صنف آخر", "", db_path=self.db_path, code="BEV")
        self.assertFalse(ok)
        self.assertIn("BEV", message)

    def test_listing_includes_counts_next_sku_and_lock(self):
        from core.db import add_product

        add_category("ألبان طازجة", "", db_path=self.db_path, code="DAI")
        category = self._category("ألبان طازجة")
        self.assertEqual((category["product_count"], category["next_sku"], category["code_locked"]), (0, "DAI0001", False))
        ok, created = add_product("", "حليب", category["id"], 10, 12, 0, 1, None, db_path=self.db_path, base_unit_name="Piece")
        self.assertTrue(ok, created)
        self.assertEqual(created["sku"], "DAI0001")
        category = self._category("ألبان طازجة")
        self.assertEqual((category["product_count"], category["next_sku"], category["code_locked"]), (1, "DAI0002", True))

    def test_update_adds_code_to_legacy_category_and_locks_used_code(self):
        from core.db import add_product

        add_category("بقالة جافة", "", db_path=self.db_path)
        legacy = self._category("بقالة جافة")
        self.assertIsNone(legacy["code"])
        self.assertIsNone(legacy["next_sku"])
        ok, _ = update_category(legacy["id"], "بقالة جافة", "أرز وسكر", code="GRO", db_path=self.db_path)
        self.assertTrue(ok)
        add_product("", "أرز", legacy["id"], 5, 7, 0, 1, None, db_path=self.db_path, base_unit_name="Piece")
        ok, message = update_category(legacy["id"], "بقالة جافة", "", code="DRY", db_path=self.db_path)
        self.assertFalse(ok)
        self.assertIn("GRO", message)
        ok, _ = update_category(legacy["id"], "بقالة", "", code="GRO", db_path=self.db_path)
        self.assertTrue(ok)
        self.assertEqual(self._category("بقالة")["code"], "GRO")

    def test_update_refuses_duplicate_name_but_allows_keeping_its_own(self):
        add_category("خضار مجمدة", "", db_path=self.db_path)
        add_category("فواكه مجمدة", "", db_path=self.db_path)
        frozen = self._category("خضار مجمدة")
        ok, _ = update_category(frozen["id"], "خضار مجمدة", "جديد", db_path=self.db_path)
        self.assertTrue(ok)
        ok, _ = update_category(frozen["id"], "فواكه  مجمده", "", db_path=self.db_path)
        self.assertFalse(ok)
        self.assertEqual(update_category(9999, "x", "", db_path=self.db_path)[1]["status_code"], 404)

    def test_delete_only_empty_categories(self):
        from core.db import add_product

        add_category("مؤقت", "", db_path=self.db_path)
        add_category("مستخدم", "", db_path=self.db_path, code="USE")
        used = self._category("مستخدم")
        add_product("", "منتج", used["id"], 1, 2, 0, 1, None, db_path=self.db_path, base_unit_name="Piece")
        ok, message = delete_category(used["id"], db_path=self.db_path)
        self.assertFalse(ok)
        self.assertIn("1 منتج", message)
        ok, _ = delete_category(self._category("مؤقت")["id"], db_path=self.db_path)
        self.assertTrue(ok)
        self.assertNotIn("مؤقت", [row["name"] for row in get_all_categories(self.db_path)])
        self.assertEqual(delete_category(9999, db_path=self.db_path)[1]["status_code"], 404)


class CategoryApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        os.environ["STORE_DB_PATH"] = os.path.join(self.temp_dir.name, "api.db")
        os.environ["STORE_MANAGER_PASSWORD"] = "manager123"
        os.environ["STORE_CASHIER_PASSWORD"] = "cashier123"
        from api.app import create_app

        self.client = TestClient(create_app())
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def login(self, username, password):
        response = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(response.status_code, 200, response.text)

    def test_manager_can_create_edit_and_delete(self):
        self.login("manager", "manager123")
        blank = self.client.post("/api/categories", json={"name": "  ", "description": ""})
        self.assertEqual(blank.status_code, 400)
        created = self.client.post("/api/categories", json={"name": "منظفات", "description": "", "code": "cln"})
        self.assertEqual(created.status_code, 200, created.text)
        category_id = created.json()["id"]
        listed = next(row for row in self.client.get("/api/categories").json() if row["id"] == category_id)
        self.assertEqual((listed["code"], listed["next_sku"], listed["product_count"]), ("CLN", "CLN0001", 0))
        edited = self.client.put(f"/api/categories/{category_id}", json={"name": "منظفات منزلية", "description": "مساحيق", "code": "CLN"})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.client.put("/api/categories/9999", json={"name": "x"}).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/categories/{category_id}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/categories/{category_id}").status_code, 404)

    def test_cashier_cannot_change_categories(self):
        self.login("cashier", "cashier123")
        self.assertEqual(self.client.get("/api/categories").status_code, 200)
        self.assertEqual(self.client.post("/api/categories", json={"name": "x"}).status_code, 403)
        self.assertEqual(self.client.put("/api/categories/1", json={"name": "x"}).status_code, 403)
        self.assertEqual(self.client.delete("/api/categories/1").status_code, 403)


if __name__ == "__main__":
    unittest.main()
