import os
import sqlite3
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.auth import seed_default_users
from core.cutover import current_cutover_state
from core.db import add_category, add_product, get_top_selling_products_data, init_db, set_product_base_unit
from core.phase1_foundation import production_database_path
from core.phase3_purchasing import approve_opening_balance, post_verified_opening_balance, prepare_opening_balance
from core.phase6_catalog import migrate_phase6
from staging.bootstrap import prepare_staging_database
from staging.guard import StagingDatabaseRefused, resolve_staging_database


class StagingGuardTests(unittest.TestCase):
    def test_relative_and_production_paths_are_refused_without_opening_them(self):
        with self.assertRaises(StagingDatabaseRefused):
            resolve_staging_database("store.db")
        with self.assertRaises(StagingDatabaseRefused):
            resolve_staging_database("")
        with self.assertRaises(StagingDatabaseRefused):
            resolve_staging_database(str(production_database_path()))

    def test_absolute_temporary_path_is_accepted(self):
        root = Path(tempfile.mkdtemp(prefix="phase6b-guard-"))
        resolved = resolve_staging_database(str(root / "staging.db"))
        self.assertTrue(Path(resolved).is_absolute())
        self.assertNotEqual(Path(resolved), production_database_path().resolve())


class SkuTests(unittest.TestCase):
    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.remove(self.db_path)
        init_db(self.db_path, seed_sample_data=False)

    def test_blank_sku_uses_category_code_and_keeps_existing_skus(self):
        self.assertTrue(add_category("Snacks", "snacks", db_path=self.db_path, code="sn")[0])
        connection = sqlite3.connect(self.db_path)
        try:
            category_id = connection.execute("SELECT id FROM categories WHERE code='SN'").fetchone()[0]
        finally:
            connection.close()
        self.assertTrue(add_product("SN0005", "Existing", category_id, 1, 2, 0, 1, None, db_path=self.db_path)[0])
        created = add_product("", "Generated", category_id, 1, 2, 0, 1, None, db_path=self.db_path)
        self.assertTrue(created[0], created[1])
        self.assertEqual(created[1]["sku"], "SN0006")
        connection = sqlite3.connect(self.db_path)
        try:
            stored = connection.execute("SELECT sku FROM products WHERE name='Existing'").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(stored, "SN0005")

    def test_concurrent_allocation_does_not_duplicate_skus(self):
        self.assertTrue(add_category("Drinks", "", db_path=self.db_path, code="DR")[0])
        connection = sqlite3.connect(self.db_path)
        try:
            category_id = connection.execute("SELECT id FROM categories WHERE code='DR'").fetchone()[0]
        finally:
            connection.close()
        results = []

        def create(index):
            results.append(add_product("", f"Item {index}", category_id, 1, 2, 0, 1, None, db_path=self.db_path))

        threads = [threading.Thread(target=create, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        skus = [payload["sku"] for ok, payload in results if ok]
        self.assertEqual(len(skus), 8, results)
        self.assertEqual(len(set(skus)), 8)

    def test_post_cutover_generated_product_starts_unvalued(self):
        root = Path(tempfile.mkdtemp(prefix="phase6b-sku-"))
        database = str(root / "staging.db")
        with patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            prepare_staging_database(database, "decimal")
            self.assertTrue(add_category("Paper", "", db_path=database, code="SH")[0])
            connection = sqlite3.connect(database)
            try:
                category_id = connection.execute("SELECT id FROM categories WHERE code='SH'").fetchone()[0]
            finally:
                connection.close()
            refused = add_product("", "Rejected", category_id, 9, 12, 5, 1, None, db_path=database, base_unit_name="Sheet")
            self.assertFalse(refused[0])
            created = add_product("", "Sheet", category_id, 9, 12, 0, 1, None, db_path=database, base_unit_name="Sheet")
            self.assertTrue(created[0], created[1])
            connection = sqlite3.connect(database)
            try:
                row = connection.execute("SELECT sku, stock_quantity, stock_quantity_decimal, average_cost, inventory_origin FROM products WHERE id=?", (created[1]["id"],)).fetchone()
            finally:
                connection.close()
        self.assertEqual(row[0], "SH0001")
        self.assertEqual(row[1], 0)
        self.assertEqual(Decimal(row[2]), Decimal("0"))
        self.assertIsNone(row[3])
        self.assertEqual(row[4], "POST_CUTOVER")


class PrecisionTests(unittest.TestCase):
    def test_repeated_fractional_quantities_stay_exact_text(self):
        handle, database = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.remove(database)
        init_db(database, seed_sample_data=False)
        self.assertTrue(add_product("TINY", "Tiny", None, 1, 2, 1, 0, None, db_path=database)[0])
        connection = sqlite3.connect(database)
        try:
            product_id = connection.execute("SELECT id FROM products WHERE sku='TINY'").fetchone()[0]
            connection.execute("INSERT INTO sales (sale_date, total_amount, discount, tax_amount, payment_method) VALUES ('2026-10-28', 1, 0, 0, 'كاش')")
            sale_id = connection.execute("SELECT id FROM sales").fetchone()[0]
            connection.execute("INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal, pieces_per_unit, base_quantity) VALUES (?, ?, 1, 2, 2, 1, 1)", (sale_id, product_id))
            for _ in range(3):
                connection.execute(
                    """
                    INSERT INTO phase4_sale_lines (
                        sale_id, product_id, product_unit_id, unit_name, quantity_decimal, conversion_factor_decimal,
                        base_quantity_decimal, unit_price_decimal, subtotal_decimal, discount_amount_decimal,
                        tax_amount_decimal, base_unit_cost, cogs_amount
                    ) VALUES (?, ?, NULL, 'Piece', '0.0001', '1.0000', '0.0001', '0.01', '0.000001', '0.00', '0.00', '1.000000', '0.00000010')
                    """,
                    (sale_id, product_id),
                )
            connection.commit()
        finally:
            connection.close()
        names, quantities = get_top_selling_products_data(limit=5, db_path=database)
        self.assertEqual(quantities[names.index("Tiny")], "1.0003")
        self.assertNotIsInstance(quantities[0], float)


class StaleOpeningTests(unittest.TestCase):
    def test_changed_count_is_marked_stale_and_is_not_approved(self):
        handle, database = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.remove(database)
        init_db(database, seed_sample_data=False)
        self.assertTrue(add_product("STALE", "Stale", None, 3, 4, 10, 1, None, db_path=database)[0])
        connection = sqlite3.connect(database)
        try:
            product_id = connection.execute("SELECT id FROM products WHERE sku='STALE'").fetchone()[0]
            base_unit = connection.execute("SELECT id FROM units WHERE name='Piece'").fetchone()
        finally:
            connection.close()
        if base_unit is None:
            from core.db import ensure_product_unit

            ensure_product_unit(product_id, "Piece", 1, db_path=database)
        set_product_base_unit(product_id, "Piece", db_path=database)
        connection = sqlite3.connect(database)
        try:
            base_unit_id = connection.execute("SELECT base_unit_id FROM products WHERE id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()
        root = Path(database).parent
        backup = str(root / "stale-backup.db")
        source = sqlite3.connect(database)
        target = sqlite3.connect(backup)
        try:
            with target:
                source.backup(target)
        finally:
            source.close()
            target.close()
        from core.cutover import freeze_legacy_stock, verify_cutover_backup

        prepared = prepare_opening_balance(product_id, "10", "3.000000", "stale-prepare", database, verified_by="auditor", base_unit_id=base_unit_id, verification_date="2026-10-28 12:00:00")
        self.assertTrue(prepared[0], prepared[1])
        connection = sqlite3.connect(database)
        try:
            connection.execute("UPDATE products SET stock_quantity=7 WHERE id=?", (product_id,))
            connection.commit()
        finally:
            connection.close()
        self.assertTrue(verify_cutover_backup(database, backup, "auditor")[0])
        self.assertTrue(freeze_legacy_stock(database, "auditor")[0])
        approved = approve_opening_balance(product_id, database, "auditor")
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            posted = post_verified_opening_balance(product_id, "10", "3.000000", "stale-post", database, verified_by="auditor", base_unit_id=base_unit_id, verification_date="2026-10-28 12:00:00")
        connection = sqlite3.connect(database)
        try:
            status, decimal_qty = connection.execute("SELECT preparation_status, quantity_decimal FROM opening_balances WHERE product_id=?", (product_id,)).fetchone()
            stock = connection.execute("SELECT stock_quantity_decimal FROM products WHERE id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertFalse(approved[0])
        self.assertEqual(status, "STALE")
        self.assertFalse(posted[0])
        self.assertIsNone(stock)
        self.assertEqual(decimal_qty, "10.0000")


class RecoveryDrillTests(unittest.TestCase):
    def test_restoring_the_verified_backup_discards_later_documents(self):
        root = Path(tempfile.mkdtemp(prefix="phase6b-recover-"))
        database = str(root / "staging.db")
        with patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            prepare_staging_database(database, "decimal")
        restored = str(root / "restored.db")
        source = sqlite3.connect(database + ".backup")
        target = sqlite3.connect(restored)
        try:
            with target:
                source.backup(target)
        finally:
            source.close()
            target.close()
        self.assertEqual(current_cutover_state(restored), "LEGACY_ACTIVE")
        self.assertEqual(current_cutover_state(database), "DECIMAL_ACTIVE")


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.remove(self.db_path)
        self.previous_db = os.environ.get("STORE_DB_PATH")
        self.previous_manager = os.environ.get("STORE_MANAGER_PASSWORD")
        self.previous_cashier = os.environ.get("STORE_CASHIER_PASSWORD")
        os.environ["STORE_DB_PATH"] = self.db_path
        os.environ["STORE_MANAGER_PASSWORD"] = "manager123"
        os.environ["STORE_CASHIER_PASSWORD"] = "cashier123"
        init_db(self.db_path, seed_sample_data=False)
        seed_default_users(self.db_path)

    def tearDown(self):
        if self.previous_db is None:
            os.environ.pop("STORE_DB_PATH", None)
        else:
            os.environ["STORE_DB_PATH"] = self.previous_db
        if self.previous_manager is None:
            os.environ.pop("STORE_MANAGER_PASSWORD", None)
        else:
            os.environ["STORE_MANAGER_PASSWORD"] = self.previous_manager
        if self.previous_cashier is None:
            os.environ.pop("STORE_CASHIER_PASSWORD", None)
        else:
            os.environ["STORE_CASHIER_PASSWORD"] = self.previous_cashier

    def test_cashier_cannot_post_manager_or_financial_operations(self):
        from api.app import app

        with TestClient(app) as client:
            self._cashier_boundaries(client)

    def _cashier_boundaries(self, client):
        anonymous = client.post("/api/products", json={"sku": "X", "name": "X", "cost_price": 1, "selling_price": 2, "stock_quantity": 0, "reorder_level": 1})
        self.assertEqual(anonymous.status_code, 401)
        cashier = client.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"})
        self.assertEqual(cashier.status_code, 200)
        for method, path, body in (
            ("post", "/api/products", {"sku": "X", "name": "X", "cost_price": 1, "selling_price": 2, "stock_quantity": 0, "reorder_level": 1}),
            ("get", "/api/operations/readiness", None),
            ("post", "/api/purchase-orders/1/receive-decimal", {"posting_key": "cashier-key"}),
            ("get", "/api/analytics/export.csv", None),
        ):
            response = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
            self.assertEqual(response.status_code, 403, path)
        client.post("/api/auth/logout")
        manager = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
        self.assertEqual(manager.status_code, 200)
        readiness = client.get("/api/operations/readiness")
        self.assertEqual(readiness.status_code, 200)

    def test_login_screen_does_not_publish_default_passwords(self):
        source = Path(__file__).resolve().parents[1].joinpath("frontend", "src", "pages", "LoginPage.tsx").read_text(encoding="utf-8")
        self.assertNotIn("manager123", source)
        self.assertNotIn("cashier123", source)

    def test_migration_25_is_idempotent_and_refuses_production(self):
        migrate_phase6(self.db_path)
        migrate_phase6(self.db_path)
        connection = sqlite3.connect(self.db_path)
        try:
            count = connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=25").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 1)
        from core.phase1_foundation import ProductionMigrationBlocked

        with self.assertRaises(ProductionMigrationBlocked):
            migrate_phase6(production_database_path())


if __name__ == "__main__":
    unittest.main()
