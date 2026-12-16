import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from core.cutover import (
    CUTOVER_FROZEN,
    DECIMAL_ACTIVE,
    LEGACY_ACTIVE,
    activate_decimal_cutover,
    current_cutover_state,
    freeze_legacy_stock,
    migrate_cutover_control,
    verify_cutover_backup,
)
from core.db import (
    add_product,
    add_supplier,
    adjust_stock,
    ensure_product_unit,
    init_db,
    mark_po_received,
    open_pos_session,
    record_sale,
    record_sale_return,
    set_product_base_unit,
    set_unit_conversion_factor,
)
from core.phase1_foundation import ProductionMigrationBlocked, production_database_path
from core.phase3_purchasing import (
    OPENING_SCOPE,
    commit_opening_for_cutover,
    create_snapshot_purchase_order,
    post_purchase_receipt,
    post_verified_opening_balance,
    prepare_opening_balance,
)
from core.phase4_sales import post_customer_return, post_fractional_sale, post_purchase_return


LEGACY_STOPPED = "تحديث المخزون القديم متوقف"
DECIMAL_STOPPED = "الترحيل العشري متاح فقط بعد اعتماد الرصيد العشري"


@contextmanager
def decimal_flags():
    with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch(
        "core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True
    ), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch(
        "core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False
    ):
        yield


class CutoverSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "cutover.db")
        init_db(self.db_path, seed_sample_data=False)
        self.assertTrue(add_product("CUT-1", "CUT-1", None, 8, 20, 10, 1, None, db_path=self.db_path)[0])
        self.product_id = self._product_id("CUT-1")
        base = set_product_base_unit(self.product_id, "Piece", db_path=self.db_path)
        self.base_unit_id = base[1]["base_unit_id"]
        ensure_product_unit(self.product_id, "Piece", 1, cost_price=8, selling_price=20, is_default=True, db_path=self.db_path)
        self.unit_id = self._unit_id()
        self.assertTrue(set_unit_conversion_factor(self.unit_id, "1", db_path=self.db_path)[0])
        opened = open_pos_session(0, db_path=self.db_path)
        self.assertTrue(opened[0], opened[1])
        self.session_id = opened[1]

    def tearDown(self):
        self.temp_dir.cleanup()

    def _product_id(self, sku):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM products WHERE sku=?", (sku,)).fetchone()[0]
        finally:
            connection.close()

    def _unit_id(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM product_units WHERE product_id=?", (self.product_id,)).fetchone()[0]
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

    def _opening_status(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT preparation_status, legacy_stock_snapshot FROM opening_balances WHERE product_id=?",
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

    def _freeze(self):
        verified = verify_cutover_backup(self.db_path, self._backup(), "tester")
        self.assertTrue(verified[0], verified[1])
        frozen = freeze_legacy_stock(self.db_path, "tester")
        self.assertTrue(frozen[0], frozen[1])
        return frozen

    def _prepare(self, quantity="10", average="8.000000", key="prepare-1"):
        return prepare_opening_balance(
            self.product_id,
            quantity,
            average,
            key,
            self.db_path,
            verified_by="counter",
            base_unit_id=self.base_unit_id,
            verification_date="2026-10-28 09:00:00",
            reconciliation_reason="physical count",
        )

    def test_prepare_does_not_change_stock_and_posting_waits_for_freeze(self):
        before = self._product()
        self.assertEqual(current_cutover_state(self.db_path), LEGACY_ACTIVE)
        prepared = self._prepare()
        self.assertTrue(prepared[0], prepared[1])
        self.assertEqual(prepared[1]["preparation_status"], "PENDING")
        self.assertEqual(self._product(), before)
        self.assertEqual(self._opening_status()[0], "PENDING")
        with decimal_flags():
            posted = post_verified_opening_balance(
                self.product_id,
                "10",
                "8.000000",
                "post-too-soon",
                self.db_path,
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
        self.assertFalse(posted[0])
        self.assertIn("تجميد", posted[1])
        self.assertEqual(self._product(), before)
        self.assertEqual(current_cutover_state(self.db_path), LEGACY_ACTIVE)

    def test_freeze_stops_legacy_writers_and_decimal_posting_stays_off(self):
        sold = record_sale(
            None,
            [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}],
            21.6,
            0,
            1.6,
            "كاش",
            db_path=self.db_path,
        )
        self.assertTrue(sold[0], sold[1])
        self._freeze()
        self.assertEqual(current_cutover_state(self.db_path), CUTOVER_FROZEN)
        for result in (
            record_sale(None, [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}], 21.6, 0, 1.6, "كاش", db_path=self.db_path),
            record_sale_return(sold[1], self.session_id, [{"original_sale_item_id": 1, "quantity": 1}], "كاش", db_path=self.db_path),
            adjust_stock(self.product_id, 4, db_path=self.db_path),
            mark_po_received(1, db_path=self.db_path),
            add_product("CUT-NEW", "CUT-NEW", None, 1, 2, 3, 1, None, db_path=self.db_path),
        ):
            self.assertFalse(result[0])
            self.assertIn(LEGACY_STOPPED, result[1])
        self.assertEqual(self._product()[0], 9)
        with decimal_flags():
            sale = post_fractional_sale(
                [{"product_id": self.product_id, "product_unit_id": self.unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                "decimal-too-soon",
                self.db_path,
                session_id=self.session_id,
            )
            receipt = post_purchase_receipt(1, "receipt-too-soon", self.db_path)
            purchase_return = post_purchase_return(1, "1", "purchase-return-too-soon", self.db_path)
        self.assertFalse(sale[0])
        self.assertIn(DECIMAL_STOPPED, sale[1])
        self.assertFalse(receipt[0])
        self.assertIn(DECIMAL_STOPPED, receipt[1])
        self.assertFalse(purchase_return[0])
        self.assertIn(DECIMAL_STOPPED, purchase_return[1])
        self.assertIsNone(self._product()[1])

    def test_approved_opening_posts_only_while_frozen_and_rejects_stale_or_duplicate_counts(self):
        before = self._product()
        prepared = self._prepare()
        self.assertTrue(prepared[0], prepared[1])
        self.assertTrue(adjust_stock(self.product_id, 7, db_path=self.db_path)[0])
        self._freeze()
        from core.phase3_purchasing import approve_opening_balance

        stale = approve_opening_balance(self.product_id, self.db_path, "counter")
        self.assertFalse(stale[0])
        self.assertIn("جرد", stale[1])
        self.assertEqual(self._opening_status()[0], "STALE")
        self.assertIsNone(self._product()[1])
        self.assertIsNone(self._product()[2])
        refreshed = self._prepare(quantity="7", average="8.000000", key="prepare-refreshed")
        self.assertTrue(refreshed[0], refreshed[1])
        self.assertEqual(self._opening_status(), ("PENDING", 7))
        with decimal_flags():
            mismatched = post_verified_opening_balance(
                self.product_id,
                "10",
                "8.000000",
                "post-old-count",
                self.db_path,
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
            self.assertFalse(mismatched[0])
            approved = approve_opening_balance(self.product_id, self.db_path, "counter")
            self.assertTrue(approved[0], approved[1])
            posted = post_verified_opening_balance(
                self.product_id,
                "7",
                "8.000000",
                "post-final",
                self.db_path,
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
            self.assertTrue(posted[0], posted[1])
            duplicate = commit_opening_for_cutover(
                self.product_id,
                "7",
                "8.000000",
                "post-again",
                self.db_path,
                self._backup(),
                actor="counter",
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
            replay = post_verified_opening_balance(
                self.product_id,
                "7",
                "8.000000",
                "post-final",
                self.db_path,
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
        self.assertFalse(duplicate[0])
        self.assertEqual(duplicate[1]["status_code"], 409)
        self.assertTrue(replay[1]["idempotent"])
        self.assertEqual(self._product()[0], 7)
        self.assertEqual(self._product()[1], "7.0000")
        self.assertEqual(self._product()[2], "8.000000")
        self.assertEqual(self._product()[3], before[3])
        self.assertEqual(self._product()[4], before[4])
        self.assertEqual(self._opening_status()[0], "POSTED")

    def test_concurrent_legacy_sale_and_freeze_serialize(self):
        self._backup()
        verify_cutover_backup(self.db_path, self._backup(), "tester")
        start = threading.Barrier(2)
        results = {}

        def sell():
            start.wait()
            results["sale"] = record_sale(
                None,
                [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}],
                21.6,
                0,
                1.6,
                "كاش",
                db_path=self.db_path,
            )

        def freeze():
            start.wait()
            results["freeze"] = freeze_legacy_stock(self.db_path, "tester")

        left = threading.Thread(target=sell)
        right = threading.Thread(target=freeze)
        left.start()
        right.start()
        left.join()
        right.join()
        self.assertTrue(results["freeze"][0], results["freeze"])
        self.assertEqual(current_cutover_state(self.db_path), CUTOVER_FROZEN)
        connection = sqlite3.connect(self.db_path)
        try:
            sales = connection.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
            stock = connection.execute("SELECT stock_quantity FROM products WHERE id=?", (self.product_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertIn(sales, (0, 1))
        self.assertEqual(stock, 10 - sales)
        self.assertEqual(bool(results["sale"][0]), sales == 1)
        follow = record_sale(
            None,
            [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}],
            21.6,
            0,
            1.6,
            "كاش",
            db_path=self.db_path,
        )
        self.assertFalse(follow[0])
        self.assertIn(LEGACY_STOPPED, follow[1])
        self.assertEqual(self._product()[0], stock)

    def test_failed_post_and_incomplete_activation_roll_back(self):
        self.assertTrue(add_product("CUT-2", "CUT-2", None, 8, 20, 4, 1, None, db_path=self.db_path)[0])
        second = self._product_id("CUT-2")
        set_product_base_unit(second, "Piece", db_path=self.db_path)
        prepared = self._prepare()
        self.assertTrue(prepared[0], prepared[1])
        self._freeze()
        from core.phase3_purchasing import approve_opening_balance

        self.assertTrue(approve_opening_balance(self.product_id, self.db_path, "counter")[0])
        import core.phase3_purchasing as purchasing

        real_insert = purchasing._insert_posting_key

        def fail_opening_post(cursor, key, scope, payload_hash, response, created_at=None):
            if scope == OPENING_SCOPE:
                raise RuntimeError("forced failure")
            return real_insert(cursor, key, scope, payload_hash, response, created_at)

        with decimal_flags(), patch("core.phase3_purchasing._insert_posting_key", side_effect=fail_opening_post):
            failed = post_verified_opening_balance(
                self.product_id,
                "10",
                "8.000000",
                "post-rollback",
                self.db_path,
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
        self.assertFalse(failed[0])
        self.assertIsNone(self._product()[1])
        self.assertIsNone(self._product()[2])
        self.assertEqual(self._opening_status()[0], "APPROVED")
        self.assertEqual(current_cutover_state(self.db_path), CUTOVER_FROZEN)
        blocked = activate_decimal_cutover(self.db_path, "tester")
        self.assertFalse(blocked[0])
        self.assertIn(second, blocked[1]["missing_product_ids"])
        self.assertEqual(current_cutover_state(self.db_path), CUTOVER_FROZEN)
        connection = sqlite3.connect(self.db_path)
        try:
            untouched = connection.execute("SELECT stock_quantity_decimal, average_cost FROM products WHERE id=?", (second,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(untouched, (None, None))

    def test_activation_enables_decimal_sale_receipt_and_returns_together(self):
        with decimal_flags():
            opened = commit_opening_for_cutover(
                self.product_id,
                "10",
                "8.000000",
                "post-together",
                self.db_path,
                self._backup(),
                actor="counter",
                verified_by="counter",
                base_unit_id=self.base_unit_id,
                verification_date="2026-10-28 09:00:00",
                reconciliation_reason="physical count",
            )
            self.assertTrue(opened[0], opened[1])
            early_sale = post_fractional_sale(
                [{"product_id": self.product_id, "product_unit_id": self.unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                "sale-before",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertFalse(early_sale[0])
            self.assertIn(DECIMAL_STOPPED, early_sale[1])
            activated = activate_decimal_cutover(self.db_path, "tester")
            self.assertTrue(activated[0], activated[1])
            self.assertEqual(current_cutover_state(self.db_path), DECIMAL_ACTIVE)
            sold, sale = post_fractional_sale(
                [{"product_id": self.product_id, "product_unit_id": self.unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                "sale-after",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(sold, sale)
            self.assertTrue(add_supplier("CUT-SUP", None, None, None, None, db_path=self.db_path)[0])
            connection = sqlite3.connect(self.db_path)
            try:
                supplier = connection.execute("SELECT id FROM suppliers WHERE name='CUT-SUP'").fetchone()[0]
            finally:
                connection.close()
            created, order = create_snapshot_purchase_order(
                supplier,
                [{"product_id": self.product_id, "purchase_unit_id": self.unit_id, "quantity": "2", "conversion_factor": "1", "purchase_unit_cost": "10.00"}],
                self.db_path,
            )
            self.assertTrue(created, order)
            received, receipt = post_purchase_receipt(order["purchase_order_id"], "receipt-after", self.db_path)
            self.assertTrue(received, receipt)
            returned, body = post_customer_return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "1"}],
                "customer-return-after",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(returned, body)
            connection = sqlite3.connect(self.db_path)
            try:
                item_id = connection.execute("SELECT id FROM purchase_order_items WHERE po_id=?", (order["purchase_order_id"],)).fetchone()[0]
            finally:
                connection.close()
            purchase_returned, purchase_body = post_purchase_return(item_id, "1", "purchase-return-after", self.db_path)
            self.assertTrue(purchase_returned, purchase_body)
            self.assertFalse(record_sale(None, [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}], 21.6, 0, 1.6, "كاش", db_path=self.db_path)[0])
            self.assertFalse(adjust_stock(self.product_id, 1, db_path=self.db_path)[0])
        self.assertEqual(self._product()[0], 10)
        self.assertEqual(Decimal(self._product()[1]), Decimal("11"))

    def test_production_database_is_not_opened(self):
        production = production_database_path()
        before = production.stat()
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_cutover_control(production)
        self.assertFalse(verify_cutover_backup(production, production, "tester")[0])
        self.assertFalse(freeze_legacy_stock(production, "tester")[0])
        self.assertFalse(activate_decimal_cutover(production, "tester")[0])
        self.assertFalse(prepare_opening_balance(1, "1", "1", "prod", production, verified_by="counter", base_unit_id=1, verification_date="2026-10-28 09:00:00")[0])
        self.assertFalse(post_verified_opening_balance(1, "1", "1", "prod", production, verified_by="counter", base_unit_id=1, verification_date="2026-10-28 09:00:00")[0])
        self.assertEqual(current_cutover_state(production), "LEGACY_ONLY")
        after = production.stat()
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertFalse(Path(str(production) + "-wal").exists())
        self.assertFalse(Path(str(production) + "-shm").exists())


if __name__ == "__main__":
    unittest.main()
