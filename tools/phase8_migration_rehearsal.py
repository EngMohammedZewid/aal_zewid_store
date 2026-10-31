"""Rehearse migrations 19-26 on a byte copy. The live store.db file is not opened.

A consistent copy requires the source to have no WAL, shared-memory, or rollback
journal beside it. Integrity is checked on the copy. The copy is then backed up
and migrated outside the repository. Renaming store.db is not a migration path.
"""

import hashlib
import sqlite3
import tempfile
from pathlib import Path

from core.decimals import FRACTIONAL_POSTING_ENABLED, WEIGHTED_AVERAGE_COST_ENABLED
from core.phase1_foundation import migration_target_refused, production_database_path
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE, decimal_cutover_enabled
from core.phase8_configuration import PHASE8_VERSION

REQUIRED_VERSIONS = (19, 20, 21, 22, 23, 24, 25, PHASE8_VERSION)


def rehearse_migration(source_path, work_dir):
    source = Path(source_path).expanduser().resolve()
    work = Path(work_dir).expanduser().resolve()
    report = {
        "source": str(source),
        "source_opened_with_sqlite": False,
        "renamed_in_place": False,
        "ok": False,
        "preflight": {},
        "post": {},
        "flags": {
            "fractional_posting": FRACTIONAL_POSTING_ENABLED,
            "weighted_average": WEIGHTED_AVERAGE_COST_ENABLED,
            "legacy_stock_writers": LEGACY_STOCK_WRITERS_ACTIVE,
            "decimal_cutover_enabled": decimal_cutover_enabled(),
        },
    }
    if not source.is_file():
        report["error"] = "Source database file is missing."
        return report
    sidecars = [f"{source.name}{suffix}" for suffix in ("-wal", "-shm", "-journal") if Path(str(source) + suffix).exists()]
    report["preflight"]["sidecars"] = sidecars
    if sidecars:
        report["error"] = "Source has SQLite sidecar files, so a byte copy would not be a consistent snapshot."
        return report
    work.mkdir(parents=True, exist_ok=True)
    copy_path = work / "rehearsal.db"
    restore_path = work / "rehearsal-restore.db"
    if migration_target_refused(copy_path) or migration_target_refused(restore_path):
        report["error"] = "Rehearsal files must stay outside the repository."
        return report
    before_hash = _sha256(source)
    report["preflight"]["source_sha256"] = before_hash
    copy_path.write_bytes(source.read_bytes())
    if _sha256(source) != before_hash:
        report["error"] = "Source bytes changed while the copy was taken."
        return report
    copy_check = _integrity(copy_path)
    report["preflight"]["copy_integrity"] = copy_check
    if copy_check != "ok":
        report["error"] = "The copied database failed integrity_check."
        return report
    _backup(copy_path, restore_path)
    restore_check = _integrity(restore_path)
    report["preflight"]["restore_integrity"] = restore_check
    if restore_check != "ok":
        report["error"] = "The restored backup failed integrity_check."
        return report
    preflight = _snapshot(copy_path)
    report["preflight"]["snapshot"] = _public_snapshot(preflight)
    from core.db import init_db

    init_db(copy_path, seed_sample_data=False)
    init_db(copy_path, seed_sample_data=False)
    post = _snapshot(copy_path)
    report["post"]["snapshot"] = _public_snapshot(post)
    report["post"]["versions"] = post["versions"]
    missing = [version for version in REQUIRED_VERSIONS if version not in post["versions"]]
    same_products = preflight["products"] == post["products"]
    same_sales = preflight["sales"] == post["sales"]
    same_items = preflight["sale_items"] == post["sale_items"]
    same_categories = preflight["categories"] == post["categories"]
    version_once = all(post["version_counts"].get(version) == 1 for version in REQUIRED_VERSIONS)
    decimal_untouched = post["decimal_rows"] == 0 and post["average_rows"] == 0
    legacy_state = post["cutover_state"] in (None, "LEGACY_ACTIVE")
    if preflight["cutover_state"] is not None:
        legacy_state = post["cutover_state"] == preflight["cutover_state"]
    config_empty = post["configuration_rows"] == 0 and post["opening_rows"] == preflight["opening_rows"]
    source_unchanged = _sha256(source) == before_hash
    report["post"]["checks"] = {
        "products_preserved": same_products,
        "sales_preserved": same_sales,
        "sale_items_preserved": same_items,
        "categories_preserved": same_categories,
        "versions_present_once": version_once,
        "decimal_stock_unchanged": decimal_untouched,
        "cutover_not_activated": legacy_state,
        "no_configuration_or_opening_rows_added": config_empty,
        "source_hash_unchanged": source_unchanged,
        "flags_still_off": not any(
            (
                FRACTIONAL_POSTING_ENABLED,
                WEIGHTED_AVERAGE_COST_ENABLED,
                decimal_cutover_enabled(),
            )
        ) and LEGACY_STOCK_WRITERS_ACTIVE,
    }
    report["ok"] = all(report["post"]["checks"].values()) and not missing
    report["post"]["missing_versions"] = missing
    if not report["ok"]:
        report["error"] = "Post-migration verification failed."
    report["post"]["source_sha256"] = _sha256(source)
    return report


