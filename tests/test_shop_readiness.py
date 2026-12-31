import base64
import os
import secrets
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core import backup
from core.db import add_product, get_product_units, init_db
from tools import shop_setup


class ShopTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.db_path = str(self.root / "shop.db")
        init_db(self.db_path, seed_sample_data=False)
        self.passwords = {"manager": secrets.token_urlsafe(16), "cashier": secrets.token_urlsafe(16)}
        patcher = patch.dict(os.environ, {
            "STORE_DB_PATH": self.db_path,
            "STORE_MANAGER_PASSWORD": self.passwords["manager"],
            "STORE_CASHIER_PASSWORD": self.passwords["cashier"],
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_app(self):
        from api.app import create_app
        from api.routers.auth import reset_login_throttle

        reset_login_throttle()
        self.addCleanup(reset_login_throttle)
        client = TestClient(create_app())
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def login(self, client, username, password=None):
        return client.post("/api/auth/login", json={"username": username, "password": password or self.passwords[username]})


class SettingsTests(ShopTestCase):
    def setUp(self):
        super().setUp()
        added, product = add_product("P1", "منتج", None, 4, 10.05, 50, 1, None, db_path=self.db_path)
        self.assertTrue(added, product)
        self.product_id = product["id"]
        self.unit_id = get_product_units(self.product_id, db_path=self.db_path)[0]["id"]
        self.client = self.open_app()
        self.assertEqual(self.login(self.client, "manager").status_code, 200)
        self.assertEqual(self.client.post("/api/pos/session", json={"opening_balance": 0}).status_code, 200)

    def sell(self, tax, total):
        return self.client.post("/api/pos/sales", json={
            "customer_id": None, "discount": 0, "tax_amount": tax, "total_amount": total, "payment_method": "كاش",
            "items": [{"product_id": self.product_id, "product_unit_id": self.unit_id, "quantity": 1, "unit_price": 10.05}],
        })

    def set_tax(self, percent):
        return self.client.put("/api/settings", json={"tax_percent": percent})

    def test_tax_starts_at_eight_and_new_invoices_follow_the_setting(self):
        self.assertEqual(self.client.get("/api/settings").json()["tax_percent"], "8")
        first = self.sell(0.80, 10.85)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.set_tax("14").json()["tax_percent"], "14")
        self.assertEqual(self.sell(0.80, 10.85).status_code, 400)
        self.assertEqual(self.sell(1.41, 11.46).status_code, 200)
        self.assertEqual(self.set_tax("0").status_code, 200)
        self.assertEqual(self.sell(0, 10.05).status_code, 200)
        old = self.client.get(f"/api/sales/{first.json()['id']}").json()["sale"]
        self.assertEqual((old["tax_amount"], old["total_amount"]), (0.8, 10.85))

    def test_invalid_settings_are_refused(self):
        for value in ("-1", "101", "abc", "", "NaN", "1.234"):
            self.assertEqual(self.set_tax(value).status_code, 400, value)
        self.assertEqual(self.client.put("/api/settings", json={"receipt_paper": "70"}).status_code, 400)
        self.assertEqual(self.client.put("/api/settings", json={"receipt_paper": "A5"}).json()["receipt_paper"], "A5")
        self.assertEqual(self.client.put("/api/settings", json={"store_name": "x" * 81}).status_code, 400)
        self.assertEqual(self.set_tax("14.50").json()["tax_percent"], "14.5")
        self.assertEqual(self.client.put("/api/settings", json={"store_name": " محل "}).json()["store_name"], "محل")

    def test_program_name_shows_before_login_and_only_the_manager_changes_it(self):
        from api.app import create_app

        visitor = TestClient(create_app())
        default = {"app_name": "إدارة المتجر", "app_tagline": "نظام الإدارة الاحترافي", "logo": None, "print_logo": None}
        self.assertEqual(visitor.get("/api/branding").json(), default)
        self.assertEqual(self.client.put("/api/settings", json={"app_name": " محلنا ", "app_tagline": ""}).status_code, 200)
        self.assertEqual(visitor.get("/api/branding").json(), {"app_name": "محلنا", "app_tagline": "", "logo": None, "print_logo": None})
        self.assertEqual(self.client.put("/api/settings", json={"app_name": "x" * 41}).status_code, 400)
        self.assertEqual(self.client.put("/api/settings", json={"app_name": "  "}).json()["app_name"], default["app_name"])
        self.assertEqual(visitor.get("/api/settings").status_code, 401)
        self.assertEqual(visitor.put("/api/settings", json={"app_name": "غريب"}).status_code, 401)

    def test_logo_is_kept_with_the_data_and_only_a_manager_changes_it(self):
        from api.app import create_app

        visitor, png = TestClient(create_app()), b"\x89PNG\r\n\x1a\n" + b"x" * 100
        path = "/api/branding/logo"
        self.assertEqual(visitor.put(path, content=png).status_code, 401)
        self.assertEqual(self.client.put(path, content=png).status_code, 200)
        self.assertEqual(visitor.get("/api/branding").json()["logo"], "data:image/png;base64," + base64.b64encode(png).decode())
        self.assertNotIn("logo_png", self.client.get("/api/settings").json())
        self.assertIsNone(visitor.get("/api/branding").json()["print_logo"])
        self.assertEqual(self.client.put(f"{path}?kind=print", content=png + b"p").status_code, 200)
        self.assertEqual(self.client.put(f"{path}?kind=other", content=png).status_code, 400)
        both = visitor.get("/api/branding").json()
        self.assertNotEqual(both["logo"], both["print_logo"])
        for bad in (b"", b"<svg onload='x'/>", png + b"x" * 1024 * 1024):
            self.assertEqual(self.client.put(path, content=bad).status_code, 400)
        self.assertEqual(self.client.put("/api/settings", json={"receipt_logo": "2"}).status_code, 400)
        self.assertEqual(self.client.put("/api/settings", json={"receipt_logo": "0"}).json()["receipt_logo"], "0")
        self.assertEqual(self.client.delete(path).status_code, 200)
        left = visitor.get("/api/branding").json()
        self.assertEqual((left["logo"], left["print_logo"]), (None, both["print_logo"]))
        self.assertEqual(self.login(self.client, "cashier").status_code, 200)
        self.assertEqual(self.client.put(path, content=png).status_code, 403)
        self.assertEqual(self.client.delete(path).status_code, 403)

    def test_cashier_can_read_but_not_change(self):
        self.assertEqual(self.login(self.client, "cashier").status_code, 200)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        self.assertEqual(self.set_tax("0").status_code, 403)
        self.assertEqual(self.client.get("/api/backups").status_code, 403)


class PasswordTests(ShopTestCase):
    def test_own_password_needs_the_current_one_and_signs_out_other_devices(self):
        here, elsewhere = self.open_app(), self.open_app()
        for client in (here, elsewhere):
            self.assertEqual(self.login(client, "cashier").status_code, 200)
        new_password = secrets.token_urlsafe(16)
        change = lambda current, new: here.post("/api/auth/password", json={"current_password": current, "new_password": new})
        self.assertEqual(change("wrong", new_password).status_code, 400)
        self.assertEqual(change(self.passwords["cashier"], "abc").status_code, 400)
        self.assertEqual(change(self.passwords["cashier"], "").status_code, 400)
        self.assertEqual(change(self.passwords["cashier"], new_password).status_code, 200)
        self.assertEqual(here.get("/api/auth/me").status_code, 200)
        self.assertEqual(elsewhere.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.login(elsewhere, "cashier").status_code, 401)
        self.assertEqual(self.login(elsewhere, "cashier", new_password).status_code, 200)

    def test_guessing_the_current_password_is_throttled(self):
        client = self.open_app()
        self.login(client, "cashier")
        codes = [client.post("/api/auth/password", json={"current_password": "x", "new_password": "long-enough"}).status_code for _ in range(9)]
        self.assertEqual(codes, [400] * 8 + [429])


class BackupTests(ShopTestCase):
    def test_app_backs_up_at_start_and_stop_and_on_request(self):
        folder, extra = self.root / "backups", self.root / "usb"
        with patch.dict(os.environ, {"STORE_BACKUP_DIR": str(folder), "STORE_BACKUP_EXTRA_DIR": str(extra)}):
            from api.app import create_app

            with TestClient(create_app()) as client:
                self.assertEqual(self.login(client, "manager").status_code, 200)
                status = client.post("/api/backups")
                self.assertEqual(status.status_code, 200, status.text)
                self.assertEqual((status.json()["count"], status.json()["error"]), (1, None))
                client.post("/api/suppliers", json={"name": "آخر مورد", "phone": "1"})
        name = f"store_{datetime.now():%Y-%m-%d}.db"
        for directory in (folder, extra):
            self.assertEqual([path.name for path in directory.iterdir()], [name])
            connection = sqlite3.connect(directory / name)
            try:
                self.assertEqual(connection.execute("SELECT name FROM suppliers").fetchall(), [("آخر مورد",)])
            finally:
                connection.close()

    def test_only_the_last_days_are_kept_and_other_files_stay(self):
        folder = self.root / "backups"
        folder.mkdir()
        for day in range(1, 41):
            (folder / f"store_{datetime.now() - timedelta(days=day):%Y-%m-%d}.db").write_bytes(b"old")
        (folder / "before_update_1.db").write_bytes(b"keep")
        with patch.dict(os.environ, {"STORE_BACKUP_DIR": str(folder)}):
            self.assertTrue(backup.run_backup(self.db_path)[0])
        self.assertEqual(len(list(folder.glob("store_*.db"))), backup.KEEP_DAYS)
        self.assertTrue((folder / "before_update_1.db").exists())
        self.assertTrue((folder / f"store_{datetime.now():%Y-%m-%d}.db").stat().st_size > 1000)

    def test_a_damaged_database_does_not_replace_a_good_backup(self):
        folder = self.root / "backups"
        damaged = self.root / "damaged.db"
        damaged.write_bytes(b"not a database" * 500)
        with patch.dict(os.environ, {"STORE_BACKUP_DIR": str(folder)}):
            self.assertTrue(backup.run_backup(self.db_path)[0])
            good = next(folder.iterdir()).read_bytes()
            ok, status = backup.run_backup(str(damaged))
        self.assertFalse(ok)
        self.assertTrue(status["error"])
        self.assertEqual([path.read_bytes() for path in folder.iterdir()], [good])

    def test_missing_usb_keeps_the_main_backup_and_warns(self):
        blocker = self.root / "file"
        blocker.write_bytes(b"")
        with patch.dict(os.environ, {"STORE_BACKUP_DIR": str(self.root / "backups"), "STORE_BACKUP_EXTRA_DIR": str(blocker / "usb")}):
            ok, status = backup.run_backup(self.db_path)
        self.assertTrue(ok)
        self.assertEqual(status["count"], 1)
        self.assertIn("النسخة الثانية", status["error"])

    def test_backups_are_off_outside_the_shop(self):
        self.assertIsNone(backup.backup_directory(self.db_path))


class ShopSetupTests(ShopTestCase):
    def test_existing_shop_database_is_never_replaced(self):
        source, shop = self.root / "source.db", self.root / "data" / "store.db"
        backup.copy_database(self.db_path, source)
        self.assertEqual(shop_setup.main(["prepare", str(shop), "--from", str(source)]), 2)
        self.assertFalse(shop.exists())
        from core.auth import seed_default_users

        seed_default_users(str(source))
        self.assertEqual(shop_setup.main(["prepare", str(shop), "--from", str(source)]), 0)
        before = shop.read_bytes()
        add_product("P2", "جديد", None, 1, 2, 1, 1, None, db_path=str(source))
        self.assertEqual(shop_setup.main(["prepare", str(shop), "--from", str(source)]), 0)
        self.assertEqual(shop.read_bytes(), before)

    def test_empty_shop_has_no_sample_products(self):
        shop = self.root / "new" / "store.db"
        self.assertEqual(shop_setup.main(["prepare", str(shop)]), 0)
        self.assertEqual(shop_setup._counts(shop), (2, 0, 0))


if __name__ == "__main__":
    unittest.main()
