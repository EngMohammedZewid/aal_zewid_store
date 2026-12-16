import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from core.cutover import activate_decimal_cutover, current_cutover_state, freeze_legacy_stock, verify_cutover_backup
from core.db import (
    add_product,
    add_supplier,
    adjust_stock,
    calculate_session_summary,
    delete_product,
    ensure_product_unit,
    get_dashboard_summary,
    get_financial_overview,
    get_top_selling_products_data,
    init_db,
    mark_po_received,
    open_pos_session,
    record_sale,
    set_product_base_unit,
    set_unit_conversion_factor,
    update_product,
)
from core.decimals import average_cost_to_storage
from core.phase1_foundation import ProductionMigrationBlocked, production_database_path
from core.phase3_purchasing import commit_opening_for_cutover, create_snapshot_purchase_order, post_purchase_receipt
from core.phase4_sales import post_customer_return, post_fractional_sale, post_purchase_return, preview_customer_return
from core.phase5_operations import cutover_readiness, operational_status, post_stock_adjustment, preview_decimal_cart
from core.cutover import migrate_cutover_control


def decimal_flags():
    return patch.multiple(
        "core.phase4_sales",
        FRACTIONAL_POSTING_ENABLED=True,
        WEIGHTED_AVERAGE_COST_ENABLED=True,
        LEGACY_STOCK_WRITERS_ACTIVE=False,
    )


