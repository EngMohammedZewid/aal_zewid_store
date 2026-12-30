import { FormEvent, useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, ApiError } from "../api";
import { money } from "../constants";
import { SectionsManager } from "../components/SectionsManager";
import { activeRange, DateSpan, RANGE_LABELS, Range, rangeDates } from "../dateRanges";

type Overview = {
  gross_sales: number;
  returns_total: number;
  net_sales: number;
  gross_cogs: number;
  returned_cogs: number;
  net_cogs: number;
  gross_profit_after_returns: number;
  expenses_total: number;
  operating_result: number;
  profit_margin: number;
  unvalued_sales_count?: number;
  unvalued_sales_subtotal?: number;
  valuation?: string;
  purchase_return_variance?: number;
  inventory_value?: number;
  tax_collected?: number;
};

type Charts = {
  daily_sales: { labels: string[]; values: number[] };
  top_products: { labels: string[]; values: Array<number | string> };
};

type Totals = { name: string; quantity: number; net_sales: number; net_cogs: number; profit: number };
type SectionsReport = { available: boolean; has_sections?: boolean; sections?: Totals[]; services?: Totals[]; investors_profit?: number };

export function AnalyticsPage() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [charts, setCharts] = useState<Charts | null>(null);
  const [span, setSpan] = useState<DateSpan>(() => rangeDates("month"));
  const [draft, setDraft] = useState<DateSpan>(span);
  const [error, setError] = useState("");
  const [sections, setSections] = useState<SectionsReport | null>(null);
  const [sectionsOpen, setSectionsOpen] = useState(false);

  useEffect(() => {
    api<Charts>("/api/analytics/charts").then(setCharts);
  }, []);

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams();
    if (span.dateFrom) params.set("date_from", span.dateFrom);
    if (span.dateTo) params.set("date_to", span.dateTo);
    setError("");
    Promise.all([
      api<Overview>(`/api/analytics/overview?${params.toString()}`),
      api<SectionsReport>(`/api/analytics/sections?${params.toString()}`),
    ])
      .then(([nextOverview, nextSections]) => { if (active) { setOverview(nextOverview); setSections(nextSections); } })
      .catch((err) => { if (active) setError(err instanceof ApiError ? err.message : "تعذر تحميل الأرباح."); });
    return () => { active = false; };
  }, [span]);

  function applySpan(next: DateSpan) {
    if (next.dateFrom && next.dateTo && next.dateFrom > next.dateTo) {
      setError("تاريخ البداية بعد تاريخ النهاية.");
      return;
    }
    setDraft(next);
    setSpan(next);
  }

  function submitSpan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    applySpan(draft);
  }

  const range = activeRange(span);
  const periodLabel = range ? RANGE_LABELS[range] : `من ${span.dateFrom || "البداية"} إلى ${span.dateTo || "اليوم"}`;

  async function download() {
    const blob = await api<Blob>("/api/analytics/export.csv");
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "sales_report.csv";
    link.click();
    URL.revokeObjectURL(url);
  }

  const daily = charts?.daily_sales.labels.map((label, index) => ({ label, value: charts.daily_sales.values[index] })) || [];
  const top = charts?.top_products.labels.map((label, index) => ({ label, value: Number(charts.top_products.values[index]) })) || [];
  const cards: Array<[string, string]> = overview ? [
    ["إجمالي المبيعات (بدون ضريبة)", money(overview.gross_sales)],
    ["إجمالي المرتجعات (بدون ضريبة)", money(overview.returns_total)],
    ["صافي المبيعات", money(overview.net_sales)],
    ["إجمالي تكلفة البضاعة", money(overview.gross_cogs)],
    ["تكلفة البضاعة المرتجعة", money(overview.returned_cogs)],
    ["صافي تكلفة البضاعة", money(overview.net_cogs)],
    ["الربح بعد المرتجعات", money(overview.gross_profit_after_returns)],
    ["النتيجة التشغيلية", money(overview.operating_result)],
    ["هامش الربح", `${money(overview.profit_margin)}%`],
    ["إجمالي المصروفات", money(overview.expenses_total)],
    ["الضريبة المحصلة (ليست ربحاً)", money(overview.tax_collected ?? 0)],
  ] : [];
  if (overview && sections?.investors_profit) {
    cards.push(["نصيب الممولين من الربح", money(sections.investors_profit)]);
    cards.push(["النتيجة بعد نصيب الممولين", money(overview.operating_result - sections.investors_profit)]);
  }
  if (overview?.valuation === "snapshot") {
    cards.push(["قيمة المخزون العشري", money(overview.inventory_value || 0)]);
    cards.push(["فرق سعر مرتجع الشراء", money(overview.purchase_return_variance || 0)]);
  }

  return (
    <div>
      <div className="page-head">
        <h1>التحليلات والتقارير</h1>
        <button className="btn btn-green" onClick={download}>تصدير التقرير (CSV)</button>
      </div>
      <div className="note">
        {overview?.valuation !== "snapshot"
          ? "المبيعات والربح محسوبين بدون الضريبة. تكلفة البضاعة = عدد القطع المباعة (الدستة 12 قطعة مثلاً) × سعر تكلفة القطعة وقت البيع. الفواتير القديمة اللي اتعملت قبل حفظ التكلفة بتتحسب بالتكلفة الحالية."
          : `المبيعات التاريخية بلا لقطة تكلفة: ${overview.unvalued_sales_count} فاتورة بإجمالي ${money(overview.unvalued_sales_subtotal ?? 0)}. الربح الظاهر يستخدم لقطة التكلفة ويستبعد الضريبة المحصلة.`}
      </div>
      <form className="panel invoices-filters" onSubmit={submitSpan} aria-label="فترة التقرير">
        <div className="invoices-ranges" role="group" aria-label="الفترة">
          {(Object.keys(RANGE_LABELS) as Range[]).map((key) => (
            <button key={key} type="button" className={`btn btn-small ${range === key ? "btn-primary" : "btn-muted"}`} onClick={() => applySpan(rangeDates(key))}>
              {RANGE_LABELS[key]}
            </button>
          ))}
        </div>
        <div className="invoices-fields">
          <label>من
            <input type="date" value={draft.dateFrom} max={draft.dateTo || undefined} onChange={(event) => setDraft({ ...draft, dateFrom: event.target.value })} />
          </label>
          <label>إلى
            <input type="date" value={draft.dateTo} min={draft.dateFrom || undefined} onChange={(event) => setDraft({ ...draft, dateTo: event.target.value })} />
          </label>
          <div className="invoices-buttons">
            <button className="btn btn-primary" type="submit">عرض</button>
          </div>
        </div>
      </form>
      {error && <div className="error" role="alert">{error}</div>}
      <h2 className="analytics-period">الأرباح: {periodLabel}</h2>
      <div className="cards">{cards.map(([label, value]) => <div className="card" key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>
      {sections?.available && (
        <section className="panel report-panel">
          <div className="page-head">
            <h2>المبيعات حسب المجال</h2>
            <button className="btn btn-dark btn-small" onClick={() => setSectionsOpen(true)}>🗂️ تعديل المجالات</button>
          </div>
          {!sections.has_sections && <p className="hint">ضيف مجالات المحل (تعبئة، مكتبة، تصوير) وحدد كل فئة تبع إيه، والتقرير هيتقسم لوحده.</p>}
          <TotalsTable title="المجال" rows={sections.sections || []} empty="لا توجد مبيعات في هذه الفترة." />
          {Boolean(sections.services?.length) && (
            <>
              <h2 className="analytics-period">الخدمات (زي التصوير)</h2>
              <TotalsTable title="الخدمة" rows={sections.services || []} empty="" showQuantity />
            </>
          )}
        </section>
      )}
      {sectionsOpen && <SectionsManager onClose={() => { setSectionsOpen(false); setSpan({ ...span }); }} />}
      <div className="charts">
        <section className="panel">
          <h2>صافي المبيعات لآخر 7 أيام</h2>
          <ResponsiveContainer width="100%" height={280}>
            <BarChart data={daily}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="label" /><YAxis /><Tooltip /><Bar dataKey="value" fill="#2563eb" /></BarChart>
          </ResponsiveContainer>
        </section>
        <section className="panel">
          <h2>أكثر 5 منتجات مبيعاً بوحدة الأساس</h2>
          <ResponsiveContainer width="100%" height={280}>
            <BarChart data={top} layout="vertical"><CartesianGrid strokeDasharray="3 3" /><XAxis type="number" /><YAxis type="category" dataKey="label" width={120} /><Tooltip /><Bar dataKey="value" fill="#16a34a" /></BarChart>
          </ResponsiveContainer>
        </section>
      </div>
    </div>
  );
}

function TotalsTable({ title, rows, empty, showQuantity = false }: { title: string; rows: Totals[]; empty: string; showQuantity?: boolean }) {
  const sum = (key: "net_sales" | "net_cogs" | "profit") => rows.reduce((total, row) => total + row[key], 0);
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>{title}</th>{showQuantity && <th>العدد</th>}<th>صافي المبيعات</th><th>التكلفة</th><th>الربح</th></tr></thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.name}><td>{row.name}</td>{showQuantity && <td>{row.quantity}</td>}<td>{money(row.net_sales)}</td><td>{money(row.net_cogs)}</td><td>{money(row.profit)}</td></tr>
          ))}
          {rows.length === 0 && <tr><td colSpan={4} className="muted">{empty}</td></tr>}
          {rows.length > 1 && (
            <tr className="totals-row"><td>الإجمالي</td>{showQuantity && <td></td>}<td>{money(sum("net_sales"))}</td><td>{money(sum("net_cogs"))}</td><td>{money(sum("profit"))}</td></tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
