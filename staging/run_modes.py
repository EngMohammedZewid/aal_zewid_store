"""Run the four operating-mode browser checks against temporary databases."""

import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
PASSWORD = "staging-manager-pass"
CASHIER_PASSWORD = "staging-cashier-pass"
MODES = (
    ("legacy", "legacy", "0", "المخزون الصحيح هو المرجع"),
    ("frozen", "frozen", "1", "المخزون مجمّد"),
    ("decimal", "decimal", "1", "الترحيل العشري يعمل"),
    ("incompatible", "existing", "0", "غير متوافقة"),
)


def _wait(url, timeout):
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except Exception as exc:
            last_error = exc
            time.sleep(0.4)
    raise RuntimeError(f"Timed out waiting for {url}: {last_error}")


def _kill(process):
    if process.poll() is None:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _prepare_incompatible(database):
    os.environ["STORE_DB_PATH"] = str(database)
    for suffix in ("", "-wal", "-shm", ".backup"):
        candidate = Path(str(database) + suffix)
        if candidate.exists():
            candidate.unlink()
    from staging.server import enable_staging_decimal_flags
    from staging.bootstrap import prepare_staging_database

    enable_staging_decimal_flags()
    prepare_staging_database(str(database), "decimal")


def _run_mode(name, bootstrap, flags, banner):
    directory = Path(tempfile.gettempdir()) / "phase6b-modes" / name
    directory.mkdir(parents=True, exist_ok=True)
    database = directory / "staging.db"
    os.environ["STORE_MANAGER_PASSWORD"] = PASSWORD
    os.environ["STORE_CASHIER_PASSWORD"] = CASHIER_PASSWORD
    if name == "incompatible":
        _prepare_incompatible(database)
    env = os.environ.copy()
    env.update({
        "STORE_DB_PATH": str(database.resolve()),
        "STORE_MANAGER_PASSWORD": PASSWORD,
        "STORE_CASHIER_PASSWORD": CASHIER_PASSWORD,
        "STAGING_API_PORT": "8017",
        "STAGING_ENABLE_DECIMAL": flags,
        "STAGING_BOOTSTRAP": bootstrap,
        "STAGING_RESET": "0" if name == "incompatible" else "1",
        "STORE_CORS_ORIGINS": "http://127.0.0.1:5175,http://localhost:5175",
        "PYTHONIOENCODING": "utf-8",
    })
    api = subprocess.Popen([sys.executable, "-m", "staging.server"], cwd=ROOT, env=env)
    web_env = os.environ.copy()
    web_env["STORE_API_ORIGIN"] = "http://127.0.0.1:8017"
    web = subprocess.Popen("npm run dev -- --host 127.0.0.1 --port 5175 --strictPort", cwd=FRONTEND, env=web_env, shell=True)
    try:
        _wait("http://127.0.0.1:8017/api/health", 60)
        _wait("http://127.0.0.1:5175", 60)
        browser_env = os.environ.copy()
        browser_env.update({
            "STAGING_EXTERNAL": "1",
            "STAGING_MODE_BANNER": banner,
            "STAGING_WEB_ORIGIN": "http://127.0.0.1:5175",
            "STORE_MANAGER_PASSWORD": PASSWORD,
        })
        completed = subprocess.run("npx playwright test", cwd=FRONTEND, env=browser_env, shell=True)
        return completed.returncode
    finally:
        _kill(web)
        _kill(api)


def main():
    results = []
    for name, bootstrap, flags, banner in MODES:
        code = _run_mode(name, bootstrap, flags, banner)
        results.append((name, code))
        if code != 0:
            break
    for name, code in results:
        print(f"{name}: {'passed' if code == 0 else 'failed'}")
    return 0 if results and all(code == 0 for _, code in results) and len(results) == len(MODES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
