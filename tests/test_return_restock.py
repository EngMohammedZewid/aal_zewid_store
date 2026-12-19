import os
import tempfile
import unittest

from core.db import get_connection, get_returnable_sale_items, get_top_selling_products_data, init_db, record_sale_return
from tests import test_financial_flows as flows


class ReturnRestockTests(unittest.TestCase):
    """Legacy returns must put back base pieces, not the number of units returned.

    Products A and B both start with 100 pieces in stock.
    """

    seed_basic_data = flows.StoreDbTestCase.seed_basic_data
    open_session = flows.StoreDbTestCase.open_session
    record_sale_helper = flows.StoreDbTestCase.record_sale_helper
    get_stock = flows.StoreDbTestCase.get_stock

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "returns.db")
        init_db(self.db_path, seed_sample_data=False)
        self.seed_basic_data()
        self.session_id = self.open_session(0)

    def sell_cartons(self, cartons=2):
        line = {"product_id": self.product_a_id, "unit_name": "Carton", "pieces_per_unit": 12, "quantity": cartons, "unit_price": 1000.0, "subtotal": 1000.0 * cartons}
        return self.record_sale_helper(self.session_id, [line])

    def return_units(self, sale_id, quantity):
        line = get_returnable_sale_items(sale_id, db_path=self.db_path)[0]
        ok, result = record_sale_return(sale_id, self.session_id, [{"original_sale_item_id": line["id"], "quantity": quantity}], "كاش", db_path=self.db_path)
        self.assertTrue(ok, result)
        return result

    def test_carton_return_restocks_its_pieces(self):
        sale_id = self.sell_cartons(2)
        self.assertEqual(self.get_stock(self.product_a_id), 76)
        self.return_units(sale_id, 1)
        self.assertEqual(self.get_stock(self.product_a_id), 88)
        self.return_units(sale_id, 1)
        self.assertEqual(self.get_stock(self.product_a_id), 100)

    def test_partial_piece_return(self):
        line = {"product_id": self.product_b_id, "quantity": 5, "unit_price": 80.0, "subtotal": 400.0}
        sale_id = self.record_sale_helper(self.session_id, [line])
        self.assertEqual(self.get_stock(self.product_b_id), 95)
        self.return_units(sale_id, 2)
        self.assertEqual(self.get_stock(self.product_b_id), 97)

    def test_old_row_without_base_quantity_uses_pieces_per_unit(self):
        sale_id = self.sell_cartons(2)
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sale_items SET base_quantity=0 WHERE sale_id=?", (sale_id,))
        conn.commit()
        conn.close()
        self.return_units(sale_id, 1)
        self.assertEqual(self.get_stock(self.product_a_id), 88)

    def test_old_row_without_any_unit_size_restocks_one_piece_per_unit(self):
        sale_id = self.sell_cartons(2)
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sale_items SET base_quantity=0, pieces_per_unit=NULL WHERE sale_id=?", (sale_id,))
        conn.commit()
        conn.close()
        self.return_units(sale_id, 1)
        self.assertEqual(self.get_stock(self.product_a_id), 77)

    def test_top_products_count_pieces_on_old_rows(self):
        sale_id = self.sell_cartons(2)
        pieces = {"product_id": self.product_b_id, "quantity": 5, "unit_price": 80.0, "subtotal": 400.0}
        self.record_sale_helper(self.session_id, [pieces])
        self.return_units(sale_id, 1)
        conn = get_connection(self.db_path)
        conn.execute("UPDATE sale_items SET base_quantity=0")
        conn.commit()
        conn.close()
        names, quantities = get_top_selling_products_data(db_path=self.db_path)
        # 24 pieces of A sold, one 12-piece carton back; 5 pieces of B.
        self.assertEqual(names, ["منتج أ", "منتج ب"])
        self.assertEqual([float(q) for q in quantities], [12.0, 5.0])


if __name__ == "__main__":
    unittest.main()
