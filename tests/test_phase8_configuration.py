import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from api.routers.auth import reset_login_throttle
from core.db import add_product, ensure_product_unit, init_db, record_sale
from core.decimals import FRACTIONAL_POSTING_ENABLED, WEIGHTED_AVERAGE_COST_ENABLED
from core.phase1_foundation import ProductionMigrationBlocked, migration_target_refused, production_database_path
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE, decimal_cutover_enabled
from core.phase8_configuration import (
    approve_configuration,
    mark_configuration_reviewed,
    mark_cutover_revalidation_required,
    migrate_phase8,
    revise_configuration,
    save_configuration_draft,
    update_unit_selling_prices,
)
from tools.phase8_migration_rehearsal import rehearse_migration


def _temp_db():
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    os.remove(path)
    init_db(path, seed_sample_data=False)
    return path


def _product(db_path, sku="P8", stock=5, cost=4, selling=8):
    ok, result = add_product(sku, sku, None, cost, selling, stock, 1, None, db_path=db_path)
    if not ok:
        raise AssertionError(result)
    ensure_product_unit(result if isinstance(result, int) else _product_id(db_path, sku), "Piece", 1, cost_price=cost, selling_price=selling, is_default=True, db_path=db_path)
    return _product_id(db_path, sku)


def _product_id(db_path, sku):
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute("SELECT id FROM products WHERE sku=?", (sku,)).fetchone()[0]
    finally:
        connection.close()


