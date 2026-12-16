import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from api.routers.auth import reset_login_throttle
from api.security import SecurityConfigError
from core.auth import AccountProvisioningError, seed_default_users
from core.db import init_db


class SecurityEnvironment:
    def __init__(self, **values):
        self.values = values
        self.previous = {}

    def __enter__(self):
        for name, value in self.values.items():
            self.previous[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        return self

    def __exit__(self, *_args):
        for name, value in self.previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        reset_login_throttle()


def _temp_db():
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    os.remove(path)
    return path


class AccountBootstrapTests(unittest.TestCase):
    def test_missing_passwords_do_not_create_accounts(self):
        database = _temp_db()
        init_db(database, seed_sample_data=False)
        with SecurityEnvironment(STORE_ENV=None, STORE_MANAGER_PASSWORD=None, STORE_CASHIER_PASSWORD=None):
            with self.assertRaises(AccountProvisioningError) as raised:
                seed_default_users(database)
        self.assertNotIn("manager123", str(raised.exception))
        connection = sqlite3.connect(database)
        try:
            count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 0)

    def test_production_rejects_published_and_staging_passwords_without_echoing_them(self):
        database = _temp_db()
        init_db(database, seed_sample_data=False)
        with SecurityEnvironment(STORE_ENV="production", STORE_MANAGER_PASSWORD="manager123", STORE_CASHIER_PASSWORD="cashier123"):
            with self.assertRaises(AccountProvisioningError) as raised:
                seed_default_users(database)
        self.assertNotIn("manager123", str(raised.exception))
        with SecurityEnvironment(
            STORE_ENV="production",
            STORE_MANAGER_PASSWORD="staging-manager-pass",
            STORE_CASHIER_PASSWORD="staging-cashier-pass",
        ):
            with self.assertRaises(AccountProvisioningError) as raised:
                seed_default_users(database)
        self.assertNotIn("staging-manager-pass", str(raised.exception))

    def test_existing_users_are_not_replaced(self):
        database = _temp_db()
        init_db(database, seed_sample_data=False)
        with SecurityEnvironment(
            STORE_ENV="production",
            STORE_MANAGER_PASSWORD="production-manager-pass",
            STORE_CASHIER_PASSWORD="production-cashier-pass",
        ):
            seed_default_users(database)
        with SecurityEnvironment(STORE_ENV="production", STORE_MANAGER_PASSWORD=None, STORE_CASHIER_PASSWORD=None):
            seed_default_users(database)
        from api.app import create_app

        with SecurityEnvironment(STORE_ENV=None, STORE_DB_PATH=database, STORE_MANAGER_PASSWORD="manager123", STORE_CASHIER_PASSWORD="cashier123"):
            with TestClient(create_app()) as client:
                denied = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                allowed = client.post("/api/auth/login", json={"username": "manager", "password": "production-manager-pass"})
        self.assertEqual(denied.status_code, 401)
        self.assertNotIn("production-manager-pass", denied.text)
        self.assertEqual(allowed.status_code, 200)

    def test_explicit_test_credentials_still_seed_outside_production(self):
        database = _temp_db()
        init_db(database, seed_sample_data=False)
        with SecurityEnvironment(STORE_ENV=None, STORE_MANAGER_PASSWORD="manager123", STORE_CASHIER_PASSWORD="cashier123"):
            seed_default_users(database)
        connection = sqlite3.connect(database)
        try:
            count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 2)


