import { Fragment, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { money } from "../constants";
import { useSettings, type ShopSettings } from "../settings";
import { Modal } from "./Modal";
import { PrintedLogo, PrintPage } from "./Receipt";

type Ranked = { name: string; quantity: number; sales: number; profit: number };
type Report = {
  session_id: number;
  status: string;
  opened_at: string;
  closed_at: string | null;
  opened_by: string | null;
  closed_by: string | null;
  duration_minutes: number | null;
  opening_balance: number;
  previous_closing: number | null;
  opening_notes: string | null;
  closing_notes: string | null;
  sales_count: number;
  total_sales: number;
  average_sale: number;
  cash_sales: number;
  card_sales: number;
  electronic_sales: number;
  other_sales: number;
  returns_count: number;
  total_returns: number;
  cash_returns: number;
  total_expenses: number;
  cash_expenses: number;
  cash_deposits: number;
  cash_withdrawals: number;
  expected_cash_balance: number;
  actual_closing_balance: number | null;
  difference: number | null;
  total_discounts: number;
  total_tax: number;
  hours: { hour: number; count: number; total: number }[];
  movements: { id: number; kind: string; amount: number; reason: string; created_at: string; username: string | null }[];
  counts: { counted: number; expected: number; created_at: string; username: string | null }[];
  expenses: { category: string; description: string; amount: number }[];
  cancelled_expenses: { category: string; description: string; amount: number; cancelled_by: string | null }[];
  alerts: string[];
  performance: { net_sales: number; profit: number; top_products: Ranked[]; sections: Ranked[] } | null;
};
type Row = { label: string; value: string; strong?: boolean };

export function signed(value: number) {
  return `${value > 0 ? "+" : value < 0 ? "-" : ""}${money(Math.abs(value))}`;
}

export function differenceText(value: number) {
  if (!value) return "مظبوط";
  return `${value < 0 ? "عجز" : "زيادة"} ${money(Math.abs(value))}`;
}

export function duration(minutes: number | null) {
  if (minutes == null) return "—";
  const hours = Math.floor(minutes / 60);
  return hours ? `${hours} س ${minutes % 60} د` : `${minutes} د`;
}

/** The same groups of figures are used on screen and on paper. */
function groups(report: Report, products: number): { title: string; rows: Row[] }[] {
  const closed = report.status === "CLOSED";
  const busiest = [...report.hours].sort((a, b) => b.count - a.count)[0];
  const result: { title: string; rows: Row[] }[] = [
    {
      title: "حركة الدرج",
      rows: [
        { label: "رصيد الفتح", value: money(report.opening_balance) },
        { label: "مبيعات كاش", value: signed(report.cash_sales) },
        { label: "مرتجعات كاش", value: signed(-report.cash_returns) },
        { label: "مصروفات كاش", value: signed(-report.cash_expenses) },
        { label: "إيداع", value: signed(report.cash_deposits) },
        { label: "سحب", value: signed(-report.cash_withdrawals) },
        { label: "المفروض في الدرج", value: money(report.expected_cash_balance), strong: true },
        ...(closed && report.actual_closing_balance != null
          ? [{ label: "المعدود", value: money(report.actual_closing_balance) }, { label: "الفرق", value: differenceText(report.difference || 0), strong: true }]
          : []),
      ],
    },
    {
      title: "المبيعات",
      rows: [
        { label: "كاش", value: money(report.cash_sales) },
        { label: "بطاقة", value: money(report.card_sales) },
        { label: "إلكتروني", value: money(report.electronic_sales) },
        ...(report.other_sales ? [{ label: "أخرى", value: money(report.other_sales) }] : []),
        { label: "الإجمالي", value: money(report.total_sales), strong: true },
        { label: "المرتجعات", value: signed(-report.total_returns) },
        { label: "عدد الفواتير", value: String(report.sales_count) },
        { label: "متوسط الفاتورة", value: money(report.average_sale) },
        ...(report.total_discounts ? [{ label: "الخصومات", value: money(report.total_discounts) }] : []),
        ...(report.total_tax ? [{ label: "ضريبة ضمن المبيعات", value: money(report.total_tax) }] : []),
        ...(busiest ? [{ label: "أنشط ساعة", value: `${busiest.hour}:00 (${busiest.count})` }] : []),
      ],
    },
  ];
  if (report.performance) {
    result.push({
      title: "الربح",
      rows: [
        { label: "صافي المبيعات بدون ضريبة", value: money(report.performance.net_sales) },
        { label: "الربح قبل المصروفات", value: money(report.performance.profit), strong: true },
        { label: "المصروفات", value: signed(-report.total_expenses) },
        { label: "الربح بعد المصروفات", value: money(report.performance.profit - report.total_expenses), strong: true },
      ],
    });
    if (report.performance.sections.length > 0) result.push({ title: "المبيعات حسب المجال", rows: report.performance.sections.map((row) => ({ label: row.name, value: money(row.sales) })) });
    if (report.performance.top_products.length > 0) result.push({ title: "الأكتر مبيعًا", rows: report.performance.top_products.slice(0, products).map((row) => ({ label: `${row.quantity} × ${row.name}`, value: money(row.sales) })) });
  }
  if (report.movements.length > 0) result.push({ title: "السحب والإيداع", rows: report.movements.map((row) => ({ label: `${row.kind === "deposit" ? "إيداع" : "سحب"}: ${row.reason} (${row.username || "—"})`, value: money(row.amount) })) });
  if (report.expenses.length > 0) result.push({ title: "المصروفات", rows: report.expenses.map((row) => ({ label: `${row.category}: ${row.description}`, value: money(row.amount) })) });
  if (report.cancelled_expenses.length > 0) result.push({ title: "مصروفات ملغية", rows: report.cancelled_expenses.map((row) => ({ label: `${row.category}: ${row.description} (لغاه ${row.cancelled_by || "—"})`, value: money(row.amount) })) });
  if (report.counts.length > 1) result.push({ title: "مرات عدّ الدرج", rows: report.counts.map((row) => ({ label: `${row.created_at.slice(11, 16)} (${row.username || "—"})`, value: money(row.counted) })) });
  return result;
}

function Groups({ report, products = 10 }: { report: Report; products?: number }) {
  return (
    <div className="session-groups">
      {groups(report, products).map((group) => (
        <section key={group.title}>
          <h3>{group.title}</h3>
          <dl>
            {group.rows.map((row, index) => (
              <div key={index} className={row.strong ? "session-strong" : undefined}><dt>{row.label}</dt><dd><bdi dir={/^[+-]/.test(row.value) ? "ltr" : undefined}>{row.value}</bdi></dd></div>
            ))}
          </dl>
        </section>
      ))}
    </div>
  );
}

function Notes({ report }: { report: Report }) {
  return (
    <>
      {report.alerts.length > 0 && (
        <div className="session-alerts">
          <strong>محتاج مراجعة</strong>
          <ul>{report.alerts.map((text) => <li key={text}>{text}</li>)}</ul>
        </div>
      )}
      {report.opening_notes && <p>ملاحظات الفتح: {report.opening_notes}</p>}
      {report.closing_notes && <p>ملاحظات القفل: {report.closing_notes}</p>}
    </>
  );
}

function times(report: Report) {
  return [
    ["الفتح", `${report.opened_at.slice(0, 16)}`, report.opened_by],
    ["القفل", report.closed_at ? report.closed_at.slice(0, 16) : "لسه مفتوحة", report.closed_by],
  ] as const;
}

function PrintedReport({ report, settings, onDone }: { report: Report; settings: ShopSettings; onDone: () => void }) {
  return (
    <PrintPage settings={settings} onDone={onDone}>
      <header>
        <PrintedLogo settings={settings} />
        <div className="invoice-shop">{settings.store_name && <h1>{settings.store_name}</h1>}</div>
        <div className="invoice-title"><h2>تقرير جلسة</h2><p>رقم <strong>{report.session_id}</strong></p></div>
      </header>
      <dl className="invoice-info">
        {times(report).map(([label, time, user]) => (
          <Fragment key={label}>
            <div><dt>{label}</dt><dd><bdi>{time}</bdi></dd></div>
            <div><dt>بواسطة</dt><dd>{user || "—"}</dd></div>
          </Fragment>
        ))}
        <div><dt>المدة</dt><dd>{duration(report.duration_minutes)}</dd></div>
      </dl>
      <Notes report={report} />
      <Groups report={report} products={5} />
      <p className="session-sign">توقيع الكاشير: ....................  توقيع المدير: ....................</p>
    </PrintPage>
  );
}

/** Loads one session and shows its report, ready to print. */
export function SessionReport({ sessionId, onClose }: { sessionId: number; onClose: () => void }) {
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState("");
  const [printing, setPrinting] = useState(false);
  const { settings } = useSettings();

  useEffect(() => {
    api<Report>(`/api/pos/sessions/${sessionId}/report`)
      .then(setReport)
      .catch((err) => setError(err instanceof ApiError ? err.message : "تعذر تحميل تقرير الجلسة"));
  }, [sessionId]);

  const busiest = report ? Math.max(1, ...report.hours.map((row) => row.count)) : 1;
  return (
    <Modal title={`تقرير جلسة #${sessionId}`} onClose={onClose} wide>
      {error && <div className="error" role="alert">{error}</div>}
      {!report && !error && <p>جارٍ التحميل...</p>}
      {report && (
        <div className="session-report">
          <div className="session-head">
            <p>
              {times(report).map(([label, time, user]) => <span key={label}>{label}: <bdi>{time}</bdi>{user ? ` (${user})` : ""} — </span>)}
              المدة: {duration(report.duration_minutes)}
            </p>
            <button className="btn btn-primary" disabled={!settings || printing} onClick={() => setPrinting(true)}>🖨️ طباعة التقرير</button>
          </div>
          <Notes report={report} />
          <Groups report={report} />
          {report.hours.length > 0 && (
            <section>
              <h3>الفواتير حسب الساعة</h3>
              <div className="session-hours">
                {report.hours.map((row) => (
                  <div key={row.hour} title={`${row.count} فاتورة، ${money(row.total)}`}>
                    <span>{row.count}</span><i style={{ height: `${Math.round((row.count / busiest) * 80)}px` }} /><span>{row.hour}:00</span>
                  </div>
                ))}
              </div>
            </section>
          )}
        </div>
      )}
      {printing && report && settings && <PrintedReport report={report} settings={settings} onDone={() => setPrinting(false)} />}
    </Modal>
  );
}
