# Desktop workflows after cutover

Desktop Tkinter screens use the same cutover state as the web API. They do not keep a second stock writer.

| Workflow | After freeze or DECIMAL_ACTIVE |
| --- | --- |
| Desktop POS checkout | Explicitly blocked. The checkout button shows that desktop POS sells integer stock only. |
| Legacy purchase receiving | Explicitly blocked. The receive action tells the operator to use decimal receiving on the web screen. |
| New product | Supported as a catalog create. Stock is forced to zero and the first unit is the base unit. Decimal quantity starts at zero and the average stays unset. |
| Edit of cost or integer stock | Explicitly blocked. A changed integer quantity is rejected. A saved edit tells the operator that cost and integer stock were not changed. |
| Decimal stock adjustment | Supported only when decimal posting is on. It uses the decimal adjustment document and does not change the average. |
| Dashboard | Read-only. Frozen inventory is shown as unavailable rather than as the old integer value. |

Legacy functions such as `adjust_stock`, `record_sale`, and `mark_po_received` still refuse the write when the state is not `LEGACY_ACTIVE`. The desktop messages are in addition to that server-side refusal.
