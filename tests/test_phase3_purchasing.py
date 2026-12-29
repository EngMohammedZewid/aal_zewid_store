import os
import sqlite3
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.db import add_product, add_supplier, ensure_product_unit, init_db, mark_po_received, set_unit_conversion_factor
from core.decimals import DecimalInputError, average_cost_to_storage
from core.cutover import activate_decimal_cutover
from core.phase1_foundation import ProductionMigrationBlocked
from core.phase3_purchasing import (
    PHASE3_CUTOVER_ID,
    WEIGHTED_AVERAGE_COST_ENABLED,
    calculate_weighted_average,
    commit_opening_for_cutover,
    confirmed_purchase_conversion,
    create_snapshot_purchase_order,
    migrate_phase3,
    post_purchase_receipt,
    post_verified_opening_balance,
    quote_purchase_line,
)


class QuoteTests(unittest.TestCase):
    def test_pack_carton_piece_and_fractional_lines(self):
        carton = quote_purchase_line("2", "24", "240")
        self.assertEqual(carton["base_quantity"], Decimal("48"))
        self.assertEqual(carton["total_cost"], Decimal("480"))
        self.assertEqual(carton["acquisition_cost_per_base_unit"], Decimal("10"))
        pack = quote_purchase_line("2", "6", "30")
        self.assertEqual(pack["base_quantity"], Decimal("12"))
        self.assertEqual(pack["total_cost"], Decimal("60"))
        self.assertEqual(pack["acquisition_cost_per_base_unit"], Decimal("5"))
        piece = quote_purchase_line("4", "1", "10")
        self.assertEqual(piece["base_quantity"], Decimal("4"))
        self.assertEqual(piece["acquisition_cost_per_base_unit"], Decimal("10"))
        fractional = quote_purchase_line("0.5", "24", "240.00")
        self.assertEqual(fractional["base_quantity"], Decimal("12"))
        self.assertEqual(fractional["total_cost"], Decimal("120"))
        self.assertEqual(quote_purchase_line("1.00000", "24", "240")["base_quantity"], Decimal("24"))
        self.assertEqual(quote_purchase_line("0.25", "24", "240")["base_quantity"], Decimal("6"))

    def test_invalid_precision_quantity_and_cost_are_rejected(self):
        for args in (("1.00015", "24", "240"), ("2", "0.00001", "240"), ("0", "24", "240"), ("-1", "24", "240"), ("2", "24", "0"), ("2", "24", "-10")):
            with self.assertRaises(DecimalInputError):
                quote_purchase_line(*args)
        with self.assertRaises(DecimalInputError):
            quote_purchase_line(2.5, "24", "240")

    def test_weighted_average_examples(self):
        self.assertEqual(calculate_weighted_average("0", None, "48", "480"), Decimal("10"))
        second = calculate_weighted_average("48", "10", "24", "288")
        self.assertEqual(second, Decimal("768") / Decimal("72"))
        opened = calculate_weighted_average("10", "8", "48", "480")
        self.assertEqual(opened, Decimal("560") / Decimal("58"))
        with self.assertRaises(DecimalInputError):
            calculate_weighted_average("10", None, "48", "480")

    def test_repeated_fractional_receipts_keep_sub_cent_residue(self):
        fractional = quote_purchase_line("0.5", "24.5", "240")
        self.assertEqual(fractional["base_quantity"], Decimal("12.25000000"))
        self.assertEqual(fractional["total_cost"], Decimal("120.000000"))
        self.assertEqual(fractional["acquisition_cost_per_base_unit"], Decimal("120") / Decimal("12.25"))
        quantity = Decimal("0")
        average = None
        exact_cost = Decimal("0")
        for _ in range(2):
            received_quantity = Decimal("3")
            received_cost = Decimal("1.00")
            updated = calculate_weighted_average(quantity, average, received_quantity, received_cost)
            average = Decimal(average_cost_to_storage(updated))
            quantity += received_quantity
            exact_cost += received_cost
        self.assertEqual(average, Decimal("0.333333"))
        self.assertEqual(quantity * average, Decimal("1.999998"))
        self.assertEqual(exact_cost - (quantity * average), Decimal("0.000002"))
        quantity = Decimal("0")
        average = None
        exact_cost = Decimal("0")
        for _ in range(1000):
            updated = calculate_weighted_average(quantity, average, Decimal("3"), Decimal("10.00"))
            average = Decimal(average_cost_to_storage(updated))
            quantity += Decimal("3")
            exact_cost += Decimal("10.00")
        residue = exact_cost - (quantity * average)
        self.assertEqual(residue, Decimal("0.001"))
        self.assertLess(residue, Decimal("0.01"))

    def test_average_cost_rounding_boundaries(self):
        self.assertEqual(average_cost_to_storage(Decimal("1.0000005")), "1.000001")
        self.assertEqual(average_cost_to_storage(Decimal("1.0000004")), "1.000000")
        self.assertEqual(average_cost_to_storage(Decimal("768") / Decimal("72")), "10.666667")
        self.assertEqual(confirmed_purchase_conversion("24.5", "24.5000"), Decimal("24.5000"))
        with self.assertRaises(DecimalInputError):
            confirmed_purchase_conversion("24", "24.5000")

    def test_flags_stay_disabled(self):
        self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "phase3.db")
        init_db(self.db_path, seed_sample_data=True)
        self.supplier_id = self._supplier()
        self.product_id = self._product("P3-CARTON", stock=0, cost=99, selling=150)
        ensure_product_unit(self.product_id, "Piece", 1, cost_price=99, selling_price=150, is_default=True, db_path=self.db_path)
        ensure_product_unit(self.product_id, "Pack", 6, cost_price=99, selling_price=150, is_default=False, db_path=self.db_path)
        ensure_product_unit(self.product_id, "Carton", 24, cost_price=99, selling_price=150, is_default=False, db_path=self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _supplier(self):
        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()
        finally:
            connection.close()
        if row:
            return row[0]
        self.assertTrue(add_supplier("Phase 3 Supplier", "", "010", "", "", db_path=self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM suppliers ORDER BY id DESC LIMIT 1").fetchone()[0]
        finally:
            connection.close()

    def _product(self, sku, stock, cost, selling):
        self.assertTrue(add_product(sku, sku, None, cost, selling, stock, 1, None, db_path=self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM products WHERE sku=?", (sku,)).fetchone()[0]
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

    def _sale_snapshot(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT s.id, s.total_amount, s.discount, s.tax_amount, si.quantity, si.unit_price, si.subtotal, si.base_unit_cost, si.cogs_amount FROM sales s JOIN sale_items si ON si.sale_id=s.id ORDER BY si.id"
            ).fetchall()
        finally:
            connection.close()

    def _product_row(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT stock_quantity, cost_price, selling_price, stock_quantity_decimal, average_cost FROM products WHERE id=?",
                (self.product_id,),
            ).fetchone()
        finally:
            connection.close()

    def _base_unit_id(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM units WHERE name='Piece'").fetchone()[0]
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

    def _open(self, product_id, quantity, average, key, **kwargs):
        fields = {
            "verified_by": "counter",
            "base_unit_id": self._base_unit_id(),
            "verification_date": "2026-10-27 15:00:00",
        }
        fields.update(kwargs)
        return commit_opening_for_cutover(product_id, quantity, average, key, self.db_path, self._backup(), actor="counter", **fields)

    def _activate_decimal(self):
        from core.cutover import DECIMAL_ACTIVE, LEGACY_ACTIVE, current_cutover_state, freeze_legacy_stock, verify_cutover_backup

        state = current_cutover_state(self.db_path)
        if state == DECIMAL_ACTIVE:
            return True, {"state": state}
        if state == LEGACY_ACTIVE:
            verified = verify_cutover_backup(self.db_path, self._backup(), "tester")
            self.assertTrue(verified[0], verified[1])
            frozen = freeze_legacy_stock(self.db_path, "tester")
            self.assertTrue(frozen[0], frozen[1])
        from core.phase5_operations import block_legacy_products_without_base_unit

        blocked = block_legacy_products_without_base_unit(
            self.db_path,
            "منتجات العينة بلا وحدة أساسية مستبعدة من اختبار الاستلام",
            "tester",
        )
        self.assertTrue(blocked[0], blocked[1])
        activated = activate_decimal_cutover(self.db_path, "tester")
        self.assertTrue(activated[0], activated[1])
        return activated

    def _receive(self, po_id, key):
        self._activate_decimal()
        return post_purchase_receipt(po_id, key, self.db_path)

    def _order(self, quantity, conversion, cost, unit_name):
        success, payload = create_snapshot_purchase_order(
            self.supplier_id,
            [{
                "product_id": self.product_id,
                "purchase_unit_id": self._unit(unit_name),
                "quantity": quantity,
                "conversion_factor": conversion,
                "purchase_unit_cost": cost,
            }],
            self.db_path,
        )
        self.assertTrue(success, payload)
        return payload["purchase_order_id"]

    def test_snapshot_does_not_change_stock_or_prices_while_posting_is_disabled(self):
        before = self._product_row()
        sales_before = self._sale_snapshot()
        po_id = self._order("2", "24", "240", "Carton")
        self.assertEqual(self._product_row(), before)
        self.assertFalse(post_purchase_receipt(po_id, "receipt-off", self.db_path)[0])
        self.assertEqual(self._product_row(), before)
        self.assertEqual(self._sale_snapshot(), sales_before)
        connection = sqlite3.connect(self.db_path)
        try:
            line = connection.execute(
                "SELECT quantity_decimal, conversion_factor_decimal, base_quantity_decimal, line_total_decimal, base_unit_cost, purchase_unit_cost_decimal FROM purchase_order_items WHERE po_id=?",
                (po_id,),
            ).fetchone()
            status = connection.execute("SELECT status FROM purchase_orders WHERE id=?", (po_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(line, ("2.0000", "24.0000", "48.00000000", "480.000000", "10.000000", "240.00"))
        self.assertEqual(status, "قيد الانتظار")
        # Legacy receiving counts the 48 base pieces, not the 2 cartons.
        received = mark_po_received(po_id, db_path=self.db_path)
        self.assertTrue(received[0], received[1])
        self.assertEqual(self._product_row()[0], before[0] + 48)
        self.assertEqual(self._sale_snapshot(), sales_before)

    def test_receipts_opening_balance_duplicate_and_rollback(self):
        sales_before = self._sale_snapshot()
        self.assertGreater(len(sales_before), 0)
        blocked = self._product("P3-LEGACY-STOCK", stock=5, cost=99, selling=150)
        ensure_product_unit(blocked, "Piece", 1, cost_price=99, selling_price=150, is_default=True, db_path=self.db_path)
        other = self._product("P3-OPEN", stock=0, cost=99, selling=80)
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            connection = sqlite3.connect(self.db_path)
            try:
                blocked_unit = connection.execute("SELECT id FROM product_units WHERE product_id=?", (blocked,)).fetchone()[0]
            finally:
                connection.close()
            success, payload = create_snapshot_purchase_order(
                self.supplier_id,
                [{"product_id": blocked, "purchase_unit_id": blocked_unit, "quantity": "1", "conversion_factor": "1", "purchase_unit_cost": "10"}],
                self.db_path,
            )
            self.assertTrue(success, payload)
            self.assertFalse(post_purchase_receipt(payload["purchase_order_id"], "blocked-stock", self.db_path)[0])

            self.assertTrue(self._open(self.product_id, "0", None, "open-zero")[0])
            self.assertTrue(self._open(other, "10", "8.000000", "open-10")[0])
            conflict = self._open(other, "99", "1.000000", "open-10")
            self.assertFalse(conflict[0])
            self.assertEqual(conflict[1]["status_code"], 409)
            first = self._order("2", "24", "240", "Carton")
            posted, result = self._receive(first, "receipt-1")
            self.assertTrue(posted, result)
            self.assertEqual(result["lines"][0]["average_cost"], "10.000000")
            self.assertEqual(result["lines"][0]["stock_quantity_decimal"], "48.00000000")
            replay, replay_payload = post_purchase_receipt(first, "receipt-1", self.db_path)
            self.assertTrue(replay, replay_payload)
            self.assertTrue(replay_payload["idempotent"])
            self.assertFalse(post_purchase_receipt(first, "receipt-other", self.db_path)[0])

            second = self._order("24", "1", "12", "Piece")
            posted, result = post_purchase_receipt(second, "receipt-2", self.db_path)
            self.assertTrue(posted, result)
            self.assertEqual(result["lines"][0]["average_cost"], "10.666667")
            self.assertEqual(result["lines"][0]["stock_quantity_decimal"], "72.00000000")

            ensure_product_unit(other, "Carton", 24, cost_price=99, selling_price=80, is_default=True, db_path=self.db_path)
            connection = sqlite3.connect(self.db_path)
            try:
                other_unit = connection.execute(
                    "SELECT pu.id FROM product_units pu JOIN units u ON u.id=pu.unit_id WHERE pu.product_id=? AND u.name='Carton'",
                    (other,),
                ).fetchone()[0]
                stored_average = connection.execute("SELECT average_cost, cost_price, selling_price, stock_quantity FROM products WHERE id=?", (other,)).fetchone()
            finally:
                connection.close()
            self.assertEqual(stored_average[0], "8.000000")
            self.assertEqual(stored_average[1], 99)
            self.assertEqual(stored_average[2], 80)
            self.assertEqual(stored_average[3], 0)
            success, payload = create_snapshot_purchase_order(
                self.supplier_id,
                [{"product_id": other, "purchase_unit_id": other_unit, "quantity": "2", "conversion_factor": "24", "purchase_unit_cost": "240"}],
                self.db_path,
            )
            self.assertTrue(success, payload)
            posted, result = post_purchase_receipt(payload["purchase_order_id"], "receipt-open", self.db_path)
            self.assertTrue(posted, result)
            self.assertEqual(result["lines"][0]["average_cost"], "9.655172")

            broken = self._order("1", "6", "30", "Pack")
            connection = sqlite3.connect(self.db_path)
            try:
                connection.execute("UPDATE purchase_order_items SET line_total_decimal=NULL WHERE po_id=?", (broken,))
                connection.commit()
            finally:
                connection.close()
            before = self._product_row()
            self.assertFalse(post_purchase_receipt(broken, "receipt-broken", self.db_path)[0])
            self.assertEqual(self._product_row(), before)
            connection = sqlite3.connect(self.db_path)
            try:
                status = connection.execute("SELECT status, receipt_posting_key FROM purchase_orders WHERE id=?", (broken,)).fetchone()
                key = connection.execute("SELECT 1 FROM posting_keys WHERE posting_key='receipt-broken'").fetchone()
            finally:
                connection.close()
            self.assertEqual(status, ("قيد الانتظار", None))
            self.assertIsNone(key)
        self.assertEqual(self._sale_snapshot(), sales_before)
        self.assertEqual(self._product_row()[1], 99)
        self.assertEqual(self._product_row()[2], 150)

    def test_concurrent_receipts_post_once(self):
        po_id = self._order("2", "6", "30", "Pack")
        results = []

        def attempt(key):
            results.append(post_purchase_receipt(po_id, key, self.db_path))

        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            self._activate_decimal()
            first = threading.Thread(target=attempt, args=("concurrent-a",))
            second = threading.Thread(target=attempt, args=("concurrent-b",))
            first.start()
            second.start()
            first.join()
            second.join()
        successes = [payload for ok, payload in results if ok and not payload.get("idempotent")]
        self.assertEqual(len(successes), 1)
        self.assertEqual(self._product_row()[3], "12.00000000")
        self.assertEqual(self._product_row()[4], "5.000000")
        self.assertEqual(self._product_row()[0], 0)

    def test_opening_replay_conflict_and_authorized_zero(self):
        sales_before = self._sale_snapshot()
        other = self._product("P3-OTHER-KEY", stock=0, cost=99, selling=80)
        legacy = self._product("P3-LEGACY-ZERO", stock=5, cost=99, selling=80)
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            self.assertFalse(post_verified_opening_balance(self.product_id, "1", "5", "missing-verification", self.db_path, base_unit_id=self._base_unit_id(), verification_date="2026-10-27 15:00:00")[0])
            self.assertFalse(post_verified_opening_balance(self.product_id, "1", "5", "missing-unit", self.db_path, verified_by="counter", verification_date="2026-10-27 15:00:00")[0])
            first = self._open(self.product_id, "10", "8.000000", "same-opening")
            self.assertTrue(first[0], first[1])
            replay = self._open(self.product_id, "10", "8.000000", "same-opening")
            self.assertTrue(replay[0], replay[1])
            self.assertTrue(replay[1]["idempotent"])
            self.assertEqual(replay[1]["quantity_decimal"], first[1]["quantity_decimal"])
            self.assertEqual(replay[1]["average_cost"], "8.000000")
            self.assertEqual(replay[1]["base_unit_id"], self._base_unit_id())
            different_payload = self._open(self.product_id, "11", "8.000000", "same-opening")
            self.assertFalse(different_payload[0])
            self.assertEqual(different_payload[1]["status_code"], 409)
            second_key = self._open(self.product_id, "10", "8.000000", "second-opening")
            self.assertFalse(second_key[0])
            self.assertEqual(second_key[1]["status_code"], 409)
            other_conflict = self._open(other, "4", "3.000000", "same-opening")
            self.assertFalse(other_conflict[0])
            self.assertEqual(other_conflict[1]["status_code"], 409)

            unauthorized = self._open(legacy, "0", None, "unauthorized-zero", reconciliation_reason="counted empty")
            self.assertFalse(unauthorized[0])
            missing_reason = self._open(legacy, "0", None, "missing-reason", zero_stock_authorized=True)
            self.assertFalse(missing_reason[0])
            authorized = self._open(legacy, "0", None, "authorized-zero", zero_stock_authorized=True, reconciliation_reason="physical count is zero")
            self.assertTrue(authorized[0], authorized[1])
            connection = sqlite3.connect(self.db_path)
            try:
                opening_count = connection.execute("SELECT COUNT(*) FROM opening_balances WHERE product_id=?", (self.product_id,)).fetchone()[0]
                audit = connection.execute(
                    "SELECT quantity_decimal, average_cost, verified_by, verification_date, base_unit_id, cutover_id, reconciliation_reason, zero_stock_authorized FROM opening_balances WHERE product_id=?",
                    (legacy,),
                ).fetchone()
                legacy_row = connection.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price FROM products WHERE id=?", (legacy,)).fetchone()
                other_row = connection.execute("SELECT stock_quantity_decimal, average_cost FROM products WHERE id=?", (other,)).fetchone()
                version_count = connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=21").fetchone()[0]
                index = connection.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_opening_balances_product_cutover'").fetchone()
            finally:
                connection.close()
            self.assertEqual(opening_count, 1)
            self.assertEqual(audit[0], "0.0000")
            self.assertIsNone(audit[1])
            self.assertEqual(audit[2], "counter")
            self.assertEqual(audit[3], "2026-10-27 15:00:00")
            self.assertEqual(audit[4], self._base_unit_id())
            self.assertEqual(audit[5], PHASE3_CUTOVER_ID)
            self.assertEqual(audit[6], "physical count is zero")
            self.assertEqual(audit[7], 1)
            self.assertEqual(legacy_row, (5, "0.0000", None, 99.0, 80.0))
            self.assertEqual(other_row, (None, None))
            self.assertEqual(version_count, 1)
            self.assertIsNotNone(index)
            ensure_product_unit(legacy, "Piece", 1, cost_price=99, selling_price=80, is_default=True, db_path=self.db_path)
            connection = sqlite3.connect(self.db_path)
            try:
                legacy_unit = connection.execute("SELECT id FROM product_units WHERE product_id=?", (legacy,)).fetchone()[0]
            finally:
                connection.close()
            success, payload = create_snapshot_purchase_order(
                self.supplier_id,
                [{"product_id": legacy, "purchase_unit_id": legacy_unit, "quantity": "1", "conversion_factor": "1", "purchase_unit_cost": "10"}],
                self.db_path,
            )
            self.assertTrue(success, payload)
            posted, result = self._receive(payload["purchase_order_id"], "after-authorized-zero")
            self.assertTrue(posted, result)
            self.assertEqual(result["lines"][0]["stock_quantity_decimal"], "1.00000000")
            self.assertEqual(result["lines"][0]["average_cost"], "10.000000")
            connection = sqlite3.connect(self.db_path)
            try:
                legacy_after = connection.execute("SELECT stock_quantity, cost_price, selling_price FROM products WHERE id=?", (legacy,)).fetchone()
            finally:
                connection.close()
            self.assertEqual(legacy_after, (5, 99.0, 80.0))
        self.assertEqual(self._sale_snapshot(), sales_before)
        self.assertEqual(self._product_row()[1], 99)
        self.assertEqual(self._product_row()[2], 150)

    def test_failed_opening_rolls_back_and_receipt_payload_conflicts(self):
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            with patch("core.phase3_purchasing._insert_posting_key", side_effect=RuntimeError("forced failure")):
                failed = self._open(self.product_id, "4", "6.000000", "rollback-opening")
            self.assertFalse(failed[0])
            connection = sqlite3.connect(self.db_path)
            try:
                product = connection.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price FROM products WHERE id=?", (self.product_id,)).fetchone()
                openings = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
                key = connection.execute("SELECT 1 FROM posting_keys WHERE posting_key='rollback-opening'").fetchone()
            finally:
                connection.close()
            self.assertEqual(product[1], None)
            self.assertIsNone(product[2])
            self.assertEqual(product[3], 99.0)
            self.assertEqual(product[4], 150.0)
            self.assertEqual(openings, 0)
            self.assertIsNone(key)

            first = self._order("2", "6", "30", "Pack")
            posted, result = self._receive(first, "shared-receipt")
            self.assertTrue(posted, result)
            replay = post_purchase_receipt(first, "shared-receipt", self.db_path)
            self.assertTrue(replay[0], replay[1])
            self.assertTrue(replay[1]["idempotent"])
            self.assertEqual(replay[1]["lines"][0]["stock_quantity_decimal"], "12.00000000")
            second = self._order("1", "1", "10", "Piece")
            conflict = post_purchase_receipt(second, "shared-receipt", self.db_path)
            self.assertFalse(conflict[0])
            self.assertEqual(conflict[1]["status_code"], 409)
            opening_conflict = self._open(self.product_id, "1", "5.000000", "shared-receipt")
            self.assertFalse(opening_conflict[0])
            self.assertEqual(opening_conflict[1]["status_code"], 409)
            connection = sqlite3.connect(self.db_path)
            try:
                status = connection.execute("SELECT status FROM purchase_orders WHERE id=?", (second,)).fetchone()[0]
                stock = connection.execute("SELECT stock_quantity, stock_quantity_decimal, selling_price FROM products WHERE id=?", (self.product_id,)).fetchone()
            finally:
                connection.close()
            self.assertEqual(status, "قيد الانتظار")
            self.assertEqual(stock, (0, "12.00000000", 150.0))

    def test_mixed_verified_and_unverified_receipt_rolls_back(self):
        verified = self._product("P3-VERIFIED", stock=0, cost=99, selling=70)
        unverified = self._product("P3-UNVERIFIED", stock=5, cost=99, selling=70)
        ensure_product_unit(verified, "Piece", 1, cost_price=99, selling_price=70, is_default=True, db_path=self.db_path)
        ensure_product_unit(unverified, "Piece", 1, cost_price=99, selling_price=70, is_default=True, db_path=self.db_path)
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            self.assertTrue(self._open(verified, "10", "8.000000", "mixed-open")[0])
            connection = sqlite3.connect(self.db_path)
            try:
                verified_unit = connection.execute("SELECT id FROM product_units WHERE product_id=?", (verified,)).fetchone()[0]
                unverified_unit = connection.execute("SELECT id FROM product_units WHERE product_id=?", (unverified,)).fetchone()[0]
            finally:
                connection.close()
            success, payload = create_snapshot_purchase_order(
                self.supplier_id,
                [
                    {"product_id": verified, "purchase_unit_id": verified_unit, "quantity": "1", "conversion_factor": "1", "purchase_unit_cost": "10"},
                    {"product_id": unverified, "purchase_unit_id": unverified_unit, "quantity": "1", "conversion_factor": "1", "purchase_unit_cost": "10"},
                ],
                self.db_path,
            )
            self.assertTrue(success, payload)
            self._activate_decimal()
            posted, result = post_purchase_receipt(payload["purchase_order_id"], "mixed-receipt", self.db_path)
            self.assertFalse(posted, result)
            connection = sqlite3.connect(self.db_path)
            try:
                verified_row = connection.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost, cost_price, selling_price FROM products WHERE id=?", (verified,)).fetchone()
                unverified_row = connection.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost, selling_price FROM products WHERE id=?", (unverified,)).fetchone()
                status = connection.execute("SELECT status, receipt_posting_key FROM purchase_orders WHERE id=?", (payload["purchase_order_id"],)).fetchone()
                key = connection.execute("SELECT 1 FROM posting_keys WHERE posting_key='mixed-receipt'").fetchone()
            finally:
                connection.close()
        self.assertEqual(verified_row, (0, "10.0000", "8.000000", 99.0, 70.0))
        self.assertEqual(unverified_row, (5, None, None, 70.0))
        self.assertEqual(status, ("قيد الانتظار", None))
        self.assertIsNone(key)

    def test_decimal_conversion_is_snapshotted_and_posted(self):
        carton = self._unit("Carton")
        connection = sqlite3.connect(self.db_path)
        try:
            pieces = connection.execute("SELECT pieces_per_unit FROM product_units WHERE id=?", (carton,)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(pieces, 24)
        self.assertTrue(set_unit_conversion_factor(carton, "24.5", db_path=self.db_path)[0])
        rejected, message = create_snapshot_purchase_order(
            self.supplier_id,
            [{"product_id": self.product_id, "purchase_unit_id": carton, "quantity": "2", "conversion_factor": "24", "purchase_unit_cost": "240"}],
            self.db_path,
        )
        self.assertFalse(rejected, message)
        po_id = self._order("2", "24.5", "240", "Carton")
        self.assertTrue(set_unit_conversion_factor(carton, "10", db_path=self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        try:
            line = connection.execute(
                "SELECT conversion_factor_decimal, base_quantity_decimal, line_total_decimal FROM purchase_order_items WHERE po_id=?",
                (po_id,),
            ).fetchone()
            pieces_after = connection.execute("SELECT pieces_per_unit FROM product_units WHERE id=?", (carton,)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(line, ("24.5000", "49.00000000", "480.000000"))
        self.assertEqual(pieces_after, 24)
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            self._activate_decimal()
            posted, result = post_purchase_receipt(po_id, "decimal-conversion", self.db_path)
        self.assertTrue(posted, result)
        self.assertEqual(result["lines"][0]["base_quantity"], "49.00000000")
        self.assertEqual(result["lines"][0]["average_cost"], average_cost_to_storage(Decimal("480") / Decimal("49")))
        self.assertEqual(self._product_row()[0], 0)
        self.assertEqual(self._product_row()[1], 99)
        self.assertEqual(self._product_row()[2], 150)


class ProductionAndApiTests(unittest.TestCase):
    def test_production_database_is_refused(self):
        from core.phase1_foundation import production_database_path

        production = production_database_path()
        before_size = production.stat().st_size
        before_mtime = production.stat().st_mtime_ns
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_phase3(production)
        self.assertFalse(post_purchase_receipt(1, "prod", production)[0])
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.FRACTIONAL_POSTING_ENABLED", True), patch("core.phase4_sales.WEIGHTED_AVERAGE_COST_ENABLED", True), patch("core.phase4_sales.LEGACY_STOCK_WRITERS_ACTIVE", False):
            self.assertFalse(post_purchase_receipt(1, "prod", production)[0])
            self.assertFalse(post_verified_opening_balance(1, "1", "1", "prod-open", production)[0])
        self.assertEqual(production.stat().st_size, before_size)
        self.assertEqual(production.stat().st_mtime_ns, before_mtime)
        self.assertFalse(Path(str(production) + "-wal").exists())

    def test_preview_api_rejects_bad_precision_and_does_not_post(self):
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, "api.db")
        os.environ["STORE_DB_PATH"] = db_path
        os.environ["STORE_MANAGER_PASSWORD"] = "manager123"
        os.environ["STORE_CASHIER_PASSWORD"] = "cashier123"
        init_db(db_path, seed_sample_data=True)
        from api.app import create_app

        try:
            with TestClient(create_app()) as client:
                login = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                self.assertEqual(login.status_code, 200, login.text)
                rejected = client.post(
                    "/api/purchase-orders/cost-preview",
                    json={"quantity": "1.00015", "conversion_factor": "24", "purchase_unit_cost": "240"},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                quoted = client.post(
                    "/api/purchase-orders/cost-preview",
                    json={"quantity": "2", "conversion_factor": "24", "purchase_unit_cost": "240"},
                )
                self.assertEqual(quoted.status_code, 200, quoted.text)
                body = quoted.json()
                self.assertEqual(body["base_quantity_decimal"], "48.00000000")
                self.assertEqual(body["line_total_decimal"], "480.000000")
                self.assertEqual(body["base_unit_cost"], "10.000000")
                self.assertFalse(body["weighted_average_cost_enabled"])
                self.assertIsNone(body["weighted_average_preview"])
                connection = sqlite3.connect(db_path)
                try:
                    product_id = connection.execute("SELECT id FROM products LIMIT 1").fetchone()[0]
                finally:
                    connection.close()
                ensure_product_unit(product_id, "Carton", 24, cost_price=10, selling_price=20, is_default=False, db_path=db_path)
                connection = sqlite3.connect(db_path)
                try:
                    unit_id = connection.execute(
                        "SELECT pu.id FROM product_units pu JOIN units u ON u.id=pu.unit_id WHERE pu.product_id=? AND u.name='Carton'",
                        (product_id,),
                    ).fetchone()[0]
                finally:
                    connection.close()
                self.assertTrue(set_unit_conversion_factor(unit_id, "24.5", db_path=db_path)[0])
                mismatch = client.post(
                    "/api/purchase-orders/cost-preview",
                    json={"quantity": "2", "conversion_factor": "24", "purchase_unit_cost": "240", "purchase_unit_id": unit_id},
                )
                self.assertEqual(mismatch.status_code, 422, mismatch.text)
                matched = client.post(
                    "/api/purchase-orders/cost-preview",
                    json={"quantity": "2", "conversion_factor": "24.5", "purchase_unit_cost": "240", "purchase_unit_id": unit_id},
                )
                self.assertEqual(matched.status_code, 200, matched.text)
                self.assertEqual(matched.json()["conversion_factor_decimal"], "24.5000")
                self.assertEqual(matched.json()["base_quantity_decimal"], "49.00000000")
        finally:
            temp_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
