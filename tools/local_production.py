"""Single-PC local production runtime.

One loopback process serves the React build and the API on http://localhost.
It does not use Uvicorn reload, and it does not apply schema versions 19-26.
Launching the repository store.db requires STORE_CONFIRM_PRODUCTION_DATABASE
to be that file's absolute path. The setting does not authorize schema
migrations and does not accept any other database.
"""

import json
import logging
import os
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import msvcrt

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOST = "127.0.0.1"
DEFAULT_PORT = 8070


class RuntimeConfigError(RuntimeError):
    """The local runtime refused an incomplete or ambiguous configuration."""


class SecretRedactionFilter(logging.Filter):
    def filter(self, record):
        secret_values = [
            os.environ.get("STORE_MANAGER_PASSWORD") or "",
            os.environ.get("STORE_CASHIER_PASSWORD") or "",
            os.environ.get("STORE_SHUTDOWN_TOKEN") or "",
        ]
        rendered = record.getMessage()
        for secret in secret_values:
            if secret:
                rendered = rendered.replace(secret, "[redacted]")
        record.message = rendered
        record.msg = rendered
        record.args = ()
        return True


def _absolute_existing_file(value, label, suffix=None):
    if not value or not Path(value).is_absolute():
        raise RuntimeConfigError(f"{label} must be an absolute path.")
    path = Path(value).resolve(strict=True)
    if not path.is_file():
        raise RuntimeConfigError(f"{label} must be an existing file.")
    if suffix and path.suffix.lower() != suffix:
        raise RuntimeConfigError(f"{label} must use the {suffix} suffix.")
    return path


def _database_path(value):
    from core.phase1_foundation import is_production_database, migration_target_refused

    path = _absolute_existing_file(value, "STORE_DB_PATH", ".db")
    confirmed = os.environ.get("STORE_CONFIRM_PRODUCTION_DATABASE", "").strip()
    inside_repository = is_production_database(path) or migration_target_refused(path)
    if inside_repository or confirmed:
        if not confirmed or not Path(confirmed).is_absolute():
            raise RuntimeConfigError(
                "STORE_CONFIRM_PRODUCTION_DATABASE must be the absolute path of the database being launched. It does not authorize schema migrations."
            )
        try:
            confirmed_path = Path(confirmed).resolve(strict=True)
        except OSError as exc:
            raise RuntimeConfigError(
                "STORE_CONFIRM_PRODUCTION_DATABASE must name the same existing database."
            ) from exc
        if confirmed_path != path:
            raise RuntimeConfigError(
                "STORE_CONFIRM_PRODUCTION_DATABASE does not match STORE_DB_PATH."
            )
        if inside_repository and not is_production_database(path):
            raise RuntimeConfigError(
                "Only the production store.db can be launched from the repository. Another database stays refused."
            )
    return path


def _frontend_path(value):
    if not value or not Path(value).is_absolute():
        raise RuntimeConfigError("STORE_FRONTEND_DIST must be an absolute path.")
    path = Path(value).resolve(strict=True)
    if not path.is_dir() or not (path / "index.html").is_file():
        raise RuntimeConfigError("STORE_FRONTEND_DIST must contain the production index.html.")
    return path


def _log_path(value):
    if not value or not Path(value).is_absolute():
        raise RuntimeConfigError("STORE_LOG_PATH must be an absolute path.")
    path = Path(value)
    if not path.parent.is_dir():
        raise RuntimeConfigError("STORE_LOG_PATH's directory must already exist.")
    if path.exists() and path.is_dir():
        raise RuntimeConfigError("STORE_LOG_PATH must be a file path.")
    return path


def _port():
    raw = os.environ.get("STORE_PORT", str(DEFAULT_PORT)).strip()
    if not raw.isdigit():
        raise RuntimeConfigError("STORE_PORT must be an integer.")
    port = int(raw)
    if not 1 <= port <= 65535:
        raise RuntimeConfigError("STORE_PORT is outside the valid range.")
    return port


def _require_production_env():
    if os.environ.get("STORE_ENV", "").strip().lower() != "production":
        raise RuntimeConfigError("STORE_ENV must be production.")
    workers = os.environ.get("STORE_WORKERS", "1").strip()
    if workers != "1":
        raise RuntimeConfigError("STORE_WORKERS must be 1.")


def _require_first_passwords(database):
    """The two passwords only create the first accounts, so a database with users does not need them."""
    manager = os.environ.get("STORE_MANAGER_PASSWORD") or ""
    cashier = os.environ.get("STORE_CASHIER_PASSWORD") or ""
    if manager.strip() and cashier.strip():
        return
    try:
        connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        try:
            has_users = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
        finally:
            connection.close()
    except sqlite3.Error:
        has_users = False
    if not has_users:
        raise RuntimeConfigError("STORE_MANAGER_PASSWORD and STORE_CASHIER_PASSWORD must be set.")


def load_config():
    _require_production_env()
    database = _database_path(os.environ.get("STORE_DB_PATH", ""))
    _require_first_passwords(database)
    frontend = _frontend_path(os.environ.get("STORE_FRONTEND_DIST", ""))
    log_path = _log_path(os.environ.get("STORE_LOG_PATH", ""))
    port = _port()
    return {
        "database": database,
        "frontend": frontend,
        "log_path": log_path,
        "port": port,
        "origin": f"http://localhost:{port}",
    }


