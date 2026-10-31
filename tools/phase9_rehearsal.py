"""Rehearse schema versions 19-26 on a byte copy of the live database.

The live store.db file is never opened with SQLite. The copy and its backup
stay outside the repository.
"""

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.auth import create_user
from core.db import add_supplier, create_purchase_order, get_generic_customer_id, open_pos_session, record_sale
from core.decimals import FRACTIONAL_POSTING_ENABLED, WEIGHTED_AVERAGE_COST_ENABLED
from core.phase4_sales import LEGACY_STOCK_WRITERS_ACTIVE, decimal_cutover_enabled, post_fractional_sale
from core.phase8_configuration import save_configuration_draft
from core.phase9_schema_deployment import AUTHORIZATION_PHRASE, SCHEMA_VERSIONS, deploy_authorized_schema

SOURCE = ROOT / "store.db"
WORK = Path.home() / "AppData" / "Local" / "Temp" / "phase9a-schema-rehearsal"
COPY = WORK / "store-copy.db"
BACKUP = WORK / "store-copy-backup.db"
RESTORED = WORK / "restored-from-backup.db"
REPORT = ROOT / "exports" / "phase9a" / "Migration_Rehearsal_Report.md"
MANIFEST = WORK / "browser-manifest.json"
REHEARSAL_MANAGER = "phase9mgr"
REHEARSAL_CASHIER = "phase9cash"
REHEARSAL_MANAGER_PASSWORD = "phase9-verify-manager"
REHEARSAL_CASHIER_PASSWORD = "phase9-verify-cashier"


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sidecars(path):
    return [suffix for suffix in ("-wal", "-shm", "-journal") if Path(str(path) + suffix).exists()]


def _readonly(path):
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _integrity(path):
    connection = sqlite3.connect(_readonly(path), uri=True)
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        connection.close()


