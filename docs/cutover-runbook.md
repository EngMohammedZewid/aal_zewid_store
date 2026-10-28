# Cutover runbook

This runbook is for an authorized cutover of a copy of the store. It does not activate production posting. Production `store.db` stays closed until a separate production review.

## Before the freeze

1. Stop the store application so no sale, receipt, or stock edit is in progress.
2. Copy `store.db` to a new file outside the application directory. Do not use the live file as its own backup.
3. Open the copy only. Confirm the backup file size is greater than zero and that it is not the same path as `store.db`.
4. Record the operator name and the backup path. `verify_cutover_backup` checks that the file exists and is separate. It does not change stock.
5. For every active sellable product, confirm a base unit. A product with no base unit cannot pass readiness.
6. Count physical stock in the base unit. Prepare an opening balance only while the database is `LEGACY_ACTIVE`. Preparation does not change decimal stock.
7. Decide each product that will not be sold. Mark it `BLOCKED` with a written reason before activation. Do not change `inventory_origin` by editing the product row directly. The database trigger rejects that.
8. Confirm the three operating flags will be changed together at activation: fractional posting on, weighted average on, and legacy stock writers off. Leave them off until that moment.

## Freeze

1. Call the freeze only after the backup verification is stored and the backup file is still present.
2. Confirm the state is `CUTOVER_FROZEN`.
3. Confirm legacy stock edits, desktop checkout, and legacy purchase receiving show a refusal. Decimal posting is still off.
4. The dashboard must show inventory as frozen, not as the old integer quantity.
5. Re-check any prepared opening. If integer stock changed after preparation, approval marks the row `STALE` and posting is refused. Count that product again. Do not post a stale row.

## Openings and activation

1. Approve an opening only when the integer stock still matches the prepared snapshot.
2. Post the approved opening while the state is `CUTOVER_FROZEN` and weighted-average posting is enabled for that operation. Posting sets decimal quantity and average. It does not invent a zero cost for a positive count.
3. Run readiness. Activation uses the same blocker list inside the activation transaction.
4. Turn the three flags on together, then activate. If any required product is incomplete, the state stays `CUTOVER_FROZEN`.
5. After `DECIMAL_ACTIVE`, sell and receive only through the decimal documents. A product created after activation starts at decimal quantity zero with no average until its first receipt.

## Monitoring

1. Compare dashboard inventory value with decimal quantity times average cost.
2. Compare cashier expected cash with tax-inclusive sales minus tax-inclusive returns.
3. Compare financial overview net sales and gross profit with pre-tax snapshot amounts. Collected tax is separate and is not profit.
4. Leave legacy invoices that have no cost snapshot in the unvalued count.
5. Do not reverse `DECIMAL_ACTIVE` by editing `cutover_control` or deleting posted documents.

## Access

Freeze, backup verification, and activation are not HTTP routes. Each one refuses the production database path and requires the operator name. Freeze also refuses to run until a separate backup file has been verified and is still present. Decimal posting stays off unless the state is `DECIMAL_ACTIVE` and the three operating flags agree. Staging credentials and any previously published password are not production account passwords. A production process sets `STORE_ENV=production` and its own `STORE_MANAGER_PASSWORD` and `STORE_CASHIER_PASSWORD`.