class SessionAndExposureTests(unittest.TestCase):
    def _client(self, **env):
        database = _temp_db()
        values = {
            "STORE_DB_PATH": database,
            "STORE_ENV": None,
            "STORE_COOKIE_SECURE": None,
            "STORE_ENABLE_API_DOCS": None,
            "STORE_CORS_ORIGINS": None,
            "STORE_MANAGER_PASSWORD": "manager123",
            "STORE_CASHIER_PASSWORD": "cashier123",
        }
        values.update(env)
        return SecurityEnvironment(**values)

    def test_development_cookie_is_not_secure_and_production_cookie_is(self):
        with self._client() as _env:
            from api.app import create_app

            with TestClient(create_app()) as client:
                response = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                self.assertEqual(response.status_code, 200)
                issued = response.headers["set-cookie"].lower()
                self.assertIn("httponly", issued)
                self.assertIn("samesite=lax", issued)
                self.assertNotIn("secure", issued)
        with self._client(
            STORE_ENV="production",
            STORE_MANAGER_PASSWORD="production-manager-pass",
            STORE_CASHIER_PASSWORD="production-cashier-pass",
        ) as _env:
            from api.app import create_app

            with TestClient(create_app()) as client:
                response = client.post("/api/auth/login", json={"username": "manager", "password": "production-manager-pass"})
                self.assertEqual(response.status_code, 200)
                self.assertIn("secure", response.headers["set-cookie"].lower())

    def test_production_startup_fails_before_creating_a_database_when_secure_is_disabled(self):
        root = tempfile.mkdtemp(prefix="phase6b-secure-")
        database = str(Path(root) / "unused.db")
        with self._client(STORE_DB_PATH=database, STORE_ENV="production", STORE_COOKIE_SECURE="0"):
            from api.app import create_app

            with self.assertRaises(SecurityConfigError):
                with TestClient(create_app()):
                    pass
        self.assertFalse(os.path.exists(database))

    def test_production_docs_are_closed_unless_a_manager_is_explicitly_enabled(self):
        with self._client(STORE_ENV="production", STORE_MANAGER_PASSWORD="production-manager-pass", STORE_CASHIER_PASSWORD="production-cashier-pass"):
            from api.app import create_app

            with TestClient(create_app()) as client:
                self.assertEqual(client.get("/docs").status_code, 404)
                self.assertEqual(client.get("/openapi.json").status_code, 404)
        with self._client(
            STORE_ENV="production",
            STORE_ENABLE_API_DOCS="1",
            STORE_MANAGER_PASSWORD="production-manager-pass",
            STORE_CASHIER_PASSWORD="production-cashier-pass",
        ):
            from api.app import create_app

            with TestClient(create_app(), base_url="https://testserver") as client:
                closed = client.get("/openapi.json")
                self.assertEqual(closed.status_code, 401)
                self.assertEqual(client.post("/api/auth/login", json={"username": "cashier", "password": "production-cashier-pass"}).status_code, 200)
                self.assertEqual(client.get("/openapi.json").status_code, 403)
                client.post("/api/auth/logout")
                self.assertEqual(client.post("/api/auth/login", json={"username": "manager", "password": "production-manager-pass"}).status_code, 200)
                self.assertEqual(client.get("/openapi.json").status_code, 200)

    def test_foreign_origin_is_rejected_and_wildcard_cors_is_refused(self):
        with self._client() as _env:
            from api.app import create_app

            with TestClient(create_app()) as client:
                rejected = client.post(
                    "/api/auth/login",
                    json={"username": "manager", "password": "manager123"},
                    headers={"Origin": "http://evil.example"},
                )
                self.assertEqual(rejected.status_code, 403)
                self.assertNotIn("manager123", rejected.text)
                allowed = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                self.assertEqual(allowed.status_code, 200)
        with SecurityEnvironment(STORE_CORS_ORIGINS="*"):
            from api.app import create_app

            with self.assertRaises(SecurityConfigError):
                create_app()

    def test_login_failures_are_throttled_without_echoing_the_password(self):
        with self._client() as _env:
            from api.app import create_app

            with TestClient(create_app()) as client:
                secret = "not-a-stored-password"
                for _ in range(8):
                    failed = client.post("/api/auth/login", json={"username": "throttle-user", "password": secret})
                    self.assertEqual(failed.status_code, 401)
                    self.assertNotIn(secret, failed.text)
                blocked = client.post("/api/auth/login", json={"username": "throttle-user", "password": secret})
                self.assertEqual(blocked.status_code, 429)
                self.assertNotIn(secret, blocked.text)

    def test_login_replaces_the_previous_session_and_password_change_ends_it(self):
        with self._client() as _env:
            from api.app import create_app

            app = create_app()
            with TestClient(app) as client:
                first = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                previous = first.cookies["store_session"]
                second = client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
                self.assertNotEqual(second.cookies["store_session"], previous)
                with TestClient(app) as old_client:
                    old_client.cookies.set("store_session", previous)
                    self.assertEqual(old_client.get("/api/auth/me").status_code, 401)
                manager_id = next(user["id"] for user in client.get("/api/users").json() if user["username"] == "manager")
                changed = client.put(f"/api/users/{manager_id}", json={"password": "rotated-manager-pass"})
                self.assertEqual(changed.status_code, 200)
                self.assertEqual(client.get("/api/auth/me").status_code, 401)
                self.assertEqual(client.post("/api/auth/login", json={"username": "manager", "password": "manager123"}).status_code, 401)
                self.assertEqual(client.post("/api/auth/login", json={"username": "manager", "password": "rotated-manager-pass"}).status_code, 200)