def render_report(report):
    preflight = report.get("preflight", {})
    post = report.get("post", {})
    checks = post.get("checks", {})
    lines = [
        "# Phase 8 migration rehearsal",
        "",
        f"Result: {'passed' if report.get('ok') else 'failed'}.",
        "",
        "The live database was copied by reading its bytes. It was not opened with SQLite, and it was not renamed.",
        "",
        "## Preflight",
        "",
        f"- Source: `{report.get('source')}`",
        f"- Source SHA-256 before copy: `{preflight.get('source_sha256', '')}`",
        f"- Sidecars: {preflight.get('sidecars', []) or 'none'}",
        f"- Copy integrity_check: {preflight.get('copy_integrity', 'not run')}",
        f"- Restore integrity_check: {preflight.get('restore_integrity', 'not run')}",
    ]
    snapshot = preflight.get("snapshot") or {}
    if snapshot:
        lines.extend(
            [
                f"- Products: {snapshot.get('products')}",
                f"- Sales: {snapshot.get('sales')}",
                f"- Sale lines: {snapshot.get('sale_items')}",
                f"- Schema versions before migration: {snapshot.get('versions')}",
            ]
        )
    lines.extend(["", "## After migrations 19 through 26", ""])
    post_snapshot = post.get("snapshot") or {}
    if post_snapshot:
        lines.extend(
            [
                f"- Products: {post_snapshot.get('products')}",
                f"- Sales: {post_snapshot.get('sales')}",
                f"- Sale lines: {post_snapshot.get('sale_items')}",
                f"- Schema versions: {post.get('versions')}",
                f"- Cutover state: {post_snapshot.get('cutover_state')}",
                f"- Missing versions: {post.get('missing_versions') or 'none'}",
            ]
        )
    if checks:
        lines.append("")
        lines.append("## Checks")
        lines.append("")
        for name, passed in checks.items():
            lines.append(f"- {name}: {'pass' if passed else 'fail'}")
    flags = report.get("flags") or {}
    lines.extend(
        [
            "",
            "## Flags",
            "",
            f"- Fractional posting: {flags.get('fractional_posting')}",
            f"- Weighted average: {flags.get('weighted_average')}",
            f"- Legacy stock writers: {flags.get('legacy_stock_writers')}",
            f"- Decimal cutover enabled: {flags.get('decimal_cutover_enabled')}",
            "",
            f"Source SHA-256 after rehearsal: `{post.get('source_sha256', preflight.get('source_sha256', ''))}`",
        ]
    )
    if report.get("error"):
        lines.extend(["", f"Error: {report['error']}"])
    lines.append("")
    return "\n".join(lines)


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _readonly_uri(path):
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _integrity(path):
    connection = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return row[0] if row else "missing"
    finally:
        connection.close()