def _quiesce(path):
    """Close verification connections' WAL sidecars without changing business rows."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            sidecar.unlink()


def _snapshot(path):
    connection = sqlite3.connect(_readonly(path), uri=True)
    try:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
        products = connection.execute("SELECT COUNT(*), SUM(stock_quantity) FROM products").fetchone()
        invoices = connection.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
        lines = connection.execute("SELECT COUNT(*), SUM(unit_price) FROM sale_items").fetchone()
        categories = connection.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        users = connection.execute("SELECT id, username, password_hash, role FROM users ORDER BY id").fetchall()
        returns = connection.execute("SELECT COUNT(*) FROM sale_returns").fetchone()[0]
        return {
            "versions": versions,
            "product_count": products[0],
            "stock_sum": products[1],
            "invoice_count": invoices,
            "line_count": lines[0],
            "line_price_sum": lines[1],
            "category_count": categories,
            "users": [tuple(row) for row in users],
            "return_count": returns,
        }
    finally:
        connection.close()


def rehearse():
    if _sidecars(SOURCE):
        raise SystemExit(f"Live database has sidecar files {_sidecars(SOURCE)}. Rehearsal stopped before copying.")
    before_hash = _sha256(SOURCE)
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    shutil.copy2(SOURCE, COPY)
    if _sha256(SOURCE) != before_hash:
        raise SystemExit("The live database changed while it was being copied.")
    copy_integrity = _integrity(COPY)
    source_connection = sqlite3.connect(_readonly(COPY), uri=True)
    try:
        with sqlite3.connect(BACKUP) as backup_connection:
            source_connection.backup(backup_connection)
    finally:
        source_connection.close()
    backup_integrity = _integrity(BACKUP)
    before = _snapshot(COPY)
    _quiesce(COPY)
    _quiesce(BACKUP)
    report = deploy_authorized_schema(COPY, BACKUP, AUTHORIZATION_PHRASE, maintenance_window=True)
    after_integrity = _integrity(COPY)
    after = _snapshot(COPY)
    shutil.copy2(BACKUP, RESTORED)
    restored_integrity = _integrity(RESTORED)
    restored = _snapshot(RESTORED)
    workflow = _legacy_workflow(COPY)
    after_hash = _sha256(SOURCE)
    flags = {
        "FRACTIONAL_POSTING_ENABLED": FRACTIONAL_POSTING_ENABLED,
        "WEIGHTED_AVERAGE_COST_ENABLED": WEIGHTED_AVERAGE_COST_ENABLED,
        "LEGACY_STOCK_WRITERS_ACTIVE": LEGACY_STOCK_WRITERS_ACTIVE,
        "decimal_cutover_enabled": decimal_cutover_enabled(),
    }
    text = _render(before_hash, after_hash, copy_integrity, backup_integrity, after_integrity, restored_integrity, before, after, restored, report, workflow, flags)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text, encoding="utf-8")
    MANIFEST.write_text(
        json.dumps(
            {
                "database": str(COPY),
                "manager": REHEARSAL_MANAGER,
                "manager_password": REHEARSAL_MANAGER_PASSWORD,
                "cashier": REHEARSAL_CASHIER,
                "cashier_password": REHEARSAL_CASHIER_PASSWORD,
                "sku": workflow["sku"],
                "product_id": workflow["product_id"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(text)
    return {
        "source_hash_unchanged": before_hash == after_hash,
        "copy_integrity": copy_integrity,
        "backup_integrity": backup_integrity,
        "after_integrity": after_integrity,
        "restored_integrity": restored_integrity,
        "restored_matches_before": restored == before,
        "preservation": _preserved(before, after),
        "versions": report["versions_after"],
        "workflow": workflow,
        "flags": flags,
    }


def _preserved(before, after):
    return (
        before["product_count"] == after["product_count"]
        and before["invoice_count"] == after["invoice_count"]
        and before["line_count"] == after["line_count"]
        and before["line_price_sum"] == after["line_price_sum"]
        and before["category_count"] == after["category_count"]
        and before["users"] == after["users"]
        and before["return_count"] == after["return_count"]
        and all(version in after["versions"] for version in SCHEMA_VERSIONS)
    )


def _legacy_workflow(path):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        product = connection.execute(
            """
            SELECT p.id, p.sku, p.stock_quantity, p.cost_price, p.selling_price, p.average_cost,
                   p.stock_quantity_decimal, pu.id AS product_unit_id, pu.unit_id
            FROM products p
            JOIN product_units pu ON pu.product_id = p.id
            WHERE p.stock_quantity > 0
            ORDER BY p.id
            LIMIT 1
            """
        ).fetchone()
        state = connection.execute("SELECT state FROM cutover_control WHERE id=1").fetchone()["state"]
        openings_before = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
        configuration_before = connection.execute("SELECT COUNT(*) FROM inventory_configuration_revisions").fetchone()[0]
    finally:
        connection.close()
    if product is None:
        return {"sale": False, "reason": "no stocked product with a unit"}
    stock_before = product["stock_quantity"]
    cost_before = product["cost_price"]
    average_before = product["average_cost"]
    decimal_before = product["stock_quantity_decimal"]
    customer_id = get_generic_customer_id(path)
    opened, session_id = open_pos_session(0, "phase9 rehearsal", db_path=path)
    price = product["selling_price"]
    posted, sale_result = record_sale(
        customer_id,
        [{"product_id": product["id"], "product_unit_id": product["product_unit_id"], "quantity": 1, "unit_price": price, "subtotal": price}],
        price,
        0,
        0,
        "كاش",
        session_id=session_id if opened else None,
        db_path=path,
    )
    supplier_ok, supplier_message = add_supplier("مورّد تجربة 9", "", "", "", "", db_path=path)
    connection = sqlite3.connect(path)
    try:
        supplier_id = connection.execute("SELECT id FROM suppliers ORDER BY id DESC LIMIT 1").fetchone()[0]
    finally:
        connection.close()
    purchase_ok, purchase_message = create_purchase_order(supplier_id, [(product["id"], 1, cost_before)], cost_before, db_path=path)
    draft_ok, draft_message = save_configuration_draft(
        product["id"],
        "phase9-rehearsal",
        path,
        base_unit_id=product["unit_id"],
        physical_count_quantity=None,
        opening_cost=None,
        lines=[{
            "product_unit_id": product["product_unit_id"],
            "conversion_factor": "1.0000",
            "selling_price": f"{price:.2f}",
            "is_purchase_unit": True,
            "conversion_confirmed": True,
        }],
    )
    decimal_posted, decimal_message = post_fractional_sale([], 0, "كاش", "phase9-decimal", path, session_id=session_id if opened else None)
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(
            "SELECT stock_quantity, cost_price, average_cost, stock_quantity_decimal FROM products WHERE id=?",
            (product["id"],),
        ).fetchone()
        openings_after = connection.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
        historical = connection.execute(
            "SELECT COUNT(*) FROM sale_items WHERE sale_id NOT IN (SELECT MAX(id) FROM sales)"
        ).fetchone()[0]
    finally:
        connection.close()
    manager_ok, _manager_id = create_user(REHEARSAL_MANAGER, REHEARSAL_MANAGER_PASSWORD, "manager", path)
    cashier_ok, _cashier_id = create_user(REHEARSAL_CASHIER, REHEARSAL_CASHIER_PASSWORD, "cashier", path)
    return {
        "sku": product["sku"],
        "product_id": product["id"],
        "cutover_state": state,
        "sale": posted,
        "sale_result": sale_result,
        "session_opened": opened,
        "supplier": supplier_ok,
        "supplier_message": supplier_message,
        "purchase": purchase_ok,
        "purchase_message": purchase_message,
        "draft": draft_ok,
        "draft_message": draft_message,
        "decimal_posted": decimal_posted,
        "decimal_message": decimal_message,
        "stock_before": stock_before,
        "stock_after": row[0],
        "cost_before": cost_before,
        "cost_after": row[1],
        "average_before": average_before,
        "average_after": row[2],
        "decimal_before": decimal_before,
        "decimal_after": row[3],
        "openings_before": openings_before,
        "openings_after": openings_after,
        "configuration_rows_before_workflow": configuration_before,
        "historical_lines_excluding_new_sale": historical,
        "manager_created": manager_ok,
        "cashier_created": cashier_ok,
    }


def _render(before_hash, after_hash, copy_integrity, backup_integrity, after_integrity, restored_integrity, before, after, restored, report, workflow, flags):
    return "\n".join([
        "# Phase 9A migration rehearsal",
        "",
        f"- Live file hash before: `{before_hash}`",
        f"- Live file hash after: `{after_hash}`",
        f"- Live file unchanged: {before_hash == after_hash}",
        f"- Copy integrity before migration: {copy_integrity}",
        f"- Backup integrity: {backup_integrity}",
        f"- Copy integrity after migration: {after_integrity}",
        f"- Restored backup integrity: {restored_integrity}",
        f"- Restored snapshot matches pre-migration snapshot: {restored == before}",
        f"- Product count: {before['product_count']} -> {after['product_count']}",
        f"- Integer stock sum before workflow: {before['stock_sum']} -> {after['stock_sum']}",
        f"- Invoices: {before['invoice_count']} -> {after['invoice_count']}",
        f"- Invoice lines and price sum: {before['line_count']} / {before['line_price_sum']} -> {after['line_count']} / {after['line_price_sum']}",
        f"- Categories: {before['category_count']} -> {after['category_count']}",
        f"- Returns: {before['return_count']} -> {after['return_count']}",
        f"- Existing users preserved: {before['users'] == after['users']}",
        f"- Versions before: {before['versions']}",
        f"- Versions after: {report['versions_after']}",
        f"- Applied: {report['applied_versions']}",
        f"- Cutover during workflow: {workflow.get('cutover_state')}",
        f"- Legacy sale posted: {workflow.get('sale')} ({workflow.get('sale_result')})",
        f"- Purchase order created: {workflow.get('purchase')} ({workflow.get('purchase_message')})",
        f"- Configuration draft saved: {workflow.get('draft')} ({workflow.get('draft_message')})",
        f"- Stock moved only by the legacy sale: {workflow.get('stock_before')} -> {workflow.get('stock_after')}",
        f"- Cost unchanged: {workflow.get('cost_before')} -> {workflow.get('cost_after')}",
        f"- Average cost unchanged: {workflow.get('average_before')} -> {workflow.get('average_after')}",
        f"- Decimal quantity unchanged: {workflow.get('decimal_before')} -> {workflow.get('decimal_after')}",
        f"- Opening rows: {workflow.get('openings_before')} -> {workflow.get('openings_after')}",
        f"- Decimal sale refused: {workflow.get('decimal_posted') is False} ({workflow.get('decimal_message')})",
        f"- Flags: {flags}",
        f"- Rehearsal users created on the copy: manager={workflow.get('manager_created')} cashier={workflow.get('cashier_created')}",
        "",
    ])


if __name__ == "__main__":
    rehearse()
