import os
import secrets
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from core.category_import import COLUMNS, DATA_SHEET, FIELDS, apply_import, build_workbook, preview_import
from core.db import add_category, add_product, get_all_categories, get_connection, init_db
from core.supplier_import import build_workbook as build_suppliers


def make_file(*rows):
    book = Workbook()
    sheet = book.active
    sheet.title = DATA_SHEET
    sheet.append([header for _, header, _ in COLUMNS])
    for row in rows:
        sheet.append([row.get(key) for key in FIELDS])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class CategoryImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = self.new_shop("shop.db")
        ok, saved = add_category("أكواب", "ورق", self.db_path, "CUP")
        self.assertTrue(ok, saved)
        self.cups = saved["id"]

    def new_shop(self, name):
        path = str(Path(self.temp_dir.name) / name)
        init_db(path, seed_sample_data=False)
        return path

    def preview(self, content, db_path=None):
        ok, result = preview_import(content, db_path or self.db_path)
        self.assertTrue(ok, result)
        return result

    def apply(self, content, db_path=None):
        result = self.preview(content, db_path)
        self.assertEqual(result["counts"]["error"], 0, result["rows"])
        ok, saved = apply_import(content, result["digest"], db_path or self.db_path)
        self.assertTrue(ok, saved)
        return saved

    def rows(self, db_path=None):
        return {row["name"]: (row["code"], row["description"] or "") for row in get_all_categories(db_path or self.db_path)}

    def test_move_all_categories_to_another_shop(self):
        add_category("=1+1", "", self.db_path)
        connection = get_connection(self.db_path)
        connection.execute("INSERT INTO categories (name) VALUES ('')")  # older data can hold a category without a name
        connection.commit()
        connection.close()
        content, target = build_workbook(self.db_path, True), self.new_shop("target.db")
        before = len(self.rows(target))
        self.apply(content, target)
        moved = self.rows(target)
        self.assertEqual((moved["أكواب"], moved["=1+1"]), (("CUP", "ورق"), (None, "")))
        self.assertNotIn("", moved)
        self.assertGreater(len(moved), before)
        counts = self.preview(content, target)["counts"]
        self.assertEqual((counts["add"], counts["update"], counts["error"]), (0, 0, 0))

    def test_existing_category_is_updated_and_empty_cells_are_kept(self):
        saved = self.apply(make_file({"name": "اكواب", "description": "ورق وبلاستيك"}, {"name": "علب", "code": "box"}, {"name": "شنط"}))
        self.assertEqual(saved, {"added": 2, "updated": 1})
        rows = self.rows()
        self.assertEqual((rows["أكواب"], rows["علب"], rows["شنط"]), (("CUP", "ورق وبلاستيك"), ("BOX", ""), (None, "")))

    def test_bad_rows_stop_the_whole_file(self):
        before = self.rows()
        content = make_file(
            {"name": "سليم", "code": "OK"},
            {"name": "سليم"},
            {"code": "NEW"},
            {"name": "رمز عربي", "code": "كوب"},
            {"name": "رمز مستخدم", "code": "cup"},
            {"name": "رمز مكرر", "code": "ok"},
            {"name": "ط" * 81},
        )
        result = self.preview(content)
        self.assertEqual(result["counts"], {"add": 1, "update": 0, "same": 0, "error": 6})
        self.assertFalse(apply_import(content, result["digest"], self.db_path)[0])
        self.assertEqual(self.rows(), before)

    def test_code_used_by_products_cannot_change(self):
        content = make_file({"name": "أكواب", "code": "NEW"})
        self.assertEqual(self.preview(content)["counts"]["update"], 1)
        ok, saved = add_product("CUP0001", "كوب", self.cups, 1, 2, 0, 0, None, self.db_path)
        self.assertTrue(ok, saved)
        self.assertEqual(self.preview(content)["counts"]["error"], 1)

    def test_data_changed_after_preview(self):
        content = make_file({"name": "علب", "description": "من الملف"})
        digest = self.preview(content)["digest"]
        add_category("علب", "من البرنامج", self.db_path)
        self.assertFalse(apply_import(content, digest, self.db_path)[0])
        self.assertEqual(self.rows()["علب"], (None, "من البرنامج"))

    def test_other_files_are_refused(self):
        for content in (b"", b"not excel", make_file(), build_workbook(self.db_path, False), build_suppliers(self.db_path, False)):
            self.assertFalse(preview_import(content, self.db_path)[0])

    def test_only_a_manager_can_import(self):
        passwords = {"STORE_MANAGER_PASSWORD": secrets.token_urlsafe(16), "STORE_CASHIER_PASSWORD": secrets.token_urlsafe(16)}
        with patch.dict(os.environ, {**passwords, "STORE_DB_PATH": self.db_path}):
            from api.app import create_app

            with TestClient(create_app()) as client:
                url, content = "/api/category-import", make_file({"name": "علب"})
                client.post("/api/auth/login", json={"username": "cashier", "password": passwords["STORE_CASHIER_PASSWORD"]})
                self.assertEqual(client.get(f"{url}/template").status_code, 403)
                self.assertEqual(client.post(f"{url}/preview", content=content).status_code, 403)
                self.assertEqual(client.post(f"{url}/apply?digest=x", content=content).status_code, 403)
                client.post("/api/auth/login", json={"username": "manager", "password": passwords["STORE_MANAGER_PASSWORD"]})
                self.assertEqual(client.get(f"{url}/template?current=true").status_code, 200)
                digest = client.post(f"{url}/preview", content=content).json()["digest"]
                self.assertEqual(client.post(f"{url}/apply?digest={digest}", content=content).json()["added"], 1)


if __name__ == "__main__":
    unittest.main()
