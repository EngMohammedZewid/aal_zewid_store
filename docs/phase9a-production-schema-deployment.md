# Phase 9A — Production schema deployment runbook

This runbook covers a schema-only deployment of versions 19 through 26. It does not enable decimal inventory, post opening balances, or change the cutover state from `LEGACY_ACTIVE`.

The application startup path still refuses these migrations on `store.db` and on any other `.db` file inside the repository. The only command that may change the production file is `tools/phase9_schema_deployment.py`.

## What the migration changes

Versions 19–26 add nullable columns, empty tables, indexes, the `LEGACY_ACTIVE` cutover row, the `LEGACY` inventory-origin label, an optional category code, and the inventory-configuration tables. Existing product rows, integer stock, costs, selling prices, invoices, returns, categories, users, and sessions stay as they are. New decimal stock and average-cost values stay null. No opening-balance row is inserted.

`apply_phase5` sets `inventory_origin` to `LEGACY` only where that column is null. That label is not a stock or cost change.

## Pre-deployment checklist

1. Confirm the running code is the release that contains `core/phase9_schema_deployment.py` and that `core/decimals.py` still has `FRACTIONAL_POSTING_ENABLED = False` and `WEIGHTED_AVERAGE_COST_ENABLED = False`.
2. Confirm `core/phase4_sales.py` still has `LEGACY_STOCK_WRITERS_ACTIVE = True`.
3. Confirm `api/app.py` does not import `deploy_authorized_schema`. Starting the new application does not migrate `store.db`.
4. Record the current schema versions with a read-only query after the application is stopped. The expected pre-migration set on the current store is `1, 4, 5, 6, 7, 13, 14, 15, 16, 17, 18`.
5. Confirm no `store.db-wal`, `store.db-shm`, or `store.db-journal` file exists. If one exists, the application is still using the database. Do not delete a sidecar while the application is running.
6. Decide the maintenance window. Sales and purchasing stop until validation finishes. The command refuses to run unless `--maintenance-window` is present.
7. Prepare production startup settings for the new process: `STORE_ENV=production`, unique `STORE_MANAGER_PASSWORD` and `STORE_CASHIER_PASSWORD` of at least 12 characters (used only when the users table is empty), `STORE_CORS_ORIGINS` set to the real HTTPS origin, and cookies left secure. `STORE_COOKIE_SECURE=0` is rejected in production. Existing user rows are not rewritten.
8. Do not rename `store.db` inside the repository to get around the guards. A renamed repository database is refused.

## Maintenance and backup

1. Stop the API process and any desktop client that opens `store.db`.
2. Confirm the three sidecar files are absent.
3. Copy `store.db` to a path outside the repository. Keep that file. The deployment command will not accept the target as its own backup.
4. Check the backup before migrating:

```powershell
python -c "import sqlite3, pathlib; p=pathlib.Path(r'BACKUP_PATH'); c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro', uri=True); print(c.execute('PRAGMA integrity_check').fetchone()[0]); c.close()"
```

5. Record SHA-256 of both the live file and the backup. They must match at this moment. Also record product count, invoice count, and the schema version list from the backup.
6. The automatic `*_backup_YYYYMMDD_HHMMSS.db` copy made by `init_db` is not the verified backup. The operator-supplied file is the one the command checks.

## Migration execution

Run this only after the checklist above. There is no default database path.

```powershell
python tools/phase9_schema_deployment.py --database "D:\path\to\store.db" --backup "D:\path\to\store-backup.db" --authorize "AUTHORIZE-PRODUCTION-SCHEMA-19-26" --maintenance-window
```

The command refuses when the phrase is wrong, the maintenance flag is missing, a sidecar is present, the backup is unreadable, or the backup's products, prices, invoices, categories, users, or sessions differ from the target. It then applies only versions from 19–26 that are missing, checks integrity, and rolls back if stock, cost, selling price, invoice lines, or accounts would change.