def _backup(source, destination):
    origin = sqlite3.connect(source)
    copy = sqlite3.connect(destination)
    try:
        origin.backup(copy)
    finally:
        copy.close()
        origin.close()


def _snapshot(path):
    connection = sqlite3.connect(_readonly_uri(path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        versions = []
        version_counts = {}
        if _table(connection, "schema_migrations"):
            versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
            version_counts = {version: versions.count(version) for version in versions}
        products = []
        if _table(connection, "products"):
            products = [tuple(row) for row in connection.execute(
                "SELECT id, sku, category_id, cost_price, selling_price, stock_quantity FROM products ORDER BY id"
            )]
        categories = []
        if _table(connection, "categories"):
            categories = [tuple(row) for row in connection.execute("SELECT id, name FROM categories ORDER BY id")]
        sales = []
        if _table(connection, "sales"):
            sales = [tuple(row) for row in connection.execute(
                "SELECT id, total_amount, discount, tax_amount FROM sales ORDER BY id"
            )]
        sale_items = []
        if _table(connection, "sale_items"):
            sale_items = [tuple(row) for row in connection.execute(
                "SELECT id, sale_id, product_id, quantity, unit_price, subtotal FROM sale_items ORDER BY id"
            )]
        decimal_rows = 0
        average_rows = 0
        if _column(connection, "products", "stock_quantity_decimal"):
            decimal_rows = connection.execute(
                "SELECT COUNT(*) FROM products WHERE stock_quantity_decimal IS NOT NULL AND stock_quantity_decimal != ''"
            ).fetchone()[0]
        if _column(connection, "products", "average_cost"):
            average_rows = connection.execute(
                "SELECT COUNT(*) FROM products WHERE average_cost IS NOT NULL AND average_cost != ''"
            ).fetchone()[0]
        cutover_state = None
        if _table(connection, "cutover_control"):
            row = connection.execute("SELECT state FROM cutover_control WHERE id=1").fetchone()
            cutover_state = row[0] if row else None
        opening_rows = 0
        if _table(connection, "opening_balances"):
            opening_rows = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
        configuration_rows = 0
        if _table(connection, "inventory_configuration_revisions"):
            configuration_rows = connection.execute("SELECT COUNT(*) FROM inventory_configuration_revisions").fetchone()[0]
        return {
            "versions": versions,
            "version_counts": version_counts,
            "products": products,
            "categories": categories,
            "sales": sales,
            "sale_items": sale_items,
            "decimal_rows": decimal_rows,
            "average_rows": average_rows,
            "cutover_state": cutover_state,
            "opening_rows": opening_rows,
            "configuration_rows": configuration_rows,
        }
    finally:
        connection.close()


def _public_snapshot(snapshot):
    return {
        "products": len(snapshot["products"]),
        "categories": len(snapshot["categories"]),
        "sales": len(snapshot["sales"]),
        "sale_items": len(snapshot["sale_items"]),
        "versions": snapshot["versions"],
        "cutover_state": snapshot["cutover_state"],
        "decimal_rows": snapshot["decimal_rows"],
        "average_rows": snapshot["average_rows"],
        "opening_rows": snapshot["opening_rows"],
        "configuration_rows": snapshot["configuration_rows"],
    }


def _table(connection, name):
    row = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _column(connection, table_name, column_name):
    if not _table(connection, table_name):
        return False
    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(row[1] == column_name for row in rows)


def main():
    source = production_database_path()
    report_path = Path(__file__).resolve().parents[1] / "exports" / "phase8" / "Migration_Rehearsal_Report.md"
    work = Path(tempfile.mkdtemp(prefix="phase8-rehearsal-"))
    try:
        report = rehearse_migration(source, work)
    finally:
        import shutil

        shutil.rmtree(work, ignore_errors=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_report(report), encoding="utf-8")
    print(report_path)
    print("ok" if report["ok"] else report.get("error"))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
