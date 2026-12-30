import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { money, unitLabel } from "../constants";
import type { ShopSettings } from "../settings";

export type ReceiptSale = {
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
};

export type ReceiptItem = {
  product_name: string;
  quantity: number | null;
  quantity_label?: string | null;
  unit_name?: string | null;
  unit_price: number | string;
  subtotal: number | string;
};

/** Opens the print dialog once with a receipt sized for the shop's paper. Nothing is drawn on screen. */
export function PrintReceipt({ sale, items, settings, onDone }: { sale: ReceiptSale; items: ReceiptItem[]; settings: ShopSettings; onDone: () => void }) {
  const done = useRef(onDone);
  done.current = onDone;

  useEffect(() => {
    const timer = window.setTimeout(() => {
      window.print();
      done.current();
    }, 50);
    return () => window.clearTimeout(timer);
  }, []);

  const returned = Number(sale.returned_total || 0);
  const sheet = settings.receipt_paper === "A4" || settings.receipt_paper === "A5";
  const page = sheet ? `size: ${settings.receipt_paper} portrait; margin: ${settings.receipt_paper === "A4" ? 12 : 9}mm;` : "margin: 0;";
  return createPortal(
    <div className={`receipt receipt-${settings.receipt_paper} ${sheet ? "receipt-sheet" : ""}`} dir="rtl">
      <style>{`@media print { @page { ${page} } }`}</style>
      <header>
        {settings.store_name && <h1>{settings.store_name}</h1>}
        {settings.store_address && <p>{settings.store_address}</p>}
        {settings.store_phone && <p dir="ltr">{settings.store_phone}</p>}
      </header>
      <dl>
        <div><dt>فاتورة</dt><dd>#{sale.id}</dd></div>
        <div><dt>التاريخ</dt><dd dir="ltr">{sale.sale_date.slice(0, 16)}</dd></div>
        {sale.customer_name && <div><dt>العميل</dt><dd>{sale.customer_name}</dd></div>}
        {sale.cashier_name && <div><dt>الكاشير</dt><dd>{sale.cashier_name}</dd></div>}
        <div><dt>الدفع</dt><dd>{sale.payment_method}</dd></div>
      </dl>
      {sheet ? <table>
        <thead><tr><th>م</th><th>الصنف</th><th>الوحدة</th><th>الكمية</th><th>السعر</th><th>الإجمالي</th></tr></thead>
        <tbody>
          {items.map((item, index) => (
            <tr key={index}>
              <td>{index + 1}</td>
              <td>{item.product_name}</td>
              <td>{unitLabel(item.unit_name)}</td>
              <td>{item.quantity_label ?? item.quantity}</td>
              <td>{money(Number(item.unit_price))}</td>
              <td>{money(Number(item.subtotal))}</td>
            </tr>
          ))}
        </tbody>
      </table> : <table>
        <tbody>
          {items.map((item, index) => (
            <tr key={index}>
              <td>
                {item.product_name}
                <small>{item.quantity_label ?? item.quantity} {unitLabel(item.unit_name)} × {money(Number(item.unit_price))}</small>
              </td>
              <td>{money(Number(item.subtotal))}</td>
            </tr>
          ))}
        </tbody>
      </table>}
      <dl className="receipt-totals">
        {sale.subtotal_amount != null && Number(sale.subtotal_amount) !== Number(sale.total_amount) && <div><dt>المجموع</dt><dd>{money(sale.subtotal_amount)}</dd></div>}
        {Number(sale.tax_amount || 0) > 0 && <div><dt>الضريبة</dt><dd>{money(sale.tax_amount)}</dd></div>}
        {Number(sale.discount || 0) > 0 && <div><dt>الخصم</dt><dd>{money(sale.discount)}-</dd></div>}
        <div className="receipt-total"><dt>الإجمالي</dt><dd>{money(sale.total_amount)}</dd></div>
        {returned > 0 && <div><dt>المرتجع</dt><dd>{money(returned)}-</dd></div>}
        {returned > 0 && <div><dt>الصافي</dt><dd>{money(Number(sale.total_amount) - returned)}</dd></div>}
      </dl>
      {settings.receipt_footer && <footer>{settings.receipt_footer}</footer>}
    </div>,
    document.body,
  );
}
