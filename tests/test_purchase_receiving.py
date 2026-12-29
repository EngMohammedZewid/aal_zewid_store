import os
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.db import add_supplier, get_product_units, init_db


class PurchaseReceivingTests(unittest.TestCase):
    """The purchase screen's own requests, against a store still on legacy stock."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = os.path.join(self.temp_dir.name, "purchases.db")
        init_db(self.db_path, seed_sample_data=False)
        self.assertTrue(add_supplier("مورد", "", "1", "", "", db_path=self.db_path)[0])
        password = secrets.token_urlsafe(16)
        environment = {
            "STORE_DB_PATH": self.db_path,
            "STORE_MANAGER_PASSWORD": password,
            "STORE_CASHIER_PASSWORD": secrets.token_urlsafe(16),
        }
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        from api.app import create_app

        self.client = TestClient(create_app())
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        login = self.client.post("/api/auth/login", json={"username": "manager", "password": password})
        self.assertEqual(login.status_code, 200, login.text)
        created = self.client.post(
            "/api/products",
            json={
                "sku": "CUP1", "name": "كوب", "cost_price": 1.15, "selling_price": 1.5, "stock_quantity": 10, "reorder_level": 0,
                "units": [
                    {"unit_name": "Piece", "pieces_per_unit": 1, "is_default": True},
                    {"unit_name": "Dozen", "pieces_per_unit": 12, "cost_price": 13.8, "selling_price": 17, "is_default": False},
                    {"unit_name": "Carton", "pieces_per_unit": 1000, "cost_price": 1150, "selling_price": 1400, "is_default": False},
                ],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.product_id = created.json()["id"]

    def units(self):
        return {unit["unit_name"]: unit for unit in get_product_units(self.product_id, db_path=self.db_path)}

    def product(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT stock_quantity, cost_price, selling_price FROM products WHERE id=?", (self.product_id,)).fetchone()
        finally:
            connection.close()

    def save_order(self, *lines):
        items = [
            {"product_id": self.product_id, "purchase_unit_id": self.units()[unit]["id"], "quantity": quantity, "conversion_factor": pieces, "purchase_unit_cost": cost}
            for unit, quantity, pieces, cost in lines
        ]
        saved = self.client.post("/api/purchase-orders/decimal", json={"supplier_id": 1, "items": items})
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()["purchase_order_id"]

    def receive(self, order_id):
        return self.client.post(f"/api/purchase-orders/{order_id}/receive")

    def test_cartons_are_received_as_pieces_at_the_last_cost(self):
        order_id = self.save_order(("Carton", "2", "1000", "1200"))
        self.assertEqual(self.product(), (10, 1.15, 1.5))
        received = self.receive(order_id)
        self.assertEqual(received.status_code, 200, received.text)
        self.assertEqual(self.product(), (2010, 1.2, 1.5))
        units = self.units()
        self.assertEqual({name: (unit["cost_price"], unit["selling_price"]) for name, unit in units.items()},
                         {"Piece": (1.2, 1.5), "Dozen": (13.8, 17), "Carton": (1200, 1400)})
        self.assertEqual(self.receive(order_id).status_code, 400)
        self.assertEqual(self.product()[0], 2010)

    def test_last_line_sets_the_cost_when_a_product_repeats(self):
        order_id = self.save_order(("Carton", "1", "1000", "1200"), ("Dozen", "3", "12", "15"))
        self.assertEqual(self.receive(order_id).status_code, 200)
        self.assertEqual(self.product(), (1046, 1.25, 1.5))

    def test_part_of_a_piece_is_refused_and_nothing_is_saved(self):
        order_id = self.save_order(("Carton", "1", "1000", "1200"), ("Piece", "0.5", "1", "2"))
        self.assertEqual(self.receive(order_id).status_code, 400)
        self.assertEqual(self.product(), (10, 1.15, 1.5))
        self.assertEqual(self.client.get("/api/purchase-orders").json()[0]["status"], "قيد الانتظار")

    def test_the_store_database_can_save_and_receive(self):
        with patch("core.phase1_foundation.production_database_path", return_value=Path(self.db_path).resolve()):
            from core.phase1_foundation import is_production_database

            self.assertTrue(is_production_database(self.db_path))
            order_id = self.save_order(("Carton", "2", "1000", "1200"))
            self.assertEqual(self.receive(order_id).status_code, 200)
            refused = self.client.post(f"/api/purchase-orders/{order_id}/receive-decimal", json={"posting_key": "k"})
            self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.product()[:2], (2010, 1.2))


if __name__ == "__main__":
    unittest.main()
