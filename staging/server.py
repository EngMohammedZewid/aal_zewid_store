"""Start the staging API on an explicit database. Production flags and store.db stay untouched."""

import os

from core.auth import PUBLISHED_PASSWORDS
from staging.guard import StagingDatabaseRefused, staging_database_from_environment


def _require_staging_password(name):
    value = os.environ.get(name, "")
    if len(value) < 12 or value in PUBLISHED_PASSWORDS:
        raise StagingDatabaseRefused(f"{name} must be a staging password of at least 12 characters and must not be a published default.")
    return value


def enable_staging_decimal_flags():
    """Patch flags in this process only. Source defaults stay safe."""
    import api.routers.suppliers as suppliers
    import core.db as db
    import core.decimals as decimals
    import core.phase3_purchasing as phase3
    import core.phase4_sales as phase4
    import core.phase5_operations as phase5

    decimals.FRACTIONAL_POSTING_ENABLED = True
    decimals.WEIGHTED_AVERAGE_COST_ENABLED = True
    phase4.FRACTIONAL_POSTING_ENABLED = True
    phase4.WEIGHTED_AVERAGE_COST_ENABLED = True
    phase4.LEGACY_STOCK_WRITERS_ACTIVE = False
    phase3.WEIGHTED_AVERAGE_COST_ENABLED = True
    phase5.FRACTIONAL_POSTING_ENABLED = True
    phase5.WEIGHTED_AVERAGE_COST_ENABLED = True
    phase5.LEGACY_STOCK_WRITERS_ACTIVE = False
    db.FRACTIONAL_POSTING_ENABLED = True
    db.WEIGHTED_AVERAGE_COST_ENABLED = True
    suppliers.WEIGHTED_AVERAGE_COST_ENABLED = True


def _reset_staging_files(database):
    if os.environ.get("STAGING_RESET") != "1":
        return
    for suffix in ("", "-wal", "-shm", ".backup"):
        candidate = database + suffix
        if os.path.exists(candidate):
            os.remove(candidate)


def main():
    database = staging_database_from_environment()
    os.environ["STORE_DB_PATH"] = database
    _reset_staging_files(database)
    _require_staging_password("STORE_MANAGER_PASSWORD")
    _require_staging_password("STORE_CASHIER_PASSWORD")
    os.environ["STAGING"] = "1"
    if os.environ.get("STAGING_ENABLE_DECIMAL") == "1":
        enable_staging_decimal_flags()
    from staging.bootstrap import bootstrap_from_environment

    bootstrap_from_environment()
    import uvicorn
    from api.app import app

    @app.get("/api/health")
    def staging_health():
        return {"ok": True, "role": "staging"}

    port = int(os.environ.get("STAGING_API_PORT", "8017"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
