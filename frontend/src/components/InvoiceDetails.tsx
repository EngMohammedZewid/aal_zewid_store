import { useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { money } from "../constants";
import { useSettings } from "../settings";
import { Modal } from "./Modal";
import { PrintReceipt } from "./Receipt";

type InvoiceSale = {
  id: number;
  sale_date: string;
  customer_name: string | null;
  cashier_name?: string | null;
  total_amount: number;
  discount?: number | null;
  tax_amount?: number | null;
  subtotal_amount?: number | null;
  payment_method: string;
  returned_total?: number;
  remaining_returnable_amount?: number;
};

type InvoiceItem = {
  sku: string;
  product_name: string;
  quantity: number | null;
  quantity_label?: string | null;
  unit_name?: string | null;
  unit_price: number | string;
  subtotal: number | string;
  returned_quantity?: number | string | null;
};

type InvoiceReturn = {
  id: number;
  return_date: string;
  total_amount: number;
  refund_method: string;
  reason: string | null;
  user_name: string | null;
};

type InvoiceDetail = { sale: InvoiceSale; items: InvoiceItem[]; returns?: InvoiceReturn[] };

const UNIT_LABELS: Record<string, string> = {
  Piece: "قطعة", Pack: "باكو", Dozen: "دستة", Box: "علبة", Carton: "كرتونة", Sheet: "لوح", Kilogram: "كيلوغرام", Meter: "متر",
};

function unitLabel(unit?: string | null) {
  return unit ? UNIT_LABELS[unit] || unit : "";
}

function amount(value: number | string | null | undefined) {
  return money(typeof value === "string" ? Number(value) : value);
}

export function InvoiceDetails({ saleId, onClose }: { saleId: number; onClose: () => void }) {
  const [detail, setDetail] = useState<InvoiceDetail | null>(null);
  const [error, setError] = useState("");
  const [printing, setPrinting] = useState(false);
  const { settings } = useSettings();

  useEffect(() => {
    let active = true;
    api<InvoiceDetail>(`/api/sales/${saleId}`)
      .then((next) => { if (active) setDetail(next); })
      .catch((err) => { if (active) setError(err instanceof ApiError ? err.message : "تعذر تحميل الفاتورة."); });
    return () => { active = false; };
  }, [saleId]);

  const sale = detail?.sale;
  const returns = detail?.returns || [];
  const returned = Number(sale?.returned_total || 0);
  const subtotal = sale?.subtotal_amount ?? null;

  return (
    <Modal title={`فاتورة مبيعات #${saleId}`} onClose={onClose}>
      {error && <div className="error" role="alert">{error}</div>}
      {!detail && !error && <p className="muted">جارٍ التحميل…</p>}
      {sale && (
        <div>
          <dl className="invoice-meta">
            <div><dt>التاريخ</dt><dd>{sale.sale_date}</dd></div>
            <div><dt>العميل</dt><dd>{sale.customer_name || "عميل عام (نقدي)"}</dd></div>
            <div><dt>طريقة الدفع</dt><dd>{sale.payment_method}</dd></div>
            <div><dt>الكاشير</dt><dd>{sale.cashier_name || "—"}</dd></div>
          </dl>

          <div className="table-wrap">
            <table className="invoice-lines">
              <thead><tr><th>المنتج</th><th>الكمية</th><th>سعر الوحدة</th><th>المجموع</th></tr></thead>
              <tbody>
                {detail.items.map((item, index) => {
                  const returnedQty = Number(item.returned_quantity || 0);
                  return (
                    <tr key={index}>
                      <td>
                        <span className="mono muted">{item.sku}</span> {item.product_name}
                        {returnedQty > 0 && <span className="badge badge-warning invoice-returned-badge">مرتجع {item.returned_quantity}</span>}
                      </td>
                      <td>{item.quantity_label ?? item.quantity} {unitLabel(item.unit_name)}</td>
                      <td>{amount(item.unit_price)}</td>
                      <td>{amount(item.subtotal)}</td>
                    </tr>
                  );
                })}
                {detail.items.length === 0 && <tr><td colSpan={4} className="muted">لا توجد أصناف مسجلة لهذه الفاتورة.</td></tr>}
              </tbody>
            </table>
          </div>

          <div className="totals">
            {subtotal !== null && <div><span>المجموع قبل الخصم والضريبة</span><span>{amount(subtotal)}</span></div>}
            {Number(sale.discount || 0) > 0 && <div><span>الخصم</span><span>− {amount(sale.discount)}</span></div>}
            {Number(sale.tax_amount || 0) > 0 && <div><span>الضريبة</span><span>{amount(sale.tax_amount)}</span></div>}
            <div className="final"><span>الإجمالي المدفوع</span><span>{amount(sale.total_amount)}</span></div>
            {returned > 0 && (
              <>
                <div className="invoice-returned"><span>المرتجع</span><span>− {amount(returned)}</span></div>
                <div><strong>الصافي بعد المرتجع</strong><strong>{amount(Number(sale.total_amount) - returned)}</strong></div>
              </>
            )}
          </div>

          {returns.length > 0 && (
            <section>
              <h3 className="invoice-section-title">فواتير الاسترجاع ({returns.length})</h3>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>رقم</th><th>التاريخ</th><th>المبلغ</th><th>طريقة الاسترداد</th><th>السبب</th></tr></thead>
                  <tbody>
                    {returns.map((row) => (
                      <tr key={`${row.id}-${row.return_date}`}>
                        <td>#{row.id}</td><td>{row.return_date}</td><td>{amount(row.total_amount)}</td><td>{row.refund_method}</td><td>{row.reason || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </div>
      )}
      {sale && (
        <div className="actions invoice-actions">
          <button className="btn btn-muted" type="button" disabled={!settings || printing} onClick={() => setPrinting(true)}>🖨️ طباعة</button>
        </div>
      )}
      {printing && detail && settings && <PrintReceipt sale={detail.sale} items={detail.items} settings={settings} onDone={() => setPrinting(false)} />}
    </Modal>
  );
}
