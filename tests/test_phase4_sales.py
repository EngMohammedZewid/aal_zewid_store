import os
import sqlite3
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.db import (
    add_product,
    adjust_stock,
    calculate_session_summary,
    ensure_product_unit,
    get_combined_report_rows,
    get_dashboard_summary,
    get_financial_overview,
    get_returnable_sale_items,
    get_sale_details,
    get_sales_chart_data,
    get_top_selling_products_data,
    init_db,
    open_pos_session,
    preview_sale_return,
    mark_po_received,
    record_sale,
    record_sale_return,
    set_product_base_unit,
    set_unit_conversion_factor,
    update_product,
)
from core.decimals import DecimalInputError
from core.decimals import FRACTIONAL_POSTING_ENABLED as SOURCE_FRACTIONAL_POSTING_ENABLED
from core.decimals import WEIGHTED_AVERAGE_COST_ENABLED as SOURCE_WEIGHTED_AVERAGE_COST_ENABLED
from core.phase1_foundation import ProductionMigrationBlocked
from core.cutover import activate_decimal_cutover
from core.phase3_purchasing import commit_opening_for_cutover, create_snapshot_purchase_order, post_purchase_receipt, post_verified_opening_balance
from core.phase4_sales import (
    FRACTIONAL_POSTING_ENABLED,
    LEGACY_STOCK_WRITERS_ACTIVE,
    WEIGHTED_AVERAGE_COST_ENABLED,
    allocate_currency,
    customer_return_average,
    remaining_currency_share,
    decimal_financial_report,
    invoice_tax,
    migrate_phase4,
    post_customer_return,
    post_fractional_sale,
    post_purchase_return,
    quote_purchase_return,
    quote_sale_line,
)
from core.decimals import average_cost_to_storage


def posting_enabled():
    return patch.multiple(
        "core.phase4_sales",
        FRACTIONAL_POSTING_ENABLED=True,
        WEIGHTED_AVERAGE_COST_ENABLED=True,
        LEGACY_STOCK_WRITERS_ACTIVE=False,
    )


class QuoteTests(unittest.TestCase):
    def test_fractional_quantities_keep_exact_base_and_cogs(self):
        half = quote_sale_line("1", "0.5", "20.00", "10.000000")
        self.assertEqual(half["base_quantity"], Decimal("0.5000"))
        self.assertEqual(half["cogs_amount"], Decimal("5.0000000"))
        quarter = quote_sale_line("1", "0.25", "20.00", "10.000000")
        self.assertEqual(quarter["base_quantity"], Decimal("0.2500"))
        carton = quote_sale_line("2", "24", "240.00", "10.000000")
        self.assertEqual(carton["base_quantity"], Decimal("48"))
        self.assertEqual(carton["cogs_amount"], Decimal("480"))
        tiny = quote_sale_line("0.0001", "0.0001", "0.01", "10.000000")
        self.assertEqual(tiny["base_quantity"], Decimal("0.00000001"))
        self.assertEqual(tiny["cogs_amount"], Decimal("0.00000010"))
        self.assertEqual(quote_sale_line("1.00000", "1", "20.00", "10.000000")["quantity"], Decimal("1.0000"))

    def test_invalid_sale_and_return_values_are_rejected(self):
        for args in (("1.00015", "1", "20.00", "10.000000"), ("1", "0.00001", "20.00", "10.000000"), ("0", "1", "20.00", "10.000000"), ("-1", "1", "20.00", "10.000000"), ("1", "1", "0", "10.000000"), ("1", "1", "-1", "10.000000")):
            with self.assertRaises(DecimalInputError):
                quote_sale_line(*args)
        with self.assertRaises(DecimalInputError):
            quote_sale_line(1.5, "1", "20.00", "10.000000")
        with self.assertRaises(DecimalInputError):
            quote_purchase_return("1.00015", "24", "240.00", "9.655172")
        with self.assertRaises(DecimalInputError):
            quote_purchase_return("0", "24", "240.00", "9.655172")

    def test_discount_tax_and_return_average(self):
        self.assertEqual(invoice_tax("250.00"), Decimal("20.00"))
        self.assertEqual(allocate_currency([Decimal("10"), Decimal("240")], "25.00"), [Decimal("1.00"), Decimal("24.00")])
        self.assertEqual(allocate_currency([Decimal("10"), Decimal("240")], "20.00"), [Decimal("0.80"), Decimal("19.20")])
        eight = allocate_currency([Decimal("0.10")] * 8, "0.06")
        self.assertEqual(sum(eight, Decimal("0.00")), Decimal("0.06"))
        self.assertEqual(eight, [Decimal("0.01")] * 6 + [Decimal("0.00"), Decimal("0.00")])
        unequal = allocate_currency([Decimal("1.00"), Decimal("2.00"), Decimal("3.00")], "0.10")
        self.assertEqual(sum(unequal, Decimal("0.00")), Decimal("0.10"))
        self.assertTrue(all(share >= 0 for share in unequal))
        pieces = []
        already = Decimal("0.00")
        for index in range(5):
            piece = remaining_currency_share("0.03", already, Decimal("0.2"), index == 4)
            pieces.append(piece)
            already += piece
        self.assertEqual(pieces, [Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("0.00"), Decimal("0.00")])
        self.assertEqual(sum(pieces, Decimal("0.00")), Decimal("0.03"))
        returned = customer_return_average("100", "12.450000", "0.5", "10.000000")
        self.assertEqual(returned, Decimal("2500") / Decimal("201"))
        self.assertEqual(customer_return_average("0", None, "0.5", "10.000000"), Decimal("10.000000"))
        purchase = quote_purchase_return("1", "24", "240.00", "9.655172")
        self.assertEqual(purchase["base_quantity"], Decimal("24"))
        self.assertEqual(purchase["refund_amount"], Decimal("240.00"))
        self.assertEqual(purchase["carrying_value"], Decimal("24") * Decimal("9.655172"))
        self.assertEqual(purchase["variance_amount"], Decimal("240.00") - (Decimal("24") * Decimal("9.655172")))

    def test_flags_stay_disabled(self):
        self.assertFalse(SOURCE_FRACTIONAL_POSTING_ENABLED)
        self.assertFalse(SOURCE_WEIGHTED_AVERAGE_COST_ENABLED)
        self.assertFalse(FRACTIONAL_POSTING_ENABLED)
        self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)
        self.assertTrue(LEGACY_STOCK_WRITERS_ACTIVE)


class SaleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "phase4.db")
        init_db(self.db_path, seed_sample_data=True)
        self.product_id = self._product("P4-SHEET", stock=80, cost=99, selling=20)
        base = set_product_base_unit(self.product_id, "Sheet", db_path=self.db_path)
        self.assertTrue(base[0], base[1])
        self.base_unit_id = base[1]["base_unit_id"]
        ensure_product_unit(self.product_id, "Sheet", 1, cost_price=99, selling_price=20, is_default=True, db_path=self.db_path)
        ensure_product_unit(self.product_id, "Carton", 24, cost_price=99, selling_price=240, is_default=False, db_path=self.db_path)
        self.sheet_unit = self._unit("Sheet")
        self.carton_unit = self._unit("Carton")
        self.assertTrue(set_unit_conversion_factor(self.sheet_unit, "1", db_path=self.db_path)[0])
        self.assertTrue(set_unit_conversion_factor(self.carton_unit, "24", db_path=self.db_path)[0])
        self.legacy_sale = self._legacy_sale()
        opened_session, self.session_id = open_pos_session(100, db_path=self.db_path)
        self.assertTrue(opened_session, self.session_id)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _product(self, sku, stock, cost, selling):
        self.assertTrue(add_product(sku, sku, None, cost, selling, stock, 1, None, db_path=self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM products WHERE sku=?", (sku,)).fetchone()[0]
        finally:
            connection.close()

    def _unit(self, name, product_id=None):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                """
                SELECT pu.id FROM product_units pu
                JOIN units u ON u.id = pu.unit_id
                WHERE pu.product_id=? AND u.name=?
                """,
                (self.product_id if product_id is None else product_id, name),
            ).fetchone()[0]
        finally:
            connection.close()

    def _supplier(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()[0]
        finally:
            connection.close()

    def _legacy_sale(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                """
                SELECT s.id, s.total_amount, s.discount, s.tax_amount, si.quantity, si.unit_price, si.subtotal, si.base_unit_cost, si.cogs_amount
                FROM sales s JOIN sale_items si ON si.sale_id=s.id
                WHERE s.posting_key IS NULL
                ORDER BY si.id
                """
            ).fetchall()
        finally:
            connection.close()

    def _row(self, product_id=None):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT stock_quantity, cost_price, selling_price, stock_quantity_decimal, average_cost FROM products WHERE id=?",
                (self.product_id if product_id is None else product_id,),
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

    def _open(self, product_id, quantity, average, key):
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            return commit_opening_for_cutover(
                product_id,
                quantity,
                average,
                key,
                self.db_path,
                self._backup(),
                actor="counter",
                verified_by="counter",
                base_unit_id=self._product_base_unit(product_id),
                verification_date="2026-10-27 15:00:00",
            )

    def _activate(self):
        from core.phase4_sales import decimal_cutover_enabled

        if not decimal_cutover_enabled():
            return True, {"skipped": True}
        from core.cutover import DECIMAL_ACTIVE, current_cutover_state

        if current_cutover_state(self.db_path) == DECIMAL_ACTIVE:
            return True, {"state": DECIMAL_ACTIVE, "idempotent": True}
        from core.phase5_operations import block_legacy_products_without_base_unit

        blocked = block_legacy_products_without_base_unit(
            self.db_path,
            "منتجات العينة بلا وحدة أساسية مستبعدة من اختبار البيع",
            "tester",
        )
        if current_cutover_state(self.db_path) == DECIMAL_ACTIVE:
            return True, {"state": DECIMAL_ACTIVE, "idempotent": True}
        if not blocked[0]:
            return blocked
        activated = activate_decimal_cutover(self.db_path, "tester")
        if not activated[0] and current_cutover_state(self.db_path) == DECIMAL_ACTIVE:
            return True, {"state": DECIMAL_ACTIVE, "idempotent": True}
        return activated

    def _product_base_unit(self, product_id):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT base_unit_id FROM products WHERE id=?", (product_id,)).fetchone()[0]
        finally:
            connection.close()

    def _sale_lines(self):
        return [
            {"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "0.5", "conversion_factor": "1", "unit_price": "20.00"},
            {"product_id": self.product_id, "product_unit_id": self.carton_unit, "quantity": "1", "conversion_factor": "24", "unit_price": "240.00"},
        ]

    def _post_sale(self, lines=None, key="sale-1", discount="25.00"):
        activated = self._activate()
        if not activated[0]:
            return activated
        return post_fractional_sale(self._sale_lines() if lines is None else lines, discount, "كاش", key, self.db_path, session_id=self.session_id)

    def _return(self, sale_id, lines, key, db_path=None):
        return post_customer_return(sale_id, lines, key, self.db_path, session_id=self.session_id)

    def test_posting_stays_off_and_legacy_sale_still_uses_integer_stock(self):
        before = self._row()
        self.assertFalse(self._post_sale()[0])
        self.assertEqual(self._row(), before)
        legacy = self._product("P4-LEGACY", stock=5, cost=4, selling=8)
        ensure_product_unit(legacy, "Piece", 1, cost_price=4, selling_price=8, is_default=True, db_path=self.db_path)
        unit_id = self._unit("Piece", legacy)
        posted, sale_id = record_sale(None, [{"product_id": legacy, "product_unit_id": unit_id, "quantity": 1, "unit_price": 8, "subtotal": 8}], 8.64, 0, 0.64, "كاش", db_path=self.db_path)
        self.assertTrue(posted, sale_id)
        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute("SELECT stock_quantity, stock_quantity_decimal FROM products WHERE id=?", (legacy,)).fetchone()
            version = connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=22").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(row, (4, None))
        self.assertEqual(version, 1)
        self.assertEqual(self._legacy_sale()[: len(self.legacy_sale)], self.legacy_sale)

    def test_mixed_units_snapshot_cogs_return_and_later_average(self):
        overview_before = get_financial_overview(db_path=self.db_path)
        with posting_enabled():
            self.assertFalse(self._post_sale()[0])
            opened = self._open(self.product_id, "100", "10.000000", "open-sheet")
            self.assertTrue(opened[0], opened[1])
            posted, sale = self._post_sale()
            self.assertTrue(posted, sale)
            self.assertEqual(Decimal(sale["cogs_amount"]), Decimal("245"))
            self.assertEqual(Decimal(sale["pre_tax_revenue"]), Decimal("225"))
            self.assertEqual(Decimal(sale["tax_decimal"]), Decimal("20.00"))
            self.assertEqual(Decimal(sale["gross_profit"]), Decimal("-20"))
            self.assertEqual(Decimal(sale["lines"][0]["base_quantity_decimal"]), Decimal("0.5"))
            self.assertEqual(Decimal(sale["lines"][1]["base_quantity_decimal"]), Decimal("24"))
            self.assertEqual(Decimal(sale["lines"][0]["cogs_amount"]), Decimal("5"))
            self.assertEqual(Decimal(sale["lines"][1]["cogs_amount"]), Decimal("240"))
            self.assertEqual(sale["lines"][0]["discount_decimal"], "1.00")
            self.assertEqual(sale["lines"][1]["discount_decimal"], "24.00")
            self.assertEqual(sale["lines"][0]["tax_decimal"], "0.80")
            self.assertEqual(sale["lines"][1]["tax_decimal"], "19.20")
            self.assertEqual(sale["lines"][0]["base_unit_cost"], "10.000000")
            row = self._row()
            self.assertEqual(row[0], 80)
            self.assertEqual(row[1], 99)
            self.assertEqual(row[2], 20)
            self.assertEqual(Decimal(row[3]), Decimal("75.5"))
            self.assertEqual(row[4], "10.000000")
            replay, replay_payload = self._post_sale()
            self.assertTrue(replay_payload["idempotent"])
            self.assertEqual(Decimal(self._row()[3]), Decimal("75.5"))
            conflict = self._post_sale(key="sale-1", discount="0.00")
            self.assertFalse(conflict[0])
            self.assertEqual(conflict[1]["status_code"], 409)

            supplier_id = self._supplier()
            created, order = create_snapshot_purchase_order(
                supplier_id,
                [{"product_id": self.product_id, "purchase_unit_id": self.sheet_unit, "quantity": "24.5", "conversion_factor": "1", "purchase_unit_cost": "20.00"}],
                self.db_path,
            )
            self.assertTrue(created, order)
            with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
                received, receipt = post_purchase_receipt(order["purchase_order_id"], "receipt-after-sale", self.db_path)
            self.assertTrue(received, receipt)
            self.assertEqual(receipt["lines"][0]["average_cost"], "12.450000")
            self.assertEqual(Decimal(receipt["lines"][0]["stock_quantity_decimal"]), Decimal("100"))
            returned, result = self._return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "0.5"}],
                "return-half",
                self.db_path,
            )
            self.assertTrue(returned, result)
            self.assertEqual(Decimal(result["returned_revenue"]), Decimal("9"))
            self.assertEqual(Decimal(result["reversed_cogs"]), Decimal("5"))
            self.assertEqual(result["lines"][0]["average_cost"], average_cost_to_storage(Decimal("2500") / Decimal("201")))
            self.assertEqual(Decimal(result["lines"][0]["stock_quantity_decimal"]), Decimal("100.5"))
            self.assertEqual(self._row()[0], 80)
            self.assertEqual(self._row()[1], 99)
            self.assertEqual(self._row()[2], 20)
            duplicate = self._return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "0.5"}],
                "return-half-again",
                self.db_path,
            )
            self.assertFalse(duplicate[0])
            self.assertEqual(Decimal(self._row()[3]), Decimal("100.5"))
            replay_return = self._return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "0.5"}],
                "return-half",
                self.db_path,
            )
            self.assertTrue(replay_return[1]["idempotent"])
            changed_key = self._return(sale["sale_id"], [{"original_sale_item_id": sale["lines"][1]["sale_item_id"], "quantity": "1"}], "return-half", self.db_path)
            self.assertFalse(changed_key[0])
            self.assertEqual(changed_key[1]["status_code"], 409)

        report_ok, report = decimal_financial_report(self.db_path)
        self.assertTrue(report_ok, report)
        self.assertFalse(report["posting_enabled"])
        self.assertEqual(Decimal(report["pre_tax_revenue"]), Decimal("225"))
        self.assertEqual(Decimal(report["discounts"]), Decimal("25"))
        self.assertEqual(Decimal(report["historical_cogs"]), Decimal("245"))
        self.assertEqual(Decimal(report["returned_revenue"]), Decimal("9"))
        self.assertEqual(Decimal(report["reversed_cogs"]), Decimal("5"))
        self.assertEqual(Decimal(report["gross_profit"]), Decimal("-24"))
        self.assertEqual(Decimal(report["tax_collected"]), Decimal("19.20"))
        self.assertNotEqual(Decimal(report["gross_profit"]), Decimal(report["pre_tax_revenue"]) - Decimal(report["returned_revenue"]) - Decimal(report["historical_cogs"]) + Decimal(report["tax_collected"]))
        self.assertEqual(Decimal(report["inventory_value"]), Decimal("100.5") * Decimal(result["lines"][0]["average_cost"]))
        self.assertGreaterEqual(report["unvalued_sales_count"], 1)
        self.assertGreater(Decimal(report["unvalued_sales_subtotal"]), 0)
        self.assertGreater(report["unvalued_stock_products"], 0)
        overview_after = get_financial_overview(db_path=self.db_path)
        self.assertNotIn("valuation", overview_before)
        self.assertEqual(overview_after["gross_cogs"], 245)
        self.assertEqual(overview_after["returns_total"], 9)
        self.assertEqual(overview_after["gross_profit_after_returns"], -24)
        self.assertGreaterEqual(overview_after["unvalued_sales_count"], 1)
        self.assertEqual(overview_after["tax_collected"], 19.2)
        self.assertEqual(self._legacy_sale(), self.legacy_sale)
        connection = sqlite3.connect(self.db_path)
        try:
            integer_lines = connection.execute("SELECT COUNT(*) FROM sale_items WHERE sale_id=?", (sale["sale_id"],)).fetchone()[0]
            stored = connection.execute(
                "SELECT quantity_decimal, conversion_factor_decimal, base_quantity_decimal, unit_price_decimal, base_unit_cost, cogs_amount FROM phase4_sale_lines WHERE sale_id=? ORDER BY id",
                (sale["sale_id"],),
            ).fetchall()
            legacy_returns = connection.execute("SELECT COUNT(*) FROM sale_returns").fetchone()[0]
            decimal_returns = connection.execute("SELECT COUNT(*) FROM phase4_customer_returns").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(integer_lines, 0)
        self.assertEqual(Decimal(stored[0][0]), Decimal("0.5"))
        self.assertEqual(stored[0][1], "1.0000")
        self.assertEqual(Decimal(stored[0][2]), Decimal("0.5"))
        self.assertEqual(stored[0][3], "20.00")
        self.assertEqual(stored[0][4], "10.000000")
        self.assertEqual(Decimal(stored[0][5]), Decimal("5"))
        self.assertEqual(legacy_returns, 0)
        self.assertEqual(decimal_returns, 1)
        available = get_returnable_sale_items(sale["sale_id"], db_path=self.db_path)
        self.assertIsNone(available[0]["quantity"])
        self.assertEqual(Decimal(available[0]["quantity_label"]), Decimal("0.5"))
        self.assertEqual(Decimal(available[0]["available_return_quantity"]), Decimal("0"))
        self.assertEqual(available[0]["line_source"], "decimal")
        details = get_sale_details(sale["sale_id"], db_path=self.db_path)
        self.assertEqual(details[0]["quantity_label"], available[0]["quantity_label"])
        self.assertFalse(preview_sale_return(sale["sale_id"], [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": 1}], db_path=self.db_path)[0])

    def test_partial_returns_allocate_the_remaining_tax(self):
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "10", "10.000000", "open-partial")[0])
            posted, sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                key="sale-partial",
                discount="0.00",
            )
            self.assertTrue(posted, sale)
            self.assertEqual(Decimal(sale["tax_decimal"]), Decimal("1.60"))
            item_id = sale["lines"][0]["sale_item_id"]
            first, first_body = self._return(sale["sale_id"], [{"original_sale_item_id": item_id, "quantity": "0.25"}], "partial-1", self.db_path)
            second, second_body = self._return(sale["sale_id"], [{"original_sale_item_id": item_id, "quantity": "0.25"}], "partial-2", self.db_path)
            self.assertTrue(first and second, (first_body, second_body))
            self.assertEqual(first_body["lines"][0]["tax_decimal"], "0.40")
            self.assertEqual(second_body["lines"][0]["tax_decimal"], "0.40")
            self.assertFalse(self._return(sale["sale_id"], [{"original_sale_item_id": item_id, "quantity": "0.60"}], "partial-too-much", self.db_path)[0])
            final, final_body = self._return(sale["sale_id"], [{"original_sale_item_id": item_id, "quantity": "0.50"}], "partial-final", self.db_path)
            self.assertTrue(final, final_body)
            self.assertEqual(final_body["lines"][0]["tax_decimal"], "0.80")
            self.assertFalse(self._return(sale["sale_id"], [{"original_sale_item_id": item_id, "quantity": "0.25"}], "partial-extra", self.db_path)[0])
            self.assertEqual(Decimal(self._row()[3]), Decimal("10"))
        self.assertEqual(Decimal(first_body["lines"][0]["tax_decimal"]) + Decimal(second_body["lines"][0]["tax_decimal"]) + Decimal(final_body["lines"][0]["tax_decimal"]), Decimal("1.60"))

    def test_return_uses_the_sale_conversion_snapshot(self):
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "48", "10.000000", "open-snapshot")[0])
            posted, sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.carton_unit, "quantity": "1", "conversion_factor": "24", "unit_price": "240.00"}],
                key="sale-snapshot",
                discount="0.00",
            )
            self.assertTrue(posted, sale)
            self.assertTrue(set_unit_conversion_factor(self.carton_unit, "10", db_path=self.db_path)[0])
            returned, result = self._return(
                sale["sale_id"],
                [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "1"}],
                "return-snapshot",
                self.db_path,
            )
            self.assertTrue(returned, result)
            self.assertEqual(Decimal(result["lines"][0]["base_quantity_decimal"]), Decimal("24"))
            self.assertEqual(Decimal(self._row()[3]), Decimal("48"))
            connection = sqlite3.connect(self.db_path)
            try:
                pieces = connection.execute("SELECT pieces_per_unit FROM product_units WHERE id=?", (self.carton_unit,)).fetchone()[0]
            finally:
                connection.close()
        self.assertEqual(pieces, 24)

    def test_decimal_stock_does_not_fall_back_to_integer_stock(self):
        scarce = self._product("P4-SCARCE", stock=1000, cost=99, selling=20)
        set_product_base_unit(scarce, "Piece", db_path=self.db_path)
        ensure_product_unit(scarce, "Piece", 1, cost_price=99, selling_price=20, is_default=True, db_path=self.db_path)
        unit_id = self._unit("Piece", scarce)
        self.assertTrue(set_unit_conversion_factor(unit_id, "1", db_path=self.db_path)[0])
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "80", "10.000000", "open-sheet-for-cutover")[0])
            self.assertTrue(self._open(scarce, "1", "10.000000", "open-scarce")[0])
            self.assertTrue(self._activate()[0])
            refused = post_fractional_sale(
                [{"product_id": scarce, "product_unit_id": unit_id, "quantity": "2", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                "oversell",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertFalse(refused[0])
            exact, exact_body = post_fractional_sale(
                [{"product_id": scarce, "product_unit_id": unit_id, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                "0.00",
                "كاش",
                "exact",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(exact, exact_body)
        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute("SELECT stock_quantity, stock_quantity_decimal, average_cost FROM products WHERE id=?", (scarce,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(row[0], 1000)
        self.assertEqual(Decimal(row[1]), Decimal("0"))
        self.assertEqual(row[2], "10.000000")

    def test_aggregated_lines_cannot_oversell_and_missing_setup_rolls_back(self):
        missing = self._product("P4-NO-OPEN", stock=50, cost=99, selling=20)
        ensure_product_unit(missing, "Piece", 24, cost_price=99, selling_price=20, is_default=True, db_path=self.db_path)
        missing_unit = self._unit("Piece", missing)
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "100", "10.000000", "open-aggregate")[0])
            line = {"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "60", "conversion_factor": "1", "unit_price": "20.00"}
            self.assertFalse(self._post_sale([line, dict(line)], key="aggregate", discount="0.00")[0])
            self.assertEqual(Decimal(self._row()[3]), Decimal("100"))
            self.assertFalse(self._post_sale([{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1.00015", "conversion_factor": "1", "unit_price": "20.00"}], key="bad-precision", discount="0.00")[0])
            self.assertFalse(post_fractional_sale([], "0.00", "كاش", "empty", self.db_path, session_id=self.session_id)[0])
            self.assertFalse(self._post_sale(discount="999.00", key="too-much-discount")[0])
            self.assertFalse(post_fractional_sale([{"product_id": missing, "product_unit_id": missing_unit, "quantity": "1", "conversion_factor": "24", "unit_price": "20.00"}], "0.00", "كاش", "no-setup", self.db_path, session_id=self.session_id)[0])
            connection = sqlite3.connect(self.db_path)
            try:
                stock = connection.execute("SELECT stock_quantity, stock_quantity_decimal FROM products WHERE id=?", (missing,)).fetchone()
                sales = connection.execute("SELECT COUNT(*) FROM sales WHERE posting_key IS NOT NULL").fetchone()[0]
            finally:
                connection.close()
        self.assertEqual(stock, (50, None))
        self.assertEqual(sales, 0)

    def test_failed_insert_rolls_back_the_sale(self):
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "100", "10.000000", "open-rollback")[0])
            with patch("core.phase4_sales._insert_posting_key", side_effect=RuntimeError("forced failure")):
                failed = self._post_sale(discount="0.00", key="rollback-sale")
            self.assertFalse(failed[0])
            connection = sqlite3.connect(self.db_path)
            try:
                sales = connection.execute("SELECT COUNT(*) FROM sales WHERE posting_key='rollback-sale'").fetchone()[0]
                keys = connection.execute("SELECT COUNT(*) FROM posting_keys WHERE posting_key='rollback-sale'").fetchone()[0]
            finally:
                connection.close()
        self.assertEqual(sales, 0)
        self.assertEqual(keys, 0)
        self.assertEqual(Decimal(self._row()[3]), Decimal("100"))
        self.assertEqual(self._row()[4], "10.000000")

    def test_concurrent_same_key_posts_once_and_two_sales_cannot_oversell(self):
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "100", "10.000000", "open-concurrent")[0])
            results = []

            def same_key():
                results.append(self._post_sale(discount="0.00", key="same-sale"))

            first = threading.Thread(target=same_key)
            second = threading.Thread(target=same_key)
            first.start()
            second.start()
            first.join()
            second.join()
            self.assertTrue(all(ok for ok, _payload in results), results)
            non_idempotent = [payload for ok, payload in results if ok and not payload.get("idempotent")]
            idempotent = [payload for ok, payload in results if ok and payload.get("idempotent")]
            self.assertEqual(len(non_idempotent), 1)
            self.assertEqual(len(idempotent), 1)
            self.assertEqual(Decimal(self._row()[3]), Decimal("75.5"))
            follow, follow_body = self._post_sale(discount="0.00", key="same-sale")
            self.assertTrue(follow_body["idempotent"])

            raced = []

            def sell_all(key):
                raced.append(
                    post_fractional_sale(
                        [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "75.5", "conversion_factor": "1", "unit_price": "20.00"}],
                        "0.00",
                        "كاش",
                        key,
                        self.db_path,
                        session_id=self.session_id,
                    )
                )

            left = threading.Thread(target=sell_all, args=("race-a",))
            right = threading.Thread(target=sell_all, args=("race-b",))
            left.start()
            right.start()
            left.join()
            right.join()
        self.assertEqual(len([payload for ok, payload in raced if ok]), 1)
        self.assertEqual(Decimal(self._row()[3]), Decimal("0"))
        self.assertEqual(self._row()[0], 80)

    def test_purchase_return_removes_current_value_without_changing_average(self):
        product_id = self._product("P4-PURCHASE", stock=0, cost=99, selling=30)
        set_product_base_unit(product_id, "Piece", db_path=self.db_path)
        ensure_product_unit(product_id, "Piece", 1, cost_price=99, selling_price=30, is_default=True, db_path=self.db_path)
        ensure_product_unit(product_id, "Carton", 24, cost_price=99, selling_price=300, is_default=False, db_path=self.db_path)
        piece = self._unit("Piece", product_id)
        carton = self._unit("Carton", product_id)
        self.assertTrue(set_unit_conversion_factor(piece, "1", db_path=self.db_path)[0])
        self.assertTrue(set_unit_conversion_factor(carton, "24", db_path=self.db_path)[0])
        with posting_enabled(), patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            self.assertTrue(self._open(self.product_id, "80", "10.000000", "open-sheet-for-cutover")[0])
            self.assertTrue(self._open(product_id, "10", "8.000000", "open-purchase")[0])
            created, order = create_snapshot_purchase_order(
                self._supplier(),
                [{"product_id": product_id, "purchase_unit_id": carton, "quantity": "2", "conversion_factor": "24", "purchase_unit_cost": "240.00"}],
                self.db_path,
            )
            self.assertTrue(created, order)
            self.assertTrue(self._activate()[0])
            received, receipt = post_purchase_receipt(order["purchase_order_id"], "purchase-receipt", self.db_path)
            self.assertTrue(received, receipt)
            self.assertEqual(receipt["lines"][0]["average_cost"], average_cost_to_storage(Decimal("560") / Decimal("58")))
            connection = sqlite3.connect(self.db_path)
            try:
                item_id = connection.execute("SELECT id FROM purchase_order_items WHERE po_id=?", (order["purchase_order_id"],)).fetchone()[0]
            finally:
                connection.close()
            self.assertTrue(set_unit_conversion_factor(carton, "10", db_path=self.db_path)[0])
            returned, result = post_purchase_return(item_id, "1", "purchase-return-1", self.db_path)
            self.assertTrue(returned, result)
            self.assertEqual(Decimal(result["base_quantity_decimal"]), Decimal("24"))
            self.assertEqual(Decimal(result["refund_amount"]), Decimal("240"))
            self.assertEqual(Decimal(result["carrying_value"]), Decimal("24") * Decimal("9.655172"))
            self.assertEqual(Decimal(result["variance_amount"]), Decimal("8.275872"))
            self.assertEqual(result["average_cost"], average_cost_to_storage(Decimal("560") / Decimal("58")))
            self.assertEqual(Decimal(result["stock_quantity_decimal"]), Decimal("34"))
            self.assertTrue(post_purchase_return(item_id, "1", "purchase-return-1", self.db_path)[1]["idempotent"])
            conflict = post_purchase_return(item_id, "2", "purchase-return-1", self.db_path)
            self.assertFalse(conflict[0])
            self.assertEqual(conflict[1]["status_code"], 409)
            too_much = post_purchase_return(item_id, "2", "purchase-return-too-much", self.db_path)
            self.assertFalse(too_much[0])
            sold, sale = post_fractional_sale(
                [{"product_id": product_id, "product_unit_id": piece, "quantity": "20", "conversion_factor": "1", "unit_price": "30.00"}],
                "0.00",
                "كاش",
                "sell-down",
                self.db_path,
                session_id=self.session_id,
            )
            self.assertTrue(sold, sale)
            self.assertFalse(post_purchase_return(item_id, "1", "purchase-return-no-stock", self.db_path)[0])
        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute("SELECT stock_quantity, cost_price, selling_price, stock_quantity_decimal, average_cost FROM products WHERE id=?", (product_id,)).fetchone()
            returns = connection.execute("SELECT COUNT(*) FROM purchase_returns").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 99)
        self.assertEqual(row[2], 30)
        self.assertEqual(Decimal(row[3]), Decimal("14"))
        self.assertEqual(row[4], average_cost_to_storage(Decimal("560") / Decimal("58")))
        self.assertEqual(returns, 1)
        report_ok, report = decimal_financial_report(self.db_path)
        self.assertTrue(report_ok, report)
        self.assertEqual(Decimal(report["purchase_return_variance"]), Decimal("8.275872"))

    def test_cross_scope_key_conflicts(self):
        with posting_enabled():
            self.assertTrue(self._open(self.product_id, "10", "10.000000", "open-scope")[0])
            posted, sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                key="shared-key",
                discount="0.00",
            )
            self.assertTrue(posted, sale)
            conflict = self._return(sale["sale_id"], [{"original_sale_item_id": sale["lines"][0]["sale_item_id"], "quantity": "1"}], "shared-key", self.db_path)
            self.assertFalse(conflict[0])
            self.assertEqual(conflict[1]["status_code"], 409)
        self.assertEqual(Decimal(self._row()[3]), Decimal("9"))

    def test_allocation_partials_session_price_and_legacy_lock(self):
        cheap = self._product("P4-CHEAP", stock=20, cost=1, selling=0.10)
        set_product_base_unit(cheap, "Piece", db_path=self.db_path)
        ensure_product_unit(cheap, "Piece", 1, cost_price=1, selling_price=0.10, is_default=True, db_path=self.db_path)
        cheap_unit = self._unit("Piece", cheap)
        self.assertTrue(set_unit_conversion_factor(cheap_unit, "1", db_path=self.db_path)[0])
        narrow = self._product("P4-NARROW", stock=5, cost=1, selling=0.38)
        set_product_base_unit(narrow, "Piece", db_path=self.db_path)
        ensure_product_unit(narrow, "Piece", 1, cost_price=1, selling_price=0.38, is_default=True, db_path=self.db_path)
        narrow_unit = self._unit("Piece", narrow)
        self.assertTrue(set_unit_conversion_factor(narrow_unit, "1", db_path=self.db_path)[0])
        with posting_enabled():
            self.assertTrue(self._open(cheap, "8", "1.000000", "open-cheap")[0])
            self.assertTrue(self._open(narrow, "1", "1.000000", "open-narrow")[0])
            self.assertTrue(self._open(self.product_id, "3", "10.000000", "open-discount")[0])
            self.assertFalse(add_product("P4-LOCKED", "P4-LOCKED", None, 1, 2, 3, 1, None, db_path=self.db_path)[0])
            self.assertFalse(update_product(self.product_id, "P4-SHEET", "P4-SHEET", None, 99, 20, 1, 1, None, db_path=self.db_path)[0])
            self.assertFalse(adjust_stock(self.product_id, 1, db_path=self.db_path)[0])
            self.assertFalse(record_sale(None, [{"product_id": self.product_id, "quantity": 1, "unit_price": 20, "subtotal": 20}], 21.6, 0, 1.6, "كاش", db_path=self.db_path)[0])
            self.assertFalse(record_sale_return(1, self.session_id, [{"original_sale_item_id": 1, "quantity": 1}], "كاش", db_path=self.db_path)[0])
            self.assertFalse(mark_po_received(1, db_path=self.db_path)[0])
            eight_lines = [{"product_id": cheap, "product_unit_id": cheap_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "0.10"} for _ in range(8)]
            posted, eight = self._post_sale(eight_lines, key="eight-lines", discount="0.00")
            self.assertTrue(posted, eight)
            self.assertEqual(sum((Decimal(line["tax_decimal"]) for line in eight["lines"]), Decimal("0.00")), Decimal("0.06"))
            self.assertEqual(eight["tax_decimal"], "0.06")
            posted, narrow_sale = self._post_sale(
                [{"product_id": narrow, "product_unit_id": narrow_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "0.38"}],
                key="narrow-tax",
                discount="0.00",
            )
            self.assertTrue(posted, narrow_sale)
            self.assertEqual(narrow_sale["tax_decimal"], "0.03")
            tax_pieces = []
            for index in range(5):
                ok, body = self._return(narrow_sale["sale_id"], [{"original_sale_item_id": narrow_sale["lines"][0]["sale_item_id"], "quantity": "0.2"}], f"narrow-tax-{index}")
                self.assertTrue(ok, body)
                tax_pieces.append(Decimal(body["lines"][0]["tax_decimal"]))
            self.assertEqual(tax_pieces, [Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("0.00"), Decimal("0.00")])
            self.assertEqual(sum(tax_pieces, Decimal("0.00")), Decimal("0.03"))
            posted, discount_sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                key="narrow-discount",
                discount="0.03",
            )
            self.assertTrue(posted, discount_sale)
            self.assertEqual(discount_sale["lines"][0]["discount_decimal"], "0.03")
            discount_pieces = []
            for index in range(5):
                ok, body = self._return(discount_sale["sale_id"], [{"original_sale_item_id": discount_sale["lines"][0]["sale_item_id"], "quantity": "0.2"}], f"narrow-discount-{index}")
                self.assertTrue(ok, body)
                discount_pieces.append(Decimal(body["lines"][0]["discount_decimal"]))
            self.assertEqual(sum(discount_pieces, Decimal("0.00")), Decimal("0.03"))
            self.assertFalse(self._post_sale([{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "19.00"}], key="bad-price", discount="0.00")[0])
            before_cash = calculate_session_summary(self.session_id, db_path=self.db_path)
            posted, cash_sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                key="cash-sale",
                discount="0.00",
            )
            self.assertTrue(posted, cash_sale)
            after_sale = calculate_session_summary(self.session_id, db_path=self.db_path)
            self.assertEqual(after_sale["cash_sales"], before_cash["cash_sales"] + 21.6)
            partial, partial_body = self._return(cash_sale["sale_id"], [{"original_sale_item_id": cash_sale["lines"][0]["sale_item_id"], "quantity": "0.4"}], "cash-partial")
            self.assertTrue(partial, partial_body)
            final, final_body = self._return(cash_sale["sale_id"], [{"original_sale_item_id": cash_sale["lines"][0]["sale_item_id"], "quantity": "0.6"}], "cash-final")
            self.assertTrue(final, final_body)
            self.assertEqual(Decimal(partial_body["lines"][0]["tax_decimal"]) + Decimal(final_body["lines"][0]["tax_decimal"]), Decimal("1.60"))
            after_refund = calculate_session_summary(self.session_id, db_path=self.db_path)
            self.assertEqual(after_refund["cash_returns"], before_cash["cash_returns"] + 21.6)
            self.assertEqual(after_refund["expected_cash_balance"], before_cash["expected_cash_balance"])
            names, quantities = get_top_selling_products_data(limit=20, db_path=self.db_path)
            self.assertIn("P4-CHEAP", names)
            self.assertEqual(Decimal(quantities[names.index("P4-CHEAP")]), Decimal("8"))
            rows = get_combined_report_rows(db_path=self.db_path)
            refund_amounts = [Decimal(str(row["amount"])) for row in rows if row["transaction_type"] == "Return"]
            self.assertIn(Decimal("8.64"), refund_amounts)
            self.assertIn(Decimal("12.96"), refund_amounts)
            dashboard = get_dashboard_summary(db_path=self.db_path)
            self.assertGreater(dashboard["sales_today"], 0)
            self.assertGreater(dashboard["returns_today"], 0)
            _labels, chart = get_sales_chart_data(db_path=self.db_path)
            self.assertEqual(len(chart), 7)
            posted, race_sale = self._post_sale(
                [{"product_id": self.product_id, "product_unit_id": self.sheet_unit, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}],
                key="race-return-sale",
                discount="0.00",
            )
            self.assertTrue(posted, race_sale)
            raced = []

            def same_return():
                raced.append(self._return(race_sale["sale_id"], [{"original_sale_item_id": race_sale["lines"][0]["sale_item_id"], "quantity": "1"}], "race-return"))

            left = threading.Thread(target=same_return)
            right = threading.Thread(target=same_return)
            left.start()
            right.start()
            left.join()
            right.join()
            self.assertTrue(all(ok for ok, _payload in raced), raced)
            self.assertEqual(len([payload for ok, payload in raced if payload.get("idempotent")]), 1)
        with patch("core.phase3_purchasing.WEIGHTED_AVERAGE_COST_ENABLED", True):
            self.assertFalse(post_purchase_receipt(1, "wac-only", self.db_path)[0])
        self.assertEqual(self._row()[0], 80)


class ProductionAndApiTests(unittest.TestCase):
    def test_production_database_is_refused_without_opening_it(self):
        from core.phase1_foundation import production_database_path

        production = production_database_path()
        before_size = production.stat().st_size
        before_mtime = production.stat().st_mtime_ns
        with self.assertRaises(ProductionMigrationBlocked):
            migrate_phase4(production)
        self.assertFalse(post_fractional_sale([], "0.00", "كاش", "prod", production)[0])
        self.assertFalse(decimal_financial_report(production)[0])
        with posting_enabled():
            self.assertFalse(post_fractional_sale([{"product_id": 1, "product_unit_id": 1, "quantity": "1", "conversion_factor": "1", "unit_price": "1.00"}], "0.00", "كاش", "prod", production)[0])
            self.assertFalse(post_customer_return(1, [{"original_sale_item_id": 1, "quantity": "1"}], "prod", production)[0])
            self.assertFalse(post_purchase_return(1, "1", "prod", production)[0])
        self.assertEqual(production.stat().st_size, before_size)
        self.assertEqual(production.stat().st_mtime_ns, before_mtime)
        self.assertFalse(Path(str(production) + "-wal").exists())
        self.assertFalse(Path(str(production) + "-shm").exists())

    def test_development_routes_do_not_post_while_flags_are_off(self):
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
                rejected = client.post("/api/pos/decimal-sales/preview", json={"quantity": "1.00015", "conversion_factor": "1", "unit_price": "20.00", "average_cost": "10.000000"})
                self.assertEqual(rejected.status_code, 422, rejected.text)
                number_value = client.post("/api/pos/decimal-sales/preview", json={"quantity": 0.5, "conversion_factor": "1", "unit_price": "20.00"})
                self.assertEqual(number_value.status_code, 422, number_value.text)
                quoted = client.post("/api/pos/decimal-sales/preview", json={"quantity": "0.5", "conversion_factor": "1", "unit_price": "20.00", "average_cost": "10.000000"})
                self.assertEqual(quoted.status_code, 200, quoted.text)
                self.assertEqual(Decimal(quoted.json()["base_quantity_decimal"]), Decimal("0.5"))
                self.assertEqual(Decimal(quoted.json()["cogs_amount"]), Decimal("5"))
                self.assertFalse(quoted.json()["posting_enabled"])
                blocked = client.post(
                    "/api/pos/decimal-sales",
                    json={"items": [{"product_id": 1, "product_unit_id": 1, "quantity": "1", "conversion_factor": "1", "unit_price": "20.00"}], "discount": "0.00", "payment_method": "كاش", "posting_key": "api-sale"},
                )
                self.assertEqual(blocked.status_code, 400, blocked.text)
                blocked_return = client.post("/api/purchase-returns/decimal", json={"purchase_order_item_id": 1, "quantity": "1", "posting_key": "api-return"})
                self.assertEqual(blocked_return.status_code, 400, blocked_return.text)
                overview = client.get("/api/analytics/decimal-overview")
                self.assertEqual(overview.status_code, 200, overview.text)
                self.assertEqual(overview.json(), {"enabled": False})
                live = client.get("/api/analytics/overview")
                self.assertEqual(live.status_code, 200, live.text)
                self.assertIn("gross_cogs", live.json())
                connection = sqlite3.connect(db_path)
                try:
                    decimal_sales = connection.execute("SELECT COUNT(*) FROM sales WHERE posting_key IS NOT NULL").fetchone()[0]
                finally:
                    connection.close()
                self.assertEqual(decimal_sales, 0)
        finally:
            temp_dir.cleanup()
            os.environ.pop("STORE_DB_PATH", None)
