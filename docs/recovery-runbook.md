# Recovery runbook

Restore a verified backup into a new file. Do not restore over the live production database from this runbook, and do not run an automatic reverse from `DECIMAL_ACTIVE`.

## Before activation

The safe recovery from `LEGACY_ACTIVE` or `CUTOVER_FROZEN` is the verified backup taken before the freeze.

1. Stop the application.
2. Copy the verified backup to a new database path. Do not open `store.db`.
3. Point a staging or replacement process at that new absolute path.
4. Confirm the state is `LEGACY_ACTIVE` and decimal quantity and average are still empty for products that had not been posted.
5. Documents created after the backup are absent from the restored file. That is the data removed by this recovery. Re-enter only the work that was checked against the paper count.

## Failed activation

Activation updates one row inside `BEGIN IMMEDIATE`. A refusal rolls back and leaves `CUTOVER_FROZEN`.

1. Read the blocker list. It is the same list readiness uses.
2. Repair missing base units, post the missing openings, or block the products that will not be sold.
3. Activate again. Do not post an opening that is already `POSTED`.
4. A `STALE` opening must be prepared again from the current integer count. Approving it does not post stock.

## After DECIMAL_ACTIVE

There is no supported command that returns the database to legacy mode, and none that deletes posted sales, receipts, returns, or adjustments from the active file.

1. Turning the three flags off stops decimal posting. It does not re-enable legacy stock writers. The state remains `DECIMAL_ACTIVE`.
2. To resume decimal posting, turn the same three flags back on. Do not delete sales, receipts, returns, or adjustments to force a reversal.
3. Restoring the pre-activation backup is allowed only when that backup is the desired store. Every sale, receipt, return, and adjustment posted after the backup is not in the restored file. Treat those documents as a reconciliation list. Re-post them only after they are checked. Do not discard them silently.
4. A mistake in one posted document is corrected by a new adjustment, return, or receipt. It is not corrected by editing historical quantity or cost snapshots.

## Drills

Run recovery only against a temporary staging database. The staging guard refuses a path that resolves to production `store.db`, including a relative `store.db` taken from the working directory.