def _runtime_file(database):
    return Path(str(database) + ".runtime.json")


class RuntimeLock:
    def __init__(self, database):
        self.path = Path(str(database) + ".runtime.lock")
        self.handle = open(self.path, "a+b")
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.handle.close()
            raise RuntimeConfigError("Another local runtime already holds this database.") from exc

    def release(self):
        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            self.handle.close()


def _log_config(log_path):
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {"secrets": {"()": "tools.local_production.SecretRedactionFilter"}},
        "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "filename": str(log_path),
                "encoding": "utf-8",
                "formatter": "plain",
                "filters": ["secrets"],
            }
        },
        "root": {"handlers": ["file"], "level": "INFO"},
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False},
        },
    }


def _apply_process_environment(config, token):
    os.environ["STORE_RUNTIME"] = "local-production"
    os.environ["STORE_ENV"] = "production"
    os.environ["STORE_DB_PATH"] = str(config["database"])
    os.environ["STORE_FRONTEND_DIST"] = str(config["frontend"])
    os.environ["STORE_LOCAL_ORIGIN"] = config["origin"]
    os.environ["STORE_CORS_ORIGINS"] = config["origin"]
    os.environ["STORE_SHUTDOWN_TOKEN"] = token
    os.environ["STORE_WORKERS"] = "1"


def _write_runtime_file(config, token):
    payload = {
        "pid": os.getpid(),
        "origin": config["origin"],
        "database": str(config["database"]),
        "token": token,
    }
    _runtime_file(config["database"]).write_text(json.dumps(payload), encoding="utf-8")


def _remove_runtime_file(database):
    path = _runtime_file(database)
    if path.exists():
        path.unlink()


def _announce_when_ready(origin):
    """Open the browser only after health and the production index both respond."""
    health_url = origin + "/api/health"
    for _ in range(300):
        try:
            with urllib.request.urlopen(health_url, timeout=0.5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if response.status != 200 or payload.get("database") != "ok" or payload.get("frontend") is not True:
                time.sleep(0.2)
                continue
            with urllib.request.urlopen(origin + "/", timeout=0.5) as page:
                page_body = page.read()
            if page.status == 200 and b'id="root"' in page_body:
                print(f"Local runtime ready at {origin}", flush=True)
                if os.environ.get("STORE_OPEN_BROWSER") == "1":
                    webbrowser.open(origin)
                return
        except (OSError, urllib.error.URLError, json.JSONDecodeError, UnicodeError):
            time.sleep(0.2)


def _serve(config):
    import threading

    import uvicorn
    from api.app import create_app, set_shutdown_callback

    application = create_app()
    server = uvicorn.Server(
        uvicorn.Config(
            application,
            host=HOST,
            port=config["port"],
            workers=1,
            reload=False,
            log_config=_log_config(config["log_path"]),
        )
    )
    set_shutdown_callback(lambda: setattr(server, "should_exit", True))
    threading.Thread(target=_announce_when_ready, args=(config["origin"],), daemon=True).start()
    server.run()


def start():
    config = load_config()
    token = secrets.token_urlsafe(32)
    _apply_process_environment(config, token)
    lock = RuntimeLock(config["database"])
    try:
        _write_runtime_file(config, token)
        _serve(config)
    finally:
        _remove_runtime_file(config["database"])
        lock.release()


def _read_runtime_file():
    database = _database_path(os.environ.get("STORE_DB_PATH", ""))
    path = _runtime_file(database)
    if not path.is_file():
        raise RuntimeConfigError("The local runtime is not running for this database.")
    return json.loads(path.read_text(encoding="utf-8"))


def _open_local(origin, path, headers=None, **options):
    """Call the running store directly: no system proxy, and no wait for "localhost" to be tried as ::1."""
    host = origin.split("://", 1)[1]
    request = urllib.request.Request(
        f"http://{HOST}:{host.rsplit(':', 1)[1]}{path}", headers={**(headers or {}), "Host": host}, **options
    )
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=15)


def stop():
    payload = _read_runtime_file()
    try:
        with _open_local(
            payload["origin"],
            "/api/runtime/shutdown",
            headers={"Content-Type": "application/json", "X-Store-Shutdown": payload["token"]},
            data=b"{}",
            method="POST",
        ) as response:
            if response.status != 200:
                raise RuntimeConfigError("The runtime did not accept shutdown.")
    except urllib.error.HTTPError as exc:
        raise RuntimeConfigError("The runtime refused shutdown.") from exc
    except OSError as exc:
        raise RuntimeConfigError("The runtime did not answer the shutdown request.") from exc
    print("Shutdown requested.", flush=True)


def status():
    payload = _read_runtime_file()
    try:
        with _open_local(payload["origin"], "/api/health") as response:
            body = response.read().decode("utf-8")
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeConfigError("The runtime did not answer the health check.") from exc
    print(body, flush=True)


def main(argv=None):
    command = (argv or sys.argv[1:len(sys.argv)] or [""])[0]
    try:
        if command == "start":
            start()
        elif command == "stop":
            stop()
        elif command == "status":
            status()
        else:
            raise RuntimeConfigError("Use start, stop, or status.")
    except RuntimeConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
