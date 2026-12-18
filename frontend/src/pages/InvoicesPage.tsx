import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { InvoiceDetails } from "../components/InvoiceDetails";
import { money } from "../constants";

type InvoiceRow = {
  id: number;
  sale_date: string;
  customer_name: string | null;
  customer_phone: string | null;
  cashier_name: string | null;
  payment_method: string;
  line_count: number;
  total_amount: number;
  returned_amount: number;
  net_amount: number;
  return_status: "none" | "partial" | "full";
};

type SalesPage = {
  items: InvoiceRow[];
  page: number;
  pages: number;
  payment_methods: string[];
  summary: { count: number; total_amount: number; returned_amount: number; net_amount: number };
};

type Filters = { q: string; dateFrom: string; dateTo: string; paymentMethod: string; returns: "" | "with" | "without" };
type Range = "today" | "week" | "month" | "all";

const EMPTY: Filters = { q: "", dateFrom: "", dateTo: "", paymentMethod: "", returns: "" };

function isoDay(date: Date) {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function rangeDates(range: Range): Pick<Filters, "dateFrom" | "dateTo"> {
  const today = new Date();
  if (range === "all") return { dateFrom: "", dateTo: "" };
  if (range === "today") return { dateFrom: isoDay(today), dateTo: isoDay(today) };
  if (range === "week") {
    const start = new Date(today);
    start.setDate(today.getDate() - 6);
    return { dateFrom: isoDay(start), dateTo: isoDay(today) };
  }
  return { dateFrom: isoDay(new Date(today.getFullYear(), today.getMonth(), 1)), dateTo: isoDay(today) };
}

function activeRange(filters: Filters): Range | null {
  for (const range of ["today", "week", "month", "all"] as Range[]) {
    const dates = rangeDates(range);
    if (dates.dateFrom === filters.dateFrom && dates.dateTo === filters.dateTo) return range;
  }
  return null;
}

const RANGE_LABELS: Record<Range, string> = { today: "اليوم", week: "آخر 7 أيام", month: "هذا الشهر", all: "الكل" };

export function InvoicesPage() {
  const [filters, setFilters] = useState<Filters>(EMPTY);
  const [applied, setApplied] = useState<Filters>(EMPTY);
  const [page, setPage] = useState(1);
  const [data, setData] = useState<SalesPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [openId, setOpenId] = useState<number | null>(null);

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams({ page: String(page), page_size: "50" });
    if (applied.q.trim()) params.set("q", applied.q.trim());
    if (applied.dateFrom) params.set("date_from", applied.dateFrom);
    if (applied.dateTo) params.set("date_to", applied.dateTo);
    if (applied.paymentMethod) params.set("payment_method", applied.paymentMethod);
    if (applied.returns) params.set("returns", applied.returns);
    setLoading(true);
    setError("");
    api<SalesPage>(`/api/sales?${params.toString()}`)
      .then((next) => { if (active) setData(next); })
      .catch((err) => { if (active) setError(err instanceof ApiError ? err.message : "تعذر تحميل الفواتير."); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [applied, page]);

  function apply(next: Filters) {
    if (next.dateFrom && next.dateTo && next.dateFrom > next.dateTo) {
      setError("تاريخ البداية بعد تاريخ النهاية.");
      return;
    }
    setFilters(next);
    setApplied(next);
    setPage(1);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    apply(filters);
  }

  const summary = data?.summary;
  const range = activeRange(applied);
  const filtered = JSON.stringify(applied) !== JSON.stringify(EMPTY);

  return (
    <div>
      <div className="page-head">
        <h1>فواتير المبيعات</h1>
      </div>

      <form className="panel invoices-filters" onSubmit={submit}>
        <div className="invoices-ranges" role="group" aria-label="الفترة">
          {(Object.keys(RANGE_LABELS) as Range[]).map((key) => (
            <button key={key} type="button" className={`btn btn-small ${range === key ? "btn-primary" : "btn-muted"}`} onClick={() => apply({ ...filters, ...rangeDates(key) })}>
              {RANGE_LABELS[key]}
            </button>
          ))}
        </div>
        <div className="invoices-fields">
          <label className="invoices-search">بحث
            <input value={filters.q} placeholder="رقم الفاتورة، اسم العميل أو تليفونه، اسم منتج أو SKU" onChange={(event) => setFilters({ ...filters, q: event.target.value })} />
          </label>
          <label>من
            <input type="date" value={filters.dateFrom} max={filters.dateTo || undefined} onChange={(event) => setFilters({ ...filters, dateFrom: event.target.value })} />
          </label>
          <label>إلى
            <input type="date" value={filters.dateTo} min={filters.dateFrom || undefined} onChange={(event) => setFilters({ ...filters, dateTo: event.target.value })} />
          </label>
          <label>طريقة الدفع
            <select value={filters.paymentMethod} onChange={(event) => apply({ ...filters, paymentMethod: event.target.value })}>
              <option value="">الكل</option>
              {(data?.payment_methods || []).map((method) => <option key={method} value={method}>{method}</option>)}
            </select>
          </label>
          <label>المرتجعات
            <select value={filters.returns} onChange={(event) => apply({ ...filters, returns: event.target.value as Filters["returns"] })}>
              <option value="">الكل</option>
              <option value="with">فيها مرتجع</option>
              <option value="without">بدون مرتجع</option>
            </select>
          </label>
          <div className="invoices-buttons">
            <button className="btn btn-primary" type="submit">بحث</button>
            {filtered && <button className="btn btn-muted" type="button" onClick={() => apply(EMPTY)}>مسح</button>}
          </div>
        </div>
      </form>

      {error && <div className="error" role="alert">{error}</div>}

      {summary && (
        <div className="cards invoices-cards">
          <div className="card"><span>عدد الفواتير</span><strong>{summary.count}</strong></div>
          <div className="card"><span>إجمالي المبيعات</span><strong>{money(summary.total_amount)}</strong></div>
          <div className="card"><span title="ما تم استرجاعه من الفواتير الظاهرة">مرتجع من هذه الفواتير</span><strong className={summary.returned_amount > 0 ? "invoice-returned" : ""}>{money(summary.returned_amount)}</strong></div>
          <div className="card"><span>الصافي</span><strong>{money(summary.net_amount)}</strong></div>
        </div>
      )}

      <section className="panel">
        <div className="table-wrap">
          <table className="invoices-table">
            <thead>
              <tr><th>رقم</th><th>التاريخ والوقت</th><th>العميل</th><th>الكاشير</th><th>الأصناف</th><th>طريقة الدفع</th><th>الإجمالي</th><th>المرتجع</th><th>الحالة</th></tr>
            </thead>
            <tbody>
              {(data?.items || []).map((row) => (
                <tr key={row.id} className="clickable" tabIndex={0} onClick={() => setOpenId(row.id)} onKeyDown={(event) => { if (event.key === "Enter") setOpenId(row.id); }}>
                  <td className="mono">#{row.id}</td>
                  <td className="mono">{row.sale_date}</td>
                  <td>{row.customer_name || <span className="muted">عميل عام</span>}{row.customer_phone && <div className="muted mono invoices-phone">{row.customer_phone}</div>}</td>
                  <td>{row.cashier_name || <span className="muted">—</span>}</td>
                  <td>{row.line_count}</td>
                  <td>{row.payment_method}</td>
                  <td><strong>{money(row.total_amount)}</strong></td>
                  <td className={row.returned_amount > 0 ? "invoice-returned" : "muted"}>{row.returned_amount > 0 ? `− ${money(row.returned_amount)}` : "—"}</td>
                  <td>
                    {row.return_status === "none" && <span className="badge badge-ok">مكتملة</span>}
                    {row.return_status === "partial" && <span className="badge badge-warning">مرتجع جزئي</span>}
                    {row.return_status === "full" && <span className="badge badge-danger">مرتجعة بالكامل</span>}
                  </td>
                </tr>
              ))}
              {data && data.items.length === 0 && (
                <tr><td colSpan={9} className="muted invoices-empty">{filtered ? "لا توجد فواتير تطابق البحث." : "لا توجد فواتير مبيعات بعد. الفواتير تُسجل تلقائياً من شاشة نقطة البيع."}</td></tr>
              )}
              {!data && loading && <tr><td colSpan={9} className="muted invoices-empty">جارٍ التحميل…</td></tr>}
            </tbody>
          </table>
        </div>
        {data && data.pages > 1 && (
          <div className="invoices-pager">
            <button className="btn btn-muted btn-small" disabled={page <= 1 || loading} onClick={() => setPage(page - 1)}>السابق</button>
            <span>صفحة {data.page} من {data.pages}</span>
            <button className="btn btn-muted btn-small" disabled={page >= data.pages || loading} onClick={() => setPage(page + 1)}>التالي</button>
          </div>
        )}
      </section>

      {openId !== null && <InvoiceDetails saleId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}
