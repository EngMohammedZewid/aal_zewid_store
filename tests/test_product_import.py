import os
import secrets
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from core import product_import
from core.db import add_category, add_product, add_supplier, adjust_stock, get_all_products, get_product_units, init_db
from core.product_import import COLUMNS, DATA_SHEET, apply_import, build_workbook, preview_import

KEYS = [key for key, _, _ in COLUMNS]
CUP = {"name": "كوب 12", "category": "أكواب", "category_code": "CUP", "cost": 1.2, "price": 1.5, "stock": 2000, "unit1": "عمود", "pieces1": 50, "unit2": "كرتونة", "pieces2": 1000, "unit_price2": 1400}


def make_file(*rows):
    book = Workbook()
    sheet = book.active
    sheet.title = DATA_SHEET
    sheet.append([header for _, header, _ in COLUMNS])
    for row in rows:
        sheet.append([row.get(key) for key in KEYS])
    return save(book)


def save(book):
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class ProductImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = str(Path(self.temp_dir.name) / "shop.db")
        init_db(self.db_path, seed_sample_data=False)
        _, category = add_category("أدوات كتابة", "", db_path=self.db_path)
        self.pens = category["id"]
        add_supplier("المورد الأول", "", "1", "", "", db_path=self.db_path)
        ok, self.pen = add_product("SP0007", "قلم", self.pens, 8, 15, 40, 5, None, db_path=self.db_path, units=[
            {"unit_name": "Piece", "pieces_per_unit": 1, "is_default": True},
            {"unit_name": "Dozen", "pieces_per_unit": 12, "selling_price": 170},
        ])
        self.assertTrue(ok, self.pen)

    def preview(self, content):
        ok, result = preview_import(content, self.db_path)
        self.assertTrue(ok, result)
        return result

    def apply(self, content):
        result = self.preview(content)
        self.assertEqual(result["counts"]["error"], 0, result["rows"])
        ok, saved = apply_import(content, result["digest"], self.db_path)
        self.assertTrue(ok, saved)
        return saved

    def errors(self, *rows):
        return [" ".join(row["errors"]) for row in self.preview(make_file(*rows))["rows"]]

    def product(self, sku):
        return next(row for row in get_all_products(self.db_path) if row["sku"] == sku)

    def units(self, sku):
        return {unit["unit_name"]: (unit["pieces_per_unit"], unit["cost_price"], unit["selling_price"], unit["is_default"]) for unit in get_product_units(self.product(sku)["id"], self.db_path)}

    def edited_export(self, edit):
        book = load_workbook(BytesIO(build_workbook(self.db_path, True)))
        edit(book[DATA_SHEET])
        return save(book)

    @staticmethod
    def put(sheet, key, value, row=2):
        sheet.cell(row, KEYS.index(key) + 1).value = value

    def test_new_products_with_units_and_a_new_category(self):
        content = make_file(CUP, {**CUP, "name": "كوب 14", "stock": None, "unit1": None, "pieces1": None})
        result = self.preview(content)
        self.assertEqual(result["counts"], {"add": 2, "update": 0, "same": 0, "error": 0})
        self.assertEqual(result["new_categories"], ["أكواب"])
        self.assertEqual(len(get_all_products(self.db_path)), 1)
        self.assertEqual(self.apply(content), {"added": 2, "updated": 0})
        cup = self.product("CUP0001")
        self.assertEqual((cup["name"], cup["category_name"], cup["cost_price"], cup["selling_price"], cup["stock_quantity"], cup["reorder_level"]), ("كوب 12", "أكواب", 1.2, 1.5, 2000, 5))
        self.assertEqual(self.units("CUP0001"), {"Piece": (1, 1.2, 1.5, 1), "Sleeve": (50, 60, 75, 0), "Carton": (1000, 1200, 1400, 0)})
        self.assertEqual(self.product("CUP0002")["stock_quantity"], 0)
        self.assertEqual(len(list((Path(self.temp_dir.name) / "backups").glob("before_import_*.db"))), 1)

    def test_new_sku_follows_the_category_and_skips_typed_ones(self):
        row = {"cost": 1, "price": 2}
        self.apply(make_file(
            {**row, "name": "أ", "category": "ادوات كتابه"},
            {**row, "name": "ب", "category": "أدوات كتابة", "sku": "SP0009"},
            {**row, "name": "ج", "category": "أدوات كتابة"},
            {**row, "name": "د", "category": "فئة بدون رمز"},
        ))
        self.assertEqual({p["name"]: p["sku"] for p in get_all_products(self.db_path)}, {"قلم": "SP0007", "أ": "SP0008", "ب": "SP0009", "ج": "SP0010", "د": "P0001"})

    def test_unedited_export_changes_nothing(self):
        connection = sqlite3.connect(self.db_path)
        connection.execute("UPDATE products SET cost_price=8.125")
        connection.commit()
        connection.close()
        content = build_workbook(self.db_path, True)
        self.assertEqual(self.preview(content)["counts"], {"add": 0, "update": 0, "same": 1, "error": 0})
        self.apply_refused(content)

    def apply_refused(self, content):
        ok, message = apply_import(content, self.preview(content)["digest"], self.db_path)
        self.assertFalse(ok)
        return message

    def test_edited_export_updates_only_what_changed(self):
        def edit(sheet):
            self.put(sheet, "cost", 9)
            self.put(sheet, "stock", 55)
            self.put(sheet, "unit_price1", 175)
            self.put(sheet, "supplier", "المورد الاول")
            self.put(sheet, "unit2", "كرتونة")
            self.put(sheet, "pieces2", 100)

        self.assertEqual(self.apply(self.edited_export(edit)), {"added": 0, "updated": 1})
        pen = self.product("SP0007")
        self.assertEqual((pen["name"], pen["cost_price"], pen["selling_price"], pen["stock_quantity"], pen["supplier_name"]), ("قلم", 9, 15, 55, "المورد الأول"))
        self.assertEqual(self.units("SP0007"), {"Piece": (1, 9, 15, 1), "Dozen": (12, 108, 175, 0), "Carton": (100, 900, 1500, 0)})

    def test_sales_after_the_download_are_not_undone(self):
        price_only = self.edited_export(lambda sheet: self.put(sheet, "price", 16))
        counted = self.edited_export(lambda sheet: self.put(sheet, "stock", 50))
        adjust_stock(self.pen["id"], 30, self.db_path)
        self.apply(price_only)
        self.assertEqual((self.product("SP0007")["stock_quantity"], self.product("SP0007")["selling_price"]), (30, 16))
        warning = " ".join(self.preview(counted)["rows"][0]["warnings"])
        self.assertIn("كان 40 وبقى 30", warning)

    def test_blank_cells_keep_existing_values(self):
        self.apply(make_file({"sku": "sp0007", "price": 20}))
        pen = self.product("SP0007")
        self.assertEqual((pen["name"], pen["cost_price"], pen["selling_price"], pen["stock_quantity"]), ("قلم", 8, 20, 40))
        self.assertEqual(self.units("SP0007")["Dozen"], (12, 96, 170, 0))

    def test_row_errors_name_the_problem(self):
        new = {"name": "جديد", "category": "أكواب", "cost": 1, "price": 2}
        cases = [
            ({"name": "جديد"}, "مطلوب"),
            ({**new, "name": "قلم"}, "SP0007"),
            ({**new, "price": "abc"}, "سعر بيع القطعة"),
            ({**new, "cost": -1}, "سالبة"),
            ({**new, "stock": 1.5}, "رقماً صحيحاً"),
            ({**new, "supplier": "مجهول"}, "غير موجود"),
            ({**new, "unit1": "شوال", "pieces1": 5}, "غير معروفة"),
            ({**new, "unit1": "كرتونة"}, "عدد القطع"),
            ({**new, "unit1": "كرتونة", "pieces1": 1}, "2 أو أكتر"),
            ({**new, "pieces1": 5}, "اكتب اسم"),
            ({**new, "unit1": "علبة", "pieces1": 5, "unit2": "علبة", "pieces2": 6}, "مكررة"),
            ({**new, "category_code": "12"}, "رمز الفئة"),
            ({**new, "sku": "A B"}, "مسافات"),
        ]
        for row, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(expected, self.errors(row)[0])
        self.assertIn("سطر 2", self.errors(new, new)[1])
        self.assertIn("سطر 2", self.errors({**new, "sku": "X1"}, {**new, "name": "آخر", "sku": "x1"})[1])

    def test_one_bad_row_saves_nothing(self):
        content = make_file(CUP, {**CUP, "name": "ناقص", "price": None})
        self.assertIn("الأخطاء", self.apply_refused(content))
        self.assertEqual(len(get_all_products(self.db_path)), 1)

    def test_failure_while_saving_rolls_everything_back(self):
        content = make_file({**CUP, "name": "أول"}, {**CUP, "name": "تاني"})
        digest = self.preview(content)["digest"]
        real, calls = product_import.insert_product, []

        def fail_second(*args, **kwargs):
            calls.append(1)
            return (False, "خطأ") if len(calls) == 2 else real(*args, **kwargs)

        with patch.object(product_import, "insert_product", fail_second):
            self.assertFalse(apply_import(content, digest, self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT (SELECT COUNT(*) FROM products), (SELECT COUNT(*) FROM categories)").fetchone(), (1, 1))

    def test_changes_after_the_preview_need_a_new_preview(self):
        content = make_file(CUP)
        digest = self.preview(content)["digest"]
        self.assertTrue(apply_import(content, digest, self.db_path)[0])
        ok, message = apply_import(content, digest, self.db_path)
        self.assertFalse(ok)
        self.assertIn("المعاينة", message)
        self.assertEqual(len(get_all_products(self.db_path)), 2)

    def test_arabic_digits_separators_and_formulas(self):
        self.apply(make_file({**CUP, "cost": "١٫٢٥", "stock": "2,000"}))
        self.assertEqual((self.product("CUP0001")["cost_price"], self.product("CUP0001")["stock_quantity"]), (1.25, 2000))
        self.assertIn("معادلة", self.errors({**CUP, "name": "معادلة", "cost": "=1150/1000"})[0])

    def test_names_that_look_like_formulas_stay_text(self):
        add_product("X1", "=1+1", None, 1, 2, 0, 0, None, db_path=self.db_path)
        self.assertEqual(self.preview(build_workbook(self.db_path, True))["counts"]["same"], 2)

    def test_existing_products_that_share_a_name_are_not_errors(self):
        add_product("X1", "قلم", None, 1, 2, 0, 0, None, db_path=self.db_path)
        self.assertEqual(self.preview(build_workbook(self.db_path, True))["counts"], {"add": 0, "update": 0, "same": 2, "error": 0})

    def test_skus_that_differ_only_in_case_are_separate_products(self):
        connection = sqlite3.connect(self.db_path)
        connection.execute("INSERT INTO products (sku, name, category_id, cost_price, selling_price, stock_quantity) VALUES ('Sp0007', 'ممحاة', ?, 1, 2, 3)", (self.pens,))
        connection.commit()
        connection.close()
        init_db(self.db_path, seed_sample_data=False)
        self.assertEqual(self.preview(build_workbook(self.db_path, True))["counts"], {"add": 0, "update": 0, "same": 2, "error": 0})
        self.apply(self.edited_export(lambda sheet: self.put(sheet, "stock", 9, row=3)))
        self.assertEqual((self.product("SP0007")["stock_quantity"], self.product("Sp0007")["stock_quantity"]), (40, 9))
        self.assertEqual(self.errors({"sku": "sP0007", "price": 5})[0].count("مطلوب"), 3)

    def test_a_bad_piece_count_is_reported_once(self):
        text = self.errors({**CUP, "pieces1": "-"})[0]
        self.assertIn("غير صحيحة", text)
        self.assertNotIn("اكتب", text)

    def test_unreadable_files_are_refused(self):
        other = Workbook()
        other.active.append(["a", "b"])
        for content in (b"", b"not excel", save(other), make_file(), b"x" * (product_import.MAX_BYTES + 1)):
            self.assertFalse(preview_import(content, self.db_path)[0])

    def test_api_is_for_managers(self):
        passwords = {"manager": secrets.token_urlsafe(16), "cashier": secrets.token_urlsafe(16)}
        environment = {"STORE_DB_PATH": self.db_path, "STORE_MANAGER_PASSWORD": passwords["manager"], "STORE_CASHIER_PASSWORD": passwords["cashier"]}
        with patch.dict(os.environ, environment):
            from api.app import create_app

            with TestClient(create_app()) as client:
                url, content = "/api/product-import", make_file(CUP)
                self.assertEqual(client.post(f"{url}/preview", content=content).status_code, 401)
                client.post("/api/auth/login", json={"username": "cashier", "password": passwords["cashier"]})
                self.assertEqual(client.get(f"{url}/template").status_code, 403)
                self.assertEqual(client.post(f"{url}/preview", content=content).status_code, 403)
                client.post("/api/auth/login", json={"username": "manager", "password": passwords["manager"]})
                self.assertEqual(load_workbook(BytesIO(client.get(f"{url}/template").content)).sheetnames[0], DATA_SHEET)
                self.assertEqual(client.post(f"{url}/preview", content=b"x" * (product_import.MAX_BYTES + 1)).status_code, 413)
                digest = client.post(f"{url}/preview", content=content).json()["digest"]
                self.assertEqual(client.post(f"{url}/apply?digest=wrong", content=content).status_code, 400)
                self.assertEqual(client.post(f"{url}/apply?digest={digest}", content=content).json(), {"added": 1, "updated": 0})


if __name__ == "__main__":
    unittest.main()
