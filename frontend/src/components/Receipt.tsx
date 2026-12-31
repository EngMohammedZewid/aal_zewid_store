import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useBranding } from "../branding";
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

const isSheet = (settings: ShopSettings) => settings.receipt_paper === "A4" || settings.receipt_paper === "A5";

/** Prints one invoice. */
export function PrintReceipt({ sale, items, settings, onDone }: { sale: ReceiptSale; items: ReceiptItem[]; settings: ShopSettings; onDone: () => void }) {
  const Invoice = isSheet(settings) ? SheetInvoice : RollReceipt;
  return <PrintPage settings={settings} onDone={onDone}><Invoice sale={sale} items={items} settings={settings} /></PrintPage>;
}

/** Opens the print dialog once with a page sized for the shop's paper. Nothing is drawn on screen. */
export function PrintPage({ settings, onDone, children }: { settings: ShopSettings; onDone: () => void; children: ReactNode }) {
  const done = useRef(onDone);
  done.current = onDone;

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(async () => {
      // A logo that is still loading would print as an empty space.
      await Promise.all([...document.querySelectorAll<HTMLImageElement>(".receipt img")].map((image) => image.decode().catch(() => undefined)));
      if (!active) return;
      window.print();
      done.current();
    }, 50);
    return () => { active = false; window.clearTimeout(timer); };
  }, []);

  const paper = settings.receipt_paper;
  const sheet = isSheet(settings);
  const page = sheet
    ? `size: ${paper} portrait; margin: ${paper === "A4" ? "12mm 12mm 14mm" : "8mm 8mm 11mm"}; @bottom-center { content: "صفحة " counter(page) " من " counter(pages); font: 10px "Segoe UI", Tahoma, Arial, sans-serif; direction: rtl; color: #555; }`
    : "margin: 0;";
  return createPortal(
    <div className={`receipt receipt-${settings.receipt_paper} ${sheet ? "receipt-sheet" : ""}`} dir="rtl">
      <style>{`@media print { @page { ${page} } }`}</style>
      {children}
    </div>,
    document.body,
  );
}

export function PrintedLogo({ settings }: { settings: ShopSettings }) {
  const { branding } = useBranding();
  const logo = branding?.print_logo || branding?.logo;
  return logo && settings.receipt_logo === "1" ? <img className="invoice-logo" src={logo} alt="" /> : null;
}

type InvoiceProps = { sale: ReceiptSale; items: ReceiptItem[]; settings: ShopSettings };

/** A full-page invoice for A5 and A4. */
function SheetInvoice({ sale, items, settings }: InvoiceProps) {
  const returned = Number(sale.returned_total || 0);
  const tax = Number(sale.tax_amount || 0);
  const discount = Number(sale.discount || 0);
  const lines = items.reduce((sum, item) => sum + Number(item.subtotal), 0);
  return (
    <>
      <header>
        <PrintedLogo settings={settings} />
        <div className="invoice-shop">
          {settings.store_name && <h1>{settings.store_name}</h1>}
          {settings.store_address && <p>{settings.store_address}</p>}
          {settings.store_phone && <p>ت: <bdi dir="ltr">{settings.store_phone}</bdi></p>}
        </div>
        <div className="invoice-title">
          <h2>فاتورة مبيعات</h2>
          <p>رقم <strong>{sale.id}</strong></p>
        </div>
      </header>
      <dl className="invoice-info">
        <div><dt>العميل</dt><dd>{sale.customer_name || "عميل نقدي"}</dd></div>
        <div><dt>التاريخ</dt><dd><bdi dir="ltr">{sale.sale_date.slice(0, 16)}</bdi></dd></div>
        <div><dt>طريقة الدفع</dt><dd>{sale.payment_method}</dd></div>
        {sale.cashier_name && <div><dt>الكاشير</dt><dd>{sale.cashier_name}</dd></div>}
      </dl>
      <table>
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
      </table>
      <div className="invoice-summary">
        <p>عدد الأصناف: <strong>{items.length}</strong></p>
        <dl>
          {(tax > 0 || discount > 0) && <div><dt>المجموع</dt><dd>{money(lines)}</dd></div>}
          {tax > 0 && <div><dt>الضريبة</dt><dd>{money(tax)}</dd></div>}
          {discount > 0 && <div><dt>الخصم</dt><dd><bdi dir="ltr">-{money(discount)}</bdi></dd></div>}
          <div className="invoice-total"><dt>الإجمالي</dt><dd>{money(sale.total_amount)} جنيه</dd></div>
          {returned > 0 && <div><dt>المرتجع</dt><dd><bdi dir="ltr">-{money(returned)}</bdi></dd></div>}
          {returned > 0 && <div className="invoice-net"><dt>الصافي</dt><dd>{money(Number(sale.total_amount) - returned)} جنيه</dd></div>}
        </dl>
      </div>
      {settings.receipt_footer && <footer>{settings.receipt_footer}</footer>}
    </>
  );
}

/** A narrow receipt for 58 mm and 80 mm rolls. */
function RollReceipt({ sale, items, settings }: InvoiceProps) {
  const returned = Number(sale.returned_total || 0);
  return (
    <>
        <header>
          <PrintedLogo settings={settings} />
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
        <table>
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
        </table>
        <dl className="receipt-totals">
          {sale.subtotal_amount != null && Number(sale.subtotal_amount) !== Number(sale.total_amount) && <div><dt>المجموع</dt><dd>{money(sale.subtotal_amount)}</dd></div>}
          {Number(sale.tax_amount || 0) > 0 && <div><dt>الضريبة</dt><dd>{money(sale.tax_amount)}</dd></div>}
          {Number(sale.discount || 0) > 0 && <div><dt>الخصم</dt><dd>{money(sale.discount)}-</dd></div>}
          <div className="receipt-total"><dt>الإجمالي</dt><dd>{money(sale.total_amount)}</dd></div>
          {returned > 0 && <div><dt>المرتجع</dt><dd>{money(returned)}-</dd></div>}
          {returned > 0 && <div><dt>الصافي</dt><dd>{money(Number(sale.total_amount) - returned)}</dd></div>}
        </dl>
        {settings.receipt_footer && <footer>{settings.receipt_footer}</footer>}
    </>
  );
}