def _ids(db_path, product_id):
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT pu.id, pu.unit_id FROM product_units pu
            JOIN units u ON u.id = pu.unit_id
            WHERE pu.product_id=? AND u.name='Piece'
            """,
            (product_id,),
        ).fetchone()
        return row[0], row[1]
    finally:
        connection.close()


def _fingerprint(db_path, product_id):
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price FROM products WHERE id=?",
            (product_id,),
        ).fetchone()
    finally:
        connection.close()


class ConfigurationDraftTests(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db()
        self.product_id = _product(self.db_path)
        self.product_unit_id, self.unit_id = _ids(self.db_path, self.product_id)

    def test_draft_survives_a_legacy_sale_without_decimal_stock(self):
        saved = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=self.unit_id,
            physical_count_quantity=None,
            opening_cost=None,
            lines=[self._line()],
        )
        self.assertTrue(saved[0], saved[1])
        before = _fingerprint(self.db_path, self.product_id)
        posted, sale_id = record_sale(
            None,
            [{"product_id": self.product_id, "product_unit_id": self.product_unit_id, "quantity": 1, "unit_price": 8, "subtotal": 8}],
            8,
            0,
            0,
            "كاش",
            db_path=self.db_path,
        )
        self.assertTrue(posted, sale_id)
        after = _fingerprint(self.db_path, self.product_id)
        self.assertEqual(after[0], before[0] - 1)
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[2], before[2])
        self.assertEqual(after[3], before[3])
        connection = sqlite3.connect(self.db_path)
        try:
            status = connection.execute(
                "SELECT status FROM inventory_configuration_revisions WHERE product_id=?",
                (self.product_id,),
            ).fetchone()[0]
            invoice = connection.execute("SELECT unit_price, quantity FROM sale_items WHERE sale_id=?", (sale_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(status, "DRAFT")
        self.assertEqual(invoice, (8, 1))

    def test_base_unit_and_conversion_validation(self):
        rejected = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=99999,
            lines=[self._line()],
        )
        self.assertFalse(rejected[0])
        rejected = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=self.unit_id,
            lines=[self._line(conversion_factor="1.00001")],
        )
        self.assertFalse(rejected[0])
        rejected = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=self.unit_id,
            lines=[self._line(conversion_factor="0")],
        )
        self.assertFalse(rejected[0])
        rejected = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=self.unit_id,
            lines=[self._line(conversion_factor="2")],
        )
        self.assertFalse(rejected[0])

    def test_price_edit_does_not_change_inventory_or_the_historical_invoice(self):
        posted, sale_id = record_sale(
            None,
            [{"product_id": self.product_id, "product_unit_id": self.product_unit_id, "quantity": 1, "unit_price": 8, "subtotal": 8}],
            8,
            0,
            0,
            "كاش",
            db_path=self.db_path,
        )
        self.assertTrue(posted, sale_id)
        before = _fingerprint(self.db_path, self.product_id)
        updated = update_unit_selling_prices(
            self.product_id,
            [{"product_unit_id": self.product_unit_id, "selling_price": "9.50"}],
            "manager",
            self.db_path,
        )
        self.assertTrue(updated[0], updated[1])
        self.assertEqual(_fingerprint(self.db_path, self.product_id), before)
        connection = sqlite3.connect(self.db_path)
        try:
            price = connection.execute("SELECT selling_price FROM products WHERE id=?", (self.product_id,)).fetchone()[0]
            invoice = connection.execute("SELECT unit_price, subtotal, quantity FROM sale_items WHERE sale_id=?", (sale_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(price, 9.5)
        self.assertEqual(invoice, (8, 8, 1))

    def test_blank_is_not_zero_and_zero_requires_authorization(self):
        saved = save_configuration_draft(self.product_id, "manager", self.db_path, lines=[self._line()])
        self.assertTrue(saved[0], saved[1])
        connection = sqlite3.connect(self.db_path)
        try:
            quantity, cost = connection.execute(
                "SELECT physical_count_quantity, opening_cost FROM inventory_configuration_revisions WHERE product_id=?",
                (self.product_id,),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNone(quantity)
        self.assertIsNone(cost)
        rejected = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            physical_count_quantity="0",
            opening_cost="0",
            lines=[self._line()],
        )
        self.assertFalse(rejected[0])
        saved = save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            physical_count_quantity="0",
            physical_count_unit_id=self.unit_id,
            opening_cost="0",
            zero_count_authorized=True,
            zero_cost_authorized=True,
            notes="empty shelf",
            lines=[self._line()],
        )
        self.assertTrue(saved[0], saved[1])
        connection = sqlite3.connect(self.db_path)
        try:
            quantity, cost = connection.execute(
                "SELECT physical_count_quantity, opening_cost FROM inventory_configuration_revisions WHERE product_id=?",
                (self.product_id,),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(quantity, "0.0000")
        self.assertEqual(cost, "0.000000")

    def test_approval_does_not_post_and_revision_keeps_the_old_row(self):
        saved = self._ready_draft()
        self.assertTrue(saved[0], saved[1])
        reviewed = mark_configuration_reviewed(self.product_id, "reviewer", "manager", self.db_path)
        self.assertTrue(reviewed[0], reviewed[1])
        approved = approve_configuration(self.product_id, "approver", "manager", self.db_path)
        self.assertTrue(approved[0], approved[1])
        self.assertFalse(approved[1]["posted"])
        self.assertEqual(_fingerprint(self.db_path, self.product_id)[1], None)
        self.assertEqual(_fingerprint(self.db_path, self.product_id)[2], None)
        connection = sqlite3.connect(self.db_path)
        try:
            openings = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(openings, 0)
        edited = save_configuration_draft(self.product_id, "manager", self.db_path, lines=[self._line()])
        self.assertFalse(edited[0])
        marked = mark_cutover_revalidation_required(self.product_id, "manager", self.db_path)
        self.assertTrue(marked[0], marked[1])
        self.assertEqual(marked[1]["status"], "CUTOVER_REVALIDATION_REQUIRED")
        revised = revise_configuration(self.product_id, "manager", self.db_path)
        self.assertTrue(revised[0], revised[1])
        connection = sqlite3.connect(self.db_path)
        try:
            rows = connection.execute(
                "SELECT revision_number, status, is_current FROM inventory_configuration_revisions WHERE product_id=? ORDER BY revision_number",
                (self.product_id,),
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(rows, [(1, "CUTOVER_REVALIDATION_REQUIRED", 0), (2, "DRAFT", 1)])

    def _line(self, conversion_factor="1.0000", confirmed=True):
        return {
            "product_unit_id": self.product_unit_id,
            "conversion_factor": conversion_factor,
            "selling_price": "8.00",
            "is_purchase_unit": True,
            "conversion_confirmed": confirmed,
        }

    def _ready_draft(self):
        return save_configuration_draft(
            self.product_id,
            "manager",
            self.db_path,
            base_unit_id=self.unit_id,
            physical_count_quantity="4.0000",
            physical_count_unit_id=self.unit_id,
            opening_cost="3.250000",
            notes="shelf count",
            prepared_by="counter",
            lines=[self._line()],
        )


class ConfigurationAccessTests(unittest.TestCase):
    def test_cashier_and_anonymous_cannot_configure(self):
        database = _temp_db()
        previous = os.environ.get("STORE_DB_PATH")
        passwords = {
            "STORE_ENV": os.environ.get("STORE_ENV"),
            "STORE_MANAGER_PASSWORD": os.environ.get("STORE_MANAGER_PASSWORD"),
            "STORE_CASHIER_PASSWORD": os.environ.get("STORE_CASHIER_PASSWORD"),
        }
        os.environ["STORE_DB_PATH"] = database
        os.environ.pop("STORE_ENV", None)
        os.environ["STORE_MANAGER_PASSWORD"] = "manager123"
        os.environ["STORE_CASHIER_PASSWORD"] = "cashier123"
        try:
            from api.app import create_app

            with TestClient(create_app()) as client:
                self.assertEqual(client.get("/api/inventory-configuration/products").status_code, 401)
                self.assertEqual(client.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"}).status_code, 200)
                self.assertEqual(client.get("/api/inventory-configuration/products").status_code, 403)
                self.assertEqual(client.put("/api/inventory-configuration/products/1", json={}).status_code, 403)
                client.post("/api/auth/logout")
                self.assertEqual(client.post("/api/auth/login", json={"username": "manager", "password": "manager123"}).status_code, 200)
                listed = client.get("/api/inventory-configuration/products")
                self.assertEqual(listed.status_code, 200)
                self.assertIsInstance(listed.json(), list)
        finally:
            if previous is None:
                os.environ.pop("STORE_DB_PATH", None)
            else:
                os.environ["STORE_DB_PATH"] = previous
            for name, value in passwords.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            reset_login_throttle()


class MigrationRehearsalTests(unittest.TestCase):
    def test_repository_database_cannot_be_migrated_by_renaming_its_path(self):
        renamed = production_database_path().parent / "renamed-store.db"
        self.assertTrue(migration_target_refused(renamed))
        self.assertTrue(migration_target_refused(production_database_path()))
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_phase8(renamed)
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_phase8(production_database_path())
        self.assertFalse(renamed.exists())

    def test_rehearsal_preserves_history_and_does_not_activate_decimal_posting(self):
        source = production_database_path()
        source_hash = _sha256(source)
        with tempfile.TemporaryDirectory() as work:
            report = rehearse_migration(source, work)
        self.assertTrue(report["ok"], report.get("error"))
        self.assertEqual(report["preflight"]["copy_integrity"], "ok")
        self.assertEqual(report["preflight"]["restore_integrity"], "ok")
        self.assertEqual(report["post"]["missing_versions"], [])
        self.assertFalse(report["flags"]["decimal_cutover_enabled"])
        self.assertFalse(FRACTIONAL_POSTING_ENABLED)
        self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)
        self.assertTrue(LEGACY_STOCK_WRITERS_ACTIVE)
        self.assertFalse(decimal_cutover_enabled())
        self.assertEqual(_sha256(source), source_hash)
        self.assertGreater(report["preflight"]["snapshot"]["products"], 0)


def _sha256(path):
    import hashlib

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    unittest.main()