class AuthorizationBoundaryTests(unittest.TestCase):
    def test_cashier_and_anonymous_calls_cannot_perform_privileged_operations(self):
        database = _temp_db()
        bodies = {
            ("put", "/api/products/1"): {"sku": "X", "name": "X", "cost_price": 1, "selling_price": 2, "stock_quantity": 0, "reorder_level": 1},
            ("put", "/api/products/1/base-unit"): {"unit_name": "Piece"},
            ("post", "/api/products/1/stock"): {"new_quantity": 1},
            ("post", "/api/products/1/decimal-adjustment"): {"new_quantity": "1.0000", "reason": "count", "posting_key": "adjust"},
            ("post", "/api/purchase-orders"): {"supplier_id": 1, "items": [{"product_id": 1, "quantity": 1, "unit_cost": 1}]},
            ("post", "/api/purchase-orders/1/receive"): None,
            ("post", "/api/purchase-orders/1/receive-decimal"): {"posting_key": "receive"},
            ("post", "/api/purchase-returns/decimal"): {"purchase_order_item_id": 1, "quantity": "1", "posting_key": "return"},
            ("get", "/api/analytics/overview"): None,
            ("get", "/api/analytics/export.csv"): None,
            ("get", "/api/operations/readiness"): None,
            ("get", "/api/users"): None,
            ("post", "/api/users"): {"username": "extra", "password": "extra-password", "role": "cashier"},
            ("put", "/api/customers/1"): {"name": "A", "phone": "1", "email": "", "loyalty_points": 0},
        }
        with SecurityEnvironment(
            STORE_DB_PATH=database,
            STORE_ENV=None,
            STORE_MANAGER_PASSWORD="manager123",
            STORE_CASHIER_PASSWORD="cashier123",
        ):
            from api.app import create_app

            with TestClient(create_app()) as client:
                for (method, path), body in bodies.items():
                    anonymous = client.request(method, path, json=body) if body is not None else client.request(method, path)
                    self.assertEqual(anonymous.status_code, 401, path)
                self.assertEqual(client.post("/api/auth/login", json={"username": "cashier", "password": "cashier123"}).status_code, 200)
                for (method, path), body in bodies.items():
                    response = client.request(method, path, json=body) if body is not None else client.request(method, path)
                    self.assertEqual(response.status_code, 403, path)
                client.post("/api/auth/logout")
                self.assertEqual(client.post("/api/auth/login", json={"username": "manager", "password": "manager123"}).status_code, 200)
                self.assertEqual(client.get("/api/operations/readiness").status_code, 200)
                self.assertEqual(client.get("/api/users").status_code, 200)


if __name__ == "__main__":
    unittest.main()