A second run against the same pre-migration backup applies nothing when 19–26 are already present. The backup's business rows must still match.

The command records the before-and-after version lists in its JSON output and writes the verified backup path onto the `cutover_control` row. It does not change `state` away from `LEGACY_ACTIVE`.

## Post-migration validation

1. Integrity check returns `ok`.
2. Schema versions include 19, 20, 21, 22, 23, 24, 25, and 26 once each, plus the original versions.
3. `cutover_control.state` is `LEGACY_ACTIVE`.
4. Product count, category count, invoice count, return count, and user ids match the backup.
5. `stock_quantity`, `cost_price`, and `selling_price` match the backup. `stock_quantity_decimal` and `average_cost` are null.
6. `opening_balances` has no new rows.
7. A manager can open Inventory Configuration, see every existing product, save a draft with a blank physical count and a blank opening cost, and approve it. Approval does not insert an opening balance.
8. A cashier receives no configuration navigation entry and receives 403 on `/api/inventory-configuration`.
9. A normal integer sale and a purchase order still succeed. A decimal sale, receipt, return, or adjustment is refused while the posting flags stay off.
10. Historical `sale_items.unit_price` values are unchanged. A selling-price edit on the configuration screen updates the current catalog price only.

## Application rollback compatibility

Old application code cannot safely use the migrated file. Version 24 installs the `protect_inventory_origin` trigger, version 25 adds a partial unique index on `categories.code`, and versions 19–26 add columns and tables the old code does not know about. Pointing the previous build at the migrated file can fail on those objects or write around the new rules.

Supported recovery is to stop the new application and restore the verified backup file. Do not try to migrate the schema backwards in place. After a restore, start the previous application only against the restored file.

The new application can start before the migration without applying versions 19–26, because startup still skips them on `store.db`. Do that only for a compatibility check that does not need Inventory Configuration. Starting it creates SQLite sidecars, and the migration command then refuses until those sidecars are gone. The supported order is: stop the application, confirm no sidecars, take the backup, run the command, then start the new application.

## Database restore

1. Stop every process that has the database open.
2. Confirm no sidecar files remain. If they do, the process is still running.
3. Move the migrated `store.db` aside. Do not delete it until the restored file has passed `integrity_check`.
4. Copy the verified pre-migration backup back to `store.db`.
5. Run `PRAGMA integrity_check` on the restored file. Compare product count, invoice count, stock, and schema versions with the notes taken before migration. Versions 19–26 must be absent again.
6. Start the application that matches that older schema.

## Failure handling

| Situation | What to do |
| --- | --- |
| The command prints a refusal and exits 2 | The target was not migrated, or the transaction was rolled back. Read the message. Fix the backup, stop the application, or remove sidecars only after the application is stopped. Run the command again. |
| Integrity fails after the command reports success | Stop the application and restore the verified backup. Do not continue selling on that file. |
| The command is interrupted | Start from the verified backup. Do not assume a partial schema is safe. The command uses one transaction, but an operating-system crash can still leave a partial file. |
| Configuration pages say the tables are missing | Versions 19–26 were not applied. Startup does not apply them to `store.db`. Run the authorized command. |
| A cashier or anonymous client can open configuration | Stop and treat that as a release blocker. The routes are manager-only. |
| Decimal stock or average cost becomes non-null during this deployment | Stop. Restore the backup. Those columns must stay null in this phase. |
| The wrong backup was verified | The command refuses when business rows differ. If the rows happen to match an older backup from the same moment, the version subset check still requires the backup schema to be the target schema or an older subset. |

## Production startup after this deployment

`STORE_ENV=production` turns on secure cookies and requires an explicit CORS origin. The browser origin must be listed in `STORE_CORS_ORIGINS`. An empty origin is accepted for non-browser clients. A wildcard origin is rejected.

Inventory Configuration is available to managers at `/inventory/configuration` once version 26 exists. Cashiers are redirected away from that page. Draft approval still does not post opening stock. Decimal posting stays off until a later, separate cutover.
