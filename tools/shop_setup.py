"""Database steps used by the shop install and update scripts.

prepare DB [--from SOURCE]   create the shop database, or copy an existing one
backup DB TARGET             take a checked copy

An existing shop database is never replaced.
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.auth import AccountProvisioningError, seed_default_users, validate_bootstrap_passwords  # noqa: E402
from core.backup import copy_database  # noqa: E402
from core.db import init_db  # noqa: E402


def _counts(database):
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    try:
        return tuple(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("users", "products", "sales"))
    finally:
        connection.close()


def prepare(database, source=None):
    if database.exists():
        users, products, sales = _counts(database)
        return f"Kept the existing shop database: {products} products, {sales} sales."
    database.parent.mkdir(parents=True, exist_ok=True)
    if source is not None:
        if not source.is_file():
            raise ValueError(f"Database not found: {source}")
        users, products, sales = _counts(source)
        if users == 0:
            raise ValueError("The source database has no user accounts.")
        copy_database(source, database)
        return f"Copied the database: {products} products, {sales} sales, {users} users."
    os.environ["STORE_ENV"] = "production"
    validate_bootstrap_passwords()
    init_db(str(database), seed_sample_data=False)
    seed_default_users(str(database))
    return "Created an empty shop database with the users manager and cashier."


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_command = commands.add_parser("prepare")
    prepare_command.add_argument("database", type=Path)
    prepare_command.add_argument("--from", dest="source", type=Path)
    backup_command = commands.add_parser("backup")
    backup_command.add_argument("database", type=Path)
    backup_command.add_argument("target", type=Path)
    options = parser.parse_args(argv)
    database = options.database.resolve()
    try:
        if options.command == "prepare":
            print(prepare(database, options.source.resolve() if options.source else None))
        else:
            print(f"Backup saved: {copy_database(database, options.target.resolve())}")
    except (ValueError, OSError, sqlite3.Error, AccountProvisioningError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
