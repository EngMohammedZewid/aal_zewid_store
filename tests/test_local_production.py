import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from core.db import add_product, calculate_tax, init_db, phase_migrations_enabled, record_sale
from core.decimals import FRACTIONAL_POSTING_ENABLED, WEIGHTED_AVERAGE_COST_ENABLED
from core.phase1_foundation import production_database_path
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE, decimal_cutover_enabled
from tools.local_production import RuntimeConfigError, RuntimeLock, load_config, start

ROOT = Path(__file__).resolve().parents[1]
MANAGER_PASSWORD = "local-runtime-manager"
CASHIER_PASSWORD = "local-runtime-cashier"


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _request(url, method="GET", body=None, cookie=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request_headers = {"Content-Type": "application/json"}
    if cookie:
        request_headers["Cookie"] = f"store_session={cookie}"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = response.read()
            return response.status, response.headers.get("Set-Cookie"), payload
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        exc.close()
        return exc.code, None, payload


class LocalRuntimeConfigTests(unittest.TestCase):
    def test_repository_database_is_refused_before_it_is_opened(self):
        target = production_database_path()
        previous = os.environ.copy()
        try:
            os.environ["STORE_ENV"] = "production"
            os.environ["STORE_DB_PATH"] = str(target)
            os.environ["STORE_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
            os.environ["STORE_LOG_PATH"] = str(Path(tempfile.gettempdir()) / "phase9b1-log.txt")
            os.environ["STORE_MANAGER_PASSWORD"] = MANAGER_PASSWORD
            os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
            os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = "1"
            with self.assertRaises(RuntimeConfigError):
                load_config()
            os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = str(Path(tempfile.gettempdir()) / "other-database.db")
            with self.assertRaises(RuntimeConfigError):
                load_config()
        finally:
            os.environ.clear()
            os.environ.update(previous)
        self.assertTrue(target.is_file())

    def test_confirmation_names_the_production_database_without_enabling_migrations(self):
        target = production_database_path()
        previous = os.environ.copy()
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "other.db"
            other.write_bytes(b"")
            try:
                os.environ["STORE_ENV"] = "production"
                os.environ["STORE_DB_PATH"] = str(target)
                os.environ["STORE_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
                os.environ["STORE_LOG_PATH"] = str(Path(directory) / "runtime.log")
                os.environ["STORE_MANAGER_PASSWORD"] = MANAGER_PASSWORD
                os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
                os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = str(other.resolve())
                with self.assertRaises(RuntimeConfigError):
                    load_config()
                os.environ["STORE_DB_PATH"] = str(other)
                os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = str(target)
                with self.assertRaises(RuntimeConfigError):
                    load_config()
                os.environ["STORE_DB_PATH"] = str(target)
                os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = str(target)
                config = load_config()
                self.assertEqual(config["database"], target.resolve())
                os.environ["STORE_RUNTIME"] = "local-production"
                self.assertFalse(phase_migrations_enabled(str(target)))
                self.assertFalse(decimal_cutover_enabled())
            finally:
                os.environ.clear()
                os.environ.update(previous)

    def test_repository_database_other_than_store_db_stays_refused(self):
        foreign = ROOT / "phase9b2-not-production.db"
        previous = os.environ.copy()
        foreign.write_bytes(b"")
        try:
            os.environ["STORE_ENV"] = "production"
            os.environ["STORE_DB_PATH"] = str(foreign)
            os.environ["STORE_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
            os.environ["STORE_LOG_PATH"] = str(Path(tempfile.gettempdir()) / "phase9b2-log.txt")
            os.environ["STORE_MANAGER_PASSWORD"] = MANAGER_PASSWORD
            os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
            os.environ["STORE_CONFIRM_PRODUCTION_DATABASE"] = str(foreign.resolve())
            with self.assertRaises(RuntimeConfigError):
                load_config()
        finally:
            foreign.unlink(missing_ok=True)
            os.environ.clear()
            os.environ.update(previous)

    def test_stale_lock_cannot_admit_a_second_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "lock.db"
            database.write_bytes(b"")
            Path(str(database) + ".runtime.lock").write_bytes(b"stale-content-past-the-first-byte")
            first = RuntimeLock(database)
            try:
                with self.assertRaises(RuntimeConfigError):
                    RuntimeLock(database)
            finally:
                first.release()
            recovered = RuntimeLock(database)
            recovered.release()

    def test_startup_failure_removes_runtime_metadata(self):
        previous = os.environ.copy()
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fail.db"
            database.write_bytes(b"")
            try:
                os.environ["STORE_ENV"] = "production"
                os.environ["STORE_DB_PATH"] = str(database)
                os.environ["STORE_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
                os.environ["STORE_LOG_PATH"] = str(Path(directory) / "runtime.log")
                os.environ["STORE_MANAGER_PASSWORD"] = MANAGER_PASSWORD
                os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
                os.environ.pop("STORE_CONFIRM_PRODUCTION_DATABASE", None)
                with patch("tools.local_production._serve", side_effect=RuntimeError("bind failed")):
                    with self.assertRaises(RuntimeError):
                        start()
                self.assertFalse(Path(str(database) + ".runtime.json").exists())
                recovered = RuntimeLock(database)
                recovered.release()
            finally:
                os.environ.clear()
                os.environ.update(previous)

    def test_decimal_posting_remains_disabled(self):
        self.assertFalse(FRACTIONAL_POSTING_ENABLED)
        self.assertFalse(WEIGHTED_AVERAGE_COST_ENABLED)
        self.assertTrue(LEGACY_STOCK_WRITERS_ACTIVE)
        self.assertFalse(decimal_cutover_enabled())

    def test_relative_database_path_is_rejected(self):
        previous = os.environ.copy()
        try:
            os.environ["STORE_ENV"] = "production"
            os.environ["STORE_DB_PATH"] = "store.db"
            os.environ["STORE_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
            os.environ["STORE_LOG_PATH"] = str(Path(tempfile.gettempdir()) / "phase9b1-log.txt")
            os.environ["STORE_MANAGER_PASSWORD"] = MANAGER_PASSWORD
            os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
            with self.assertRaises(RuntimeConfigError):
                load_config()
        finally:
            os.environ.clear()
            os.environ.update(previous)

    def test_local_runtime_does_not_apply_schema_versions_19_through_26(self):
        previous = os.environ.get("STORE_RUNTIME")
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "legacy.db")
            os.environ["STORE_RUNTIME"] = "local-production"
            try:
                self.assertFalse(phase_migrations_enabled(database))
                init_db(database, seed_sample_data=False)
            finally:
                if previous is None:
                    os.environ.pop("STORE_RUNTIME", None)
                else:
                    os.environ["STORE_RUNTIME"] = previous
            connection = sqlite3.connect(database)
            try:
                versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
            finally:
                connection.close()
            for version in range(19, 27):
                self.assertNotIn(version, versions)


class LocalRuntimeServerTests(unittest.TestCase):
    def test_isolated_runtime_serves_the_app_and_preserves_legacy_data(self):
        dist = ROOT / "frontend" / "dist" / "index.html"
        if not dist.is_file():
            self.skipTest("frontend production build is not present")
        port = _free_port()
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        directory = Path(work.name)
        database = directory / "isolated.db"
        log_path = directory / "runtime.log"
        init_db(str(database), seed_sample_data=False)
        added, created = add_product("RT1", "منتج تشغيل", None, 4, 10, 6, 1, None, db_path=str(database))
        self.assertTrue(added, created)
        product_id = created["id"]
        connection = sqlite3.connect(database)
        try:
            unit_id = connection.execute(
                "SELECT id FROM product_units WHERE product_id=?",
                (product_id,),
            ).fetchone()[0]
            versions_before = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
            cutover_before = connection.execute("SELECT state FROM cutover_control WHERE id=1").fetchone()[0]
        finally:
            connection.close()
        historical, historical_id = record_sale(
            None,
            [{"product_id": product_id, "product_unit_id": unit_id, "quantity": 1, "unit_price": 10, "subtotal": 10}],
            10,
            0,
            0,
            "كاش",
            db_path=str(database),
        )
        self.assertTrue(historical, historical_id)
        env = os.environ.copy()
        env.update({
            "STORE_ENV": "production",
            "STORE_DB_PATH": str(database),
            "STORE_FRONTEND_DIST": str(ROOT / "frontend" / "dist"),
            "STORE_LOG_PATH": str(log_path),
            "STORE_PORT": str(port),
            "STORE_WORKERS": "1",
            "STORE_MANAGER_PASSWORD": MANAGER_PASSWORD,
            "STORE_CASHIER_PASSWORD": CASHIER_PASSWORD,
            "STORE_OPEN_BROWSER": "0",
        })
        env.pop("STORE_RUNTIME", None)
        env.pop("STORE_CONFIRM_PRODUCTION_DATABASE", None)
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "tools" / "local_production.py"), "start"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.kill)
        origin = f"http://localhost:{port}"
        deadline = time.time() + 30
        health = None
        while time.time() < deadline:
            if process.poll() is not None:
                detail = log_path.read_text(encoding="utf-8") if log_path.exists() else "no log"
                self.fail(detail)
            try:
                health, _, body = _request(origin + "/api/health")
                if health == 200:
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.2)
        self.assertEqual(health, 200, body if health else "no health response")
        health_payload = json.loads(body)
        self.assertTrue(health_payload["ok"])
        self.assertEqual(health_payload["database"], "ok")
        self.assertTrue(health_payload["frontend"])
        rejected, _, _ = _request(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(rejected, 421)
        page, _, page_body = _request(origin + "/inventory/configuration")
        self.assertEqual(page, 200)
        self.assertIn(b'id="root"', page_body)
        asset = next((ROOT / "frontend" / "dist" / "assets").glob("*.js"))
        asset_status, _, asset_body = _request(origin + "/assets/" + asset.name)
        self.assertEqual(asset_status, 200)
        self.assertIn(b"inventory/configuration", asset_body)
        docs, _, _ = _request(origin + "/docs")
        self.assertEqual(docs, 404)
        spec, _, _ = _request(origin + "/openapi.json")
        self.assertEqual(spec, 404)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))
            local_ip = probe.getsockname()[0]
        except OSError:
            local_ip = ""
        finally:
            probe.close()
        if local_ip and not local_ip.startswith("127."):
            remote = socket.socket()
            remote.settimeout(1)
            try:
                with self.assertRaises(OSError):
                    remote.connect((local_ip, port))
            finally:
                remote.close()
        manager_status, manager_cookie, _ = _request(
            origin + "/api/auth/login",
            "POST",
            {"username": "manager", "password": MANAGER_PASSWORD},
        )
        self.assertEqual(manager_status, 200)
        self.assertIn("Secure", manager_cookie)
        self.assertIn("HttpOnly", manager_cookie)
        manager_token = manager_cookie.split("store_session=", 1)[1].split(";", 1)[0]
        me, _, me_body = _request(origin + "/api/auth/me", cookie=manager_token)
        self.assertEqual(me, 200)
        self.assertEqual(json.loads(me_body)["role"], "manager")
        products, _, products_body = _request(origin + "/api/inventory-configuration/products", cookie=manager_token)
        self.assertEqual(products, 200)
        self.assertTrue(json.loads(products_body))
        sale, _, sale_body = _request(origin + f"/api/sales/{historical_id}", cookie=manager_token)
        self.assertEqual(sale, 200)
        self.assertEqual(json.loads(sale_body)["items"][0]["unit_price"], 10)
        session_status, _, _ = _request(
            origin + "/api/pos/session",
            "POST",
            {"opening_balance": 0},
            cookie=manager_token,
        )
        self.assertEqual(session_status, 200)
        subtotal = 10
        tax = float(calculate_tax(subtotal))
        checkout, _, _ = _request(
            origin + "/api/pos/sales",
            "POST",
            {
                "customer_id": None,
                "items": [{"product_id": product_id, "product_unit_id": unit_id, "quantity": 1, "unit_price": 10}],
                "discount": 0,
                "tax_amount": tax,
                "total_amount": round(subtotal + tax, 2),
                "payment_method": "كاش",
            },
            cookie=manager_token,
        )
        self.assertEqual(checkout, 200)
        supplier, _, supplier_body = _request(
            origin + "/api/suppliers",
            "POST",
            {"name": "مورّد محلي", "phone": "0500000000"},
            cookie=manager_token,
        )
        self.assertEqual(supplier, 200, supplier_body)
        connection = sqlite3.connect(database)
        try:
            supplier_id = connection.execute("SELECT id FROM suppliers ORDER BY id DESC LIMIT 1").fetchone()[0]
        finally:
            connection.close()
        purchase, _, purchase_body = _request(
            origin + "/api/purchase-orders",
            "POST",
            {"supplier_id": supplier_id, "items": [{"product_id": product_id, "quantity": 1, "unit_cost": 4}]},
            cookie=manager_token,
        )
        self.assertEqual(purchase, 200, purchase_body)
        mode, _, mode_body = _request(origin + "/api/operations/mode", cookie=manager_token)
        self.assertEqual(mode, 200)
        mode_payload = json.loads(mode_body)
        self.assertFalse(mode_payload["decimal_posting"])
        self.assertTrue(mode_payload["flags"]["legacy_stock_writers_active"])
        cashier_status, cashier_cookie, _ = _request(
            origin + "/api/auth/login",
            "POST",
            {"username": "cashier", "password": CASHIER_PASSWORD},
        )
        self.assertEqual(cashier_status, 200)
        cashier_token = cashier_cookie.split("store_session=", 1)[1].split(";", 1)[0]
        forbidden, _, _ = _request(origin + "/api/inventory-configuration/products", cookie=cashier_token)
        self.assertEqual(forbidden, 403)
        connection = sqlite3.connect(database)
        try:
            connection.execute("UPDATE auth_sessions SET expires_at='2000-01-01 00:00:00'")
            connection.commit()
            stock = connection.execute("SELECT stock_quantity, cost_price FROM products WHERE id=?", (product_id,)).fetchone()
        finally:
            connection.close()
        expired, _, _ = _request(origin + "/api/auth/me", cookie=manager_token)
        self.assertEqual(expired, 401)
        self.assertEqual(stock, (4, 4))
        runtime_meta = json.loads(Path(str(database) + ".runtime.json").read_text(encoding="utf-8"))
        denied, _, _ = _request(origin + "/api/runtime/shutdown", "POST", {})
        self.assertEqual(denied, 403)
        wrong, _, _ = _request(
            origin + "/api/runtime/shutdown",
            "POST",
            {},
            headers={"X-Store-Shutdown": "not-the-token"},
        )
        self.assertEqual(wrong, 403)
        logged = log_path.read_text(encoding="utf-8")
        self.assertNotIn(MANAGER_PASSWORD, logged)
        self.assertNotIn(CASHIER_PASSWORD, logged)
        self.assertNotIn(runtime_meta["token"], logged)
        stop = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "local_production.py"), "stop"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(stop.returncode, 0, stop.stderr)
        process.wait(timeout=15)
        self.assertFalse(Path(str(database) + "-wal").exists())
        self.assertFalse(Path(str(database) + "-shm").exists())
        self.assertFalse(Path(str(database) + ".runtime.json").exists())
        connection = sqlite3.connect(database)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            versions_after = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
            cutover_after = connection.execute("SELECT state FROM cutover_control WHERE id=1").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(integrity, "ok")
        self.assertEqual(versions_after, versions_before)
        self.assertEqual(cutover_after, cutover_before)


if __name__ == "__main__":
    unittest.main()
