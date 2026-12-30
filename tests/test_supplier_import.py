import os
import secrets
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from core.db import add_supplier, get_all_suppliers, init_db
from core.product_import import build_workbook as build_products
from core.supplier_import import COLUMNS, DATA_SHEET, FIELDS, apply_import, build_workbook, preview_import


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


class SupplierImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = self.new_shop("shop.db")
        add_supplier("مكتبة مريم", "مريم", "01000000001", "", "الفجالة", db_path=self.db_path)

    def new_shop(self, name):
        path = str(Path(self.temp_dir.name) / name)
        init_db(path, seed_sample_data=False)
        return path

    def preview(self, content, db_path=None):
        ok, result = preview_import(content, db_path or self.db_path)
        self.assertTrue(ok, result)
        return result

    def apply(self, content, db_path=None):
        db_path = db_path or self.db_path
        result = self.preview(content, db_path)
        self.assertEqual(result["counts"]["error"], 0, result["rows"])
        ok, saved = apply_import(content, result["digest"], db_path)
        self.assertTrue(ok, saved)
        return saved

    def rows(self, db_path=None):
        return {row["name"]: tuple(row[key] or "" for key in FIELDS[1:]) for row in get_all_suppliers(db_path or self.db_path)}

    def test_move_all_suppliers_to_another_shop(self):
        add_supplier("=1+1", "", "0223456789", "a@example.com", "", db_path=self.db_path)
        content = build_workbook(self.db_path, True)
        target = self.new_shop("target.db")
        self.assertEqual(self.apply(content, target), {"added": 2, "updated": 0})
        self.assertEqual(self.rows(target), self.rows())
        self.assertEqual(self.preview(content, target)["counts"], {"add": 0, "update": 0, "same": 2, "error": 0})

    def test_existing_supplier_is_updated_and_empty_cells_are_kept(self):
        saved = self.apply(make_file({"name": "مكتبه مريم", "phone": "01000000002"}, {"name": "جديد", "phone": "1"}))
        self.assertEqual(saved, {"added": 1, "updated": 1})
        self.assertEqual(self.rows()["مكتبة مريم"], ("مريم", "01000000002", "", "الفجالة"))

    def test_phone_typed_as_a_number_gets_its_zero_back(self):
        content = make_file({"name": "جديد", "phone": 1012345678}, {"name": "أرضي", "phone": 223456789})
        self.assertTrue(self.preview(content)["rows"][0]["warnings"])
        self.apply(content)
        self.assertEqual((self.rows()["جديد"][1], self.rows()["أرضي"][1]), ("01012345678", "223456789"))

    def test_bad_rows_stop_the_whole_file(self):
        content = make_file({"name": "سليم", "phone": "1"}, {"name": "بدون هاتف"}, {"phone": "5"}, {"name": "سليم", "phone": "2"})
        result = self.preview(content)
        self.assertEqual(result["counts"], {"add": 1, "update": 0, "same": 0, "error": 3})
        self.assertFalse(apply_import(content, result["digest"], self.db_path)[0])
        self.assertEqual(len(self.rows()), 1)

    def test_data_changed_after_preview(self):
        content = make_file({"name": "جديد", "phone": "1"})
        digest = self.preview(content)["digest"]
        add_supplier("جديد", "", "9", "", "", db_path=self.db_path)
        self.assertFalse(apply_import(content, digest, self.db_path)[0])
        self.assertEqual(self.rows()["جديد"][1], "9")

    def test_other_files_are_refused(self):
        for content in (b"", b"not excel", make_file(), build_products(self.db_path, False)):
            self.assertFalse(preview_import(content, self.db_path)[0])

    def test_phone_column_is_text(self):
        sheet = load_workbook(BytesIO(build_workbook(self.db_path, False)))[DATA_SHEET]
        self.assertEqual(sheet.column_dimensions["C"].number_format, "@")

    def test_only_a_manager_can_import(self):
        passwords = {"STORE_MANAGER_PASSWORD": secrets.token_urlsafe(16), "STORE_CASHIER_PASSWORD": secrets.token_urlsafe(16)}
        with patch.dict(os.environ, {**passwords, "STORE_DB_PATH": self.db_path}):
            from api.app import create_app

            with TestClient(create_app()) as client:
                url, content = "/api/supplier-import", make_file({"name": "جديد", "phone": "1"})
                client.post("/api/auth/login", json={"username": "cashier", "password": passwords["STORE_CASHIER_PASSWORD"]})
                self.assertEqual(client.get(f"{url}/template?current=true").status_code, 403)
                self.assertEqual(client.post(f"{url}/preview", content=content).status_code, 403)
                client.post("/api/auth/login", json={"username": "manager", "password": passwords["STORE_MANAGER_PASSWORD"]})
                self.assertEqual(client.get(f"{url}/template?current=true").status_code, 200)
                digest = client.post(f"{url}/preview", content=content).json()["digest"]
                self.assertEqual(client.post(f"{url}/apply?digest={digest}", content=content).json()["added"], 1)


if __name__ == "__main__":
    unittest.main()