class Phase5IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "phase5.db")
        init_db(self.db_path, seed_sample_data=False)
        self.assertTrue(add_product("P5-SHEET", "P5-SHEET", None, 8, 20, 10, 1, None, db_path=self.db_path)[0])
        self.product_id = self._id("products", "sku", "P5-SHEET")
        base = set_product_base_unit(self.product_id, "Sheet", db_path=self.db_path)
        self.base_unit_id = base[1]["base_unit_id"]
        ensure_product_unit(self.product_id, "Sheet", 1, cost_price=8, selling_price=20, is_default=True, db_path=self.db_path)
        ensure_product_unit(self.product_id, "Carton", 24, cost_price=8, selling_price=240, is_default=False, db_path=self.db_path)
        self.sheet_unit = self._unit("Sheet")
        self.carton_unit = self._unit("Carton")
        self.assertTrue(set_unit_conversion_factor(self.sheet_unit, "1", db_path=self.db_path)[0])
        self.assertTrue(set_unit_conversion_factor(self.carton_unit, "24", db_path=self.db_path)[0])
        self.assertTrue(add_supplier("P5-SUP", None, "0500000000", None, None, db_path=self.db_path)[0])
        self.supplier_id = self._id("suppliers", "name", "P5-SUP")
        opened = open_pos_session(100, db_path=self.db_path)
        self.assertTrue(opened[0], opened[1])
        self.session_id = opened[1]

    def tearDown(self):
        self.temp_dir.cleanup()

    def _id(self, table, column, value):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(f"SELECT id FROM {table} WHERE {column}=?", (value,)).fetchone()[0]
        finally:
            connection.close()

    def _unit(self, name):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                """
                SELECT pu.id FROM product_units pu
                JOIN units u ON u.id = pu.unit_id
                WHERE pu.product_id=? AND u.name=?
                """,
                (self.product_id, name),
            ).fetchone()[0]
        finally:
            connection.close()

    def _product(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price FROM products WHERE id=?",
                (self.product_id,),
            ).fetchone()
        finally:
            connection.close()

    def _backup(self):
        backup_path = self.db_path + ".cutover-backup"
        if not os.path.exists(backup_path):
            source = sqlite3.connect(self.db_path)
            target = sqlite3.connect(backup_path)
            try:
                source.backup(target)
            finally:
                target.close()
                source.close()
        return backup_path

    def _activate(self):
        self.assertTrue(verify_cutover_backup(self.db_path, self._backup(), "tester")[0])
        self.assertTrue(freeze_legacy_stock(self.db_path, "tester")[0])
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            opened = commit_opening_for_cutover(
                self.product_id,
                "9",
                "8.000000",
                "phase5-open",
                self.db_path,
                self._backup(),
                actor="counter",
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 12:00:00",
                reconciliation_reason="counted after the legacy sale",
            )
            self.assertTrue(opened[0], opened[1])
        ready = cutover_readiness(self.db_path)
        self.assertTrue(ready[0], ready[1])
        self.assertTrue(ready[1]["ready_to_activate"], ready[1])
        with decimal_flags():
            activated = activate_decimal_cutover(self.db_path, "tester")
        self.assertTrue(activated[0], activated[1])

    def test_legacy_sale_then_cutover_blocks_old_writers(self):
        self.assertEqual(operational_status(self.db_path)["inventory_authority"], "legacy")
        sold = record_sale(
            None,
            [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": 1, "unit_price": 20, "subtotal": 20}],
            21.6,
            0,
            1.6,
            "كاش",
            session_id=self.session_id,
            db_path=self.db_path,
        )
        self.assertTrue(sold[0], sold[1])
        self.assertEqual(self._product()[0], 9)
        self._activate()
        self.assertEqual(current_cutover_state(self.db_path), "DECIMAL_ACTIVE")
        self.assertFalse(record_sale(None, [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}], 21.6, 0, 1.6, "كاش", db_path=self.db_path)[0])
        self.assertFalse(adjust_stock(self.product_id, 1, db_path=self.db_path)[0])
        self.assertFalse(mark_po_received(1, db_path=self.db_path)[0])
        self.assertEqual(self._product()[0], 9)
        self.assertEqual(self._product()[1], "9.0000")
        created = add_product("P5-NEW", "P5-NEW", None, 1, 2, 4, 1, None, db_path=self.db_path)
        self.assertFalse(created[0])
        catalog = add_product("P5-CATALOG", "P5-CATALOG", None, 1, 2, 0, 1, None, db_path=self.db_path, base_unit_name="Piece")
        self.assertTrue(catalog[0], catalog[1])
        connection = sqlite3.connect(self.db_path)
        try:
            created_row = connection.execute(
                "SELECT stock_quantity_decimal, average_cost, inventory_origin, base_unit_id FROM products WHERE sku='P5-CATALOG'"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(created_row[0], "0.0000")
        self.assertIsNone(created_row[1])
        self.assertEqual(created_row[2], "POST_CUTOVER")
        self.assertIsNotNone(created_row[3])
        renamed = update_product(self.product_id, "P5-SHEET", "P5-SHEET", None, 8, 20, 9, 1, None, db_path=self.db_path)
        self.assertTrue(renamed[0], renamed[1])
        self.assertEqual(self._product()[1], "9.0000")
        self.assertFalse(post_fractional_sale(
            [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
            "0.00",
            "كاش",
            "flags-off",
            self.db_path,
            session_id=self.session_id,
        )[0])

    def test_purchase_sale_return_adjustment_and_reports(self):
        record_sale(
            None,
            [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": 1, "unit_price": 20, "subtotal": 20}],
            21.6,
            0,
            1.6,
            "كاش",
            session_id=self.session_id,
            db_path=self.db_path,
        )
        self._activate()
        with decimal_flags(), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            self.assertTrue(operational_status(self.db_path)["decimal_posting"])
            created, order = create_snapshot_purchase_order(
                self.supplier_id,
                [{"product_id": self.product_id, "purchase_unit_id": self.carton_unit, "quantity": "1", "conversion_factor": "24", "purchase_unit_cost": "240.00"}],
                self.db_path,
            )
            self.assertTrue(created, order)
            received, receipt = post_purchase_receipt(order["purchase_order_id"], "phase5-receipt", self.db_path)
            self.assertTrue(received, receipt)
            expected_average = average_cost_to_storage((Decimal("9") * Decimal("8") + Decimal("240")) / Decimal("33"))
            self.assertEqual(receipt["lines"][0]["average_cost"], expected_average)
            connection = sqlite3.connect(self.db_path)
            try:
                item_id = connection.execute("SELECT id FROM purchase_order_items WHERE po_id=?", (order["purchase_order_id"],)).fetchone()[0]
            finally:
                connection.close()
            average_before_return = self._product()[2]
            purchase_returned, purchase_body = post_purchase_return(item_id, "1", "phase5-purchase-return", self.db_path)
            self.assertTrue(purchase_returned, purchase_body)
            self.assertEqual(purchase_body["average_cost"], average_before_return)
            self.assertEqual(self._product()[2], average_before_return)
            preview = preview_decimal_cart(
                [
                    {"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "0.5", "conversion_factor": "1", "unit_price": "20.00"},
                    {"product_id": self.product_id, "product_unit_id": self.carton_unit, "quantity": "0.1", "conversion_factor": "24", "unit_price": "240.00"},
                ],
                "0.00",
                self.db_path,
            )
            self.assertTrue(preview[0], preview[1])
            self.assertEqual(Decimal(preview[1]["lines"][0]["base_quantity_decimal"]) + Decimal(preview[1]["lines"][1]["base_quantity_decimal"]), Decimal("2.9"))
            sold, sale = post_fractional_sale(
                [
                    {"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "0.5", "conversion_factor": "1", "unit_price": "20.00"},
                    {"product_id": self.product_id, "product_unit_id": self.carton_unit, "quantity": "0.1", "conversion_factor": "24", "unit_price": "240.00"},
                ],
                "0.00",
                "كاش",
                "phase5-sale",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(sold, sale)
            before_cash = calculate_session_summary(self.session_id, db_path=self.db_path)
            returned, body = post_customer_return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "0.5"}],
                "phase5-customer-return",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(returned, body)
            after_cash = calculate_session_summary(self.session_id, db_path=self.db_path)
            self.assertGreater(after_cash["cash_returns"], before_cash["cash_returns"])
            adjusted = post_stock_adjustment(self.product_id, "10", "physical recount", "phase5-adjust", self.db_path, user_id=None)
            self.assertTrue(adjusted[0], adjusted[1])
            self.assertEqual(adjusted[1]["average_cost_snapshot"], self._product()[2])
            self.assertEqual(self._product()[0], 9)
            replay = post_stock_adjustment(self.product_id, "10", "physical recount", "phase5-adjust", self.db_path)
            self.assertTrue(replay[1]["idempotent"])
            self.assertFalse(post_stock_adjustment(self.product_id, "-1", "bad", "phase5-negative", self.db_path)[0])
            self.assertFalse(post_stock_adjustment(self.product_id, "10", "", "phase5-no-reason", self.db_path)[0])
            names, quantities = get_top_selling_products_data(limit=5, db_path=self.db_path)
            self.assertEqual(names.count("P5-SHEET"), 1)
            self.assertGreater(Decimal(quantities[names.index("P5-SHEET")]), 0)
            overview = get_financial_overview(db_path=self.db_path)
            self.assertGreater(overview["unvalued_sales_count"], 0)
            self.assertIn("gross_profit_after_returns", overview)
            connection = sqlite3.connect(self.db_path)
            try:
                audits = connection.execute("SELECT COUNT(*) FROM inventory_adjustments").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(audits, 1)

    def test_missing_opening_blocks_activation_and_parallel_posts_do_not_go_negative(self):
        self.assertTrue(add_product("P5-NO-BASE", "P5-NO-BASE", None, 1, 2, 3, 1, None, db_path=self.db_path)[0])
        no_base_id = self._id("products", "sku", "P5-NO-BASE")
        self.assertTrue(add_product("P5-BLOCKED", "P5-BLOCKED", None, 1, 2, 0, 1, None, db_path=self.db_path)[0])
        blocked_id = self._id("products", "sku", "P5-BLOCKED")
        self.assertTrue(set_product_base_unit(blocked_id, "Piece", db_path=self.db_path)[0])
        self.assertTrue(verify_cutover_backup(self.db_path, self._backup(), "tester")[0])
        self.assertTrue(freeze_legacy_stock(self.db_path, "tester")[0])
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            opened = commit_opening_for_cutover(
                self.product_id,
                "10",
                "8.000000",
                "phase5-open-main",
                self.db_path,
                self._backup(),
                actor="counter",
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 12:00:00",
                reconciliation_reason="full count",
            )
            self.assertTrue(opened[0], opened[1])
        ready = cutover_readiness(self.db_path)
        self.assertFalse(ready[1]["ready_to_activate"])
        blocked_ids = [item["product_id"] for item in ready[1]["blocked_products"]]
        self.assertIn(blocked_id, blocked_ids)
        self.assertIn(no_base_id, blocked_ids)
        self.assertFalse(activate_decimal_cutover(self.db_path, "tester")[0])
        self.assertEqual(current_cutover_state(self.db_path), "CUTOVER_FROZEN")
        with decimal_flags():
            self.assertFalse(activate_decimal_cutover(self.db_path, "tester")[0])
        self.assertEqual(current_cutover_state(self.db_path), "CUTOVER_FROZEN")

    def test_product_created_after_activation_sells_from_its_first_receipt(self):
        self._activate()
        created = add_product("P5-AFTER", "P5-AFTER", None, 5, 12, 0, 2, self.supplier_id, db_path=self.db_path, base_unit_name="Sheet")
        self.assertTrue(created[0], created[1])
        product_id = self._id("products", "sku", "P5-AFTER")
        self.assertFalse(set_product_base_unit(self.product_id, "Carton", db_path=self.db_path)[0])
        self.assertFalse(delete_product(self.product_id, db_path=self.db_path)[0])
        ensure_product_unit(product_id, "Sheet", 1, cost_price=5, selling_price=12, is_default=True, db_path=self.db_path)
        connection = sqlite3.connect(self.db_path)
        try:
            unit_id = connection.execute("SELECT id FROM product_units WHERE product_id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertTrue(set_unit_conversion_factor(unit_id, "1", db_path=self.db_path)[0])
        with decimal_flags(), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            refused = post_fractional_sale(
                [{"product_id": product_id, "product_unit_id": unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "12.00"}],
                "0.00",
                "كاش",
                "before-receipt",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertFalse(refused[0])
            created_order, order = create_snapshot_purchase_order(
                self.supplier_id,
                [{"product_id": product_id, "purchase_unit_id": unit_id, "quantity": "4", "conversion_factor": "1", "purchase_unit_cost": "5.00"}],
                self.db_path,
            )
            self.assertTrue(created_order, order)
            received, receipt = post_purchase_receipt(order["purchase_order_id"], "first-receipt", self.db_path)
            self.assertTrue(received, receipt)
            self.assertEqual(receipt["lines"][0]["average_cost"], "5.000000")
            self.assertEqual(Decimal(receipt["lines"][0]["stock_quantity_decimal"]), Decimal("4"))
            sold, sale = post_fractional_sale(
                [{"product_id": product_id, "product_unit_id": unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "12.00"}],
                "0.00",
                "كاش",
                "after-receipt",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(sold, sale)
            self.assertEqual(Decimal(sale["pre_tax_revenue"]), Decimal("12"))
            self.assertEqual(Decimal(sale["tax_decimal"]), Decimal("0.96"))
            self.assertEqual(Decimal(sale["gross_profit"]), Decimal("7"))
            preview = preview_customer_return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "0.5"}],
                self.db_path,
            )
            self.assertTrue(preview[0], preview[1])
            self.assertEqual(preview[1]["lines"][0]["remaining_quantity_decimal"], "0.5000")
            connection = sqlite3.connect(self.db_path)
            try:
                item_id = connection.execute("SELECT id FROM purchase_order_items WHERE product_id=?", (product_id,)).fetchone()[0]
            finally:
                connection.close()
            returned, body = post_purchase_return(item_id, "1", "after-receipt-return", self.db_path)
            self.assertTrue(returned, body)
            dashboard = get_dashboard_summary(db_path=self.db_path)
            self.assertEqual(dashboard["inventory_status"], "decimal")
            self.assertIsNotNone(dashboard["inventory_value"])
            overview = get_financial_overview(db_path=self.db_path)
            self.assertEqual(overview["valuation"], "snapshot")
            self.assertEqual(overview["tax_collected"], 0.96)
            self.assertIn("purchase_return_variance", overview)
            self.assertEqual(overview["gross_profit_after_returns"], overview["net_sales"] - overview["net_cogs"])
            self.assertNotEqual(overview["gross_profit_after_returns"], overview["net_sales"] + overview["tax_collected"] - overview["net_cogs"])
        self.assertFalse(delete_product(product_id, db_path=self.db_path)[0])

    def test_production_database_is_not_opened(self):
        production = production_database_path()
        before = production.stat()
        self.assertEqual(operational_status(production)["state"], "LEGACY_ONLY")
        self.assertFalse(post_stock_adjustment(1, "1", "count", "prod", production)[0])
        self.assertFalse(cutover_readiness(production)[0])
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_cutover_control(production)
        after = production.stat()
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertFalse(Path(str(production) + "-wal").exists())
        self.assertFalse(Path(str(production) + "-shm").exists())


class ConcurrentAdjustmentTests(unittest.TestCase):
    def test_parallel_sale_and_adjustment_keep_a_non_negative_balance(self):
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, "race.db")
        self.addCleanup(temp_dir.cleanup)
        init_db(db_path, seed_sample_data=False)
        self.assertTrue(add_product("RACE", "RACE", None, 8, 20, 10, 1, None, db_path=db_path)[0])
        connection = sqlite3.connect(db_path)
        try:
            product_id = connection.execute("SELECT id FROM products WHERE sku='RACE'").fetchone()[0]
        finally:
            connection.close()
        base = set_product_base_unit(product_id, "Piece", db_path=db_path)
        ensure_product_unit(product_id, "Piece", 1, cost_price=8, selling_price=20, is_default=True, db_path=db_path)
        connection = sqlite3.connect(db_path)
        try:
            unit_id = connection.execute("SELECT id FROM product_units WHERE product_id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertTrue(set_unit_conversion_factor(unit_id, "1", db_path=db_path)[0])
        session = open_pos_session(0, db_path=db_path)
        backup = db_path + ".bak"
        source = sqlite3.connect(db_path)
        target = sqlite3.connect(backup)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        self.assertTrue(verify_cutover_backup(db_path, backup, "tester")[0])
        self.assertTrue(freeze_legacy_stock(db_path, "tester")[0])
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            opened = commit_opening_for_cutover(
                product_id,
                "10",
                "8.000000",
                "race-open",
                db_path,
                backup,
                actor="counter",
                verified_by="counter",
                base_unit_id=base[1]["base_unit_id"],
                verification_date="2026-10-28 12:00:00",
                reconciliation_reason="count",
            )
        self.assertTrue(opened[0], opened[1])
        with decimal_flags():
            self.assertTrue(activate_decimal_cutover(db_path, "tester")[0])
        results = []

        def sell():
            results.append(post_fractional_sale(
                [{"product_id": product_id, "product_unit_id": unit_id, "quantity": "6", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                f"race-sale-{uuid.uuid4().hex}",
                db_path,
                session_id=session[1],
            ))

        def adjust():
            results.append(post_stock_adjustment(product_id, "4", "count down", f"race-adjust-{uuid.uuid4().hex}", db_path))

        with decimal_flags(), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            left = threading.Thread(target=sell)
            right = threading.Thread(target=adjust)
            left.start()
            right.start()
            left.join()
            right.join()
        connection = sqlite3.connect(db_path)
        try:
            quantity = connection.execute("SELECT stock_quantity_decimal FROM products WHERE id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertGreaterEqual(Decimal(quantity), Decimal("0"))
        self.assertEqual(len(results), 2)


if __name__ == "__main__":
    unittest.main()
