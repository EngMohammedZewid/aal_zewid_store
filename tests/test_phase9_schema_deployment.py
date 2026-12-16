import hashlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.decimals import FRACTIONAL_POSTING_ENABLED, WEIGHTED_AVERAGE_COST_ENABLED
from core.phase1_foundation import migration_target_refused, production_database_path
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE
from core.phase9_schema_deployment import (
    AUTHORIZATION_PHRASE,
    SCHEMA_VERSIONS,
    SchemaDeploymentRefused,
    deploy_authorized_schema,
)

ROOT = Path(__file__).resolve().parents[1]


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _legacy_database(directory):
    path = Path(directory) / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT);
        INSERT INTO schema_migrations VALUES (18, '2020-01-01', 'legacy');
        CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT);
        INSERT INTO categories VALUES (1, 'عام', NULL);
        CREATE TABLE products (
            id INTEGER PRIMARY KEY, sku TEXT, name TEXT, category_id INTEGER,
            cost_price REAL, selling_price REAL, stock_quantity INTEGER
        );
        INSERT INTO products VALUES (1, 'SKU1', 'منتج', 1, 4.5, 9.0, 12);
        CREATE TABLE users (
            id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT, role TEXT, is_active INTEGER
        );
        INSERT INTO users VALUES (1, 'manager', 'hash', 'manager', 1);
        CREATE TABLE sales (
            id INTEGER PRIMARY KEY, customer_id INTEGER, total_amount REAL, discount REAL, tax_amount REAL
        );
        INSERT INTO sales VALUES (7, 1, 9.0, 0, 0.72);
        CREATE TABLE sale_items (
            id INTEGER PRIMARY KEY, sale_id INTEGER, product_id INTEGER, quantity INTEGER, unit_price REAL, subtotal REAL
        );
        INSERT INTO sale_items VALUES (3, 7, 1, 1, 9.0, 9.0);
        CREATE TABLE sale_returns (
            id INTEGER PRIMARY KEY, original_sale_id INTEGER, refund_method TEXT
        );
        CREATE TABLE sale_return_items (
            id INTEGER PRIMARY KEY, return_id INTEGER, product_id INTEGER, quantity INTEGER, unit_price REAL, subtotal REAL
        );
        CREATE TABLE purchase_orders (
            id INTEGER PRIMARY KEY, supplier_id INTEGER, total_cost REAL, status TEXT
        );
        CREATE TABLE purchase_order_items (
            id INTEGER PRIMARY KEY, po_id INTEGER, product_id INTEGER, quantity INTEGER, unit_cost REAL
        );
        CREATE TABLE auth_sessions (id INTEGER PRIMARY KEY);
        """
    )
    connection.commit()
    connection.close()
    backup = Path(directory) / "legacy-backup.db"
    shutil.copy2(path, backup)
    return path, backup


class SchemaDeploymentTests(unittest.TestCase):
    def test_wrong_phrase_does_not_open_the_production_file(self):
        target = production_database_path()
        before = _sha256(target)
        with self.assertRaises(SchemaDeploymentRefused):
            deploy_authorized_schema(target, target, "no", maintenance_window=True)
        self.assertEqual(_sha256(target), before)

    def test_repository_database_is_refused_before_it_is_created(self):
        target = ROOT / "phase9_not_a_target.db"
        self.assertTrue(migration_target_refused(target))
        with self.assertRaises(SchemaDeploymentRefused):
            deploy_authorized_schema(target, target, AUTHORIZATION_PHRASE, maintenance_window=True)
        self.assertFalse(target.exists())

    def test_maintenance_window_is_required_before_any_file_is_opened(self):
        with self.assertRaises(SchemaDeploymentRefused):
            deploy_authorized_schema("missing.db", "missing-backup.db", AUTHORIZATION_PHRASE, maintenance_window=False)

    def test_backup_must_match_and_pass_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            target, backup = _legacy_database(directory)
            corrupt = Path(directory) / "corrupt.db"
            corrupt.write_bytes(b"not a database")
            with self.assertRaises(SchemaDeploymentRefused):
                deploy_authorized_schema(target, corrupt, AUTHORIZATION_PHRASE, maintenance_window=True)
            changed = Path(directory) / "different.db"
            shutil.copy2(backup, changed)
            connection = sqlite3.connect(changed)
            connection.execute("UPDATE products SET stock_quantity=0")
            connection.commit()
            connection.close()
            with self.assertRaises(SchemaDeploymentRefused):
                deploy_authorized_schema(target, changed, AUTHORIZATION_PHRASE, maintenance_window=True)
            self.assertEqual(_sha256(target), _sha256(backup))

    def test_sidecar_blocks_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            target, backup = _legacy_database(directory)
            Path(str(target) + "-wal").write_bytes(b"")
            with self.assertRaises(SchemaDeploymentRefused):
                deploy_authorized_schema(target, backup, AUTHORIZATION_PHRASE, maintenance_window=True)

    def test_missing_versions_are_applied_once_without_stock_or_decimal_values(self):
        with tempfile.TemporaryDirectory() as directory:
            target, backup = _legacy_database(directory)
            report = deploy_authorized_schema(target, backup, AUTHORIZATION_PHRASE, maintenance_window=True)
            self.assertEqual(report["applied_versions"], list(SCHEMA_VERSIONS))
            self.assertEqual(report["cutover_state"], "LEGACY_ACTIVE")
            self.assertFalse(FRACTIONAL_POSTING_ENABLED)
            self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)
            self.assertTrue(LEGACY_STOCK_WRITERS_ACTIVE)
            connection = sqlite3.connect(target)
            try:
                product = connection.execute(
                    "SELECT stock_quantity, cost_price, selling_price, stock_quantity_decimal, average_cost, inventory_origin FROM products"
                ).fetchone()
                price = connection.execute("SELECT unit_price FROM sale_items").fetchone()[0]
                openings = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
                state = connection.execute("SELECT state FROM cutover_control").fetchone()[0]
                versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
            finally:
                connection.close()
            self.assertEqual(product, (12, 4.5, 9.0, None, None, "LEGACY"))
            self.assertEqual(price, 9.0)
            self.assertEqual(openings, 0)
            self.assertEqual(state, "LEGACY_ACTIVE")
            for version in SCHEMA_VERSIONS:
                self.assertIn(version, versions)
            second = deploy_authorized_schema(target, backup, AUTHORIZATION_PHRASE, maintenance_window=True)
            self.assertEqual(second["applied_versions"], [])
            self.assertEqual(second["versions_after"], report["versions_after"])

    def test_failed_preservation_check_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            target, backup = _legacy_database(directory)
            with patch("core.phase9_schema_deployment._preserved", return_value=False):
                with self.assertRaises(SchemaDeploymentRefused):
                    deploy_authorized_schema(target, backup, AUTHORIZATION_PHRASE, maintenance_window=True)
            connection = sqlite3.connect(target)
            try:
                versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
                stock = connection.execute("SELECT stock_quantity FROM products").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(versions, [18])
            self.assertEqual(stock, 12)

    def test_startup_does_not_call_the_authorized_deployment(self):
        app_source = (ROOT / "api" / "app.py").read_text(encoding="utf-8")
        db_source = (ROOT / "core" / "db.py").read_text(encoding="utf-8")
        self.assertNotIn("phase9_schema_deployment", app_source)
        self.assertNotIn("deploy_authorized_schema", db_source)
        self.assertNotIn("deploy_authorized_schema", (ROOT / "core" / "phase1_foundation.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
