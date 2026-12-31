import { FormEvent, ReactElement, useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, Cell, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, ApiError } from "../api";
import { differenceText, duration, SessionReport } from "../components/SessionReport";
import { money } from "../constants";
import { activeRange, DateSpan, RANGE_LABELS, Range, rangeDates } from "../dateRanges";

type Totals = {
  sales: number;
  sales_count: number;
  average_sale: number;
  discounts: number;
  discounts_percent: number;
  returns: number;
  returns_count: number;
  returns_percent: number;
  sessions: number;
  closed_sessions: number;
  exact_sessions: number;
  shortage: number;
  surplus: number;
  profit: number | null;
};
type Cashier = {
  username: string;
  sales: number;
  sales_count: number;
  average_sale: number;
  discounts: number;
  discounts_percent: number;
  returns: number;
  returns_percent: number;
  closed_sessions: number;
  shortages: number;
  shortage: number;
  surplus: number;
};
type Session = {
  id: number;
  opened_at: string;
  closed_at: string | null;
  status: string;
  opened_by: string | null;
  closed_by: string | null;
  duration_minutes: number | null;
  sales_count: number;
  total_sales: number;
  difference: number | null;
  closing_notes: string | null;
  flags: string[];
};
type Analysis = {
  totals: Totals;
  previous: (Totals & { date_from: string; date_to: string }) | null;
  over_time: { unit: "day" | "month"; points: { label: string; sales: number; count: number }[] };
  active_days: number;
  hours: { hour: number; count: number; average: number; sales: number }[];
  weekdays: { weekday: number; days: number; average: number }[];
  cashiers: Cashier[];
  sessions: Session[];
  alerts: string[];
};

const WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"];
const BLUE = "#2563eb";
const RED = "#dc2626";
const CHARTED_SESSIONS = 30;

const compact = (value: number) => value.toLocaleString("en-US", { maximumFractionDigits: 0 });

function Delta({ now, before, moreIsGood }: { now: number; before: number; moreIsGood?: boolean }) {
  if (!before) return <>قبلها: {money(before)}</>;
  const change = Math.round(((now - before) / before) * 100);
  const tone = !change || moreIsGood === undefined ? "" : change > 0 === moreIsGood ? "good" : "bad";
  return <><span className={`pa-delta ${tone}`}>{change ? `${change > 0 ? "▲" : "▼"} ${Math.abs(change)}%` : "زي ما هي"}</span> (قبلها {money(before)})</>;
}

type Point = { title: string; lines: string[] };
function ChartTooltip({ active, payload }: { active?: boolean; payload?: { payload: Point }[] }) {
  const point = active ? payload?.[0]?.payload : null;
  return point ? <div className="pa-tooltip"><strong>{point.title}</strong>{point.lines.map((line) => <span key={line}>{line}</span>)}</div> : null;
}

function Columns<T extends Point & { label: string; value: number }>({ data, height = 240, children }: { data: T[]; height?: number; children?: ReactElement[] }) {
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={data} margin={{ top: 8, right: 8, left: 8, bottom: 0 }} barCategoryGap="20%">
        <CartesianGrid stroke="#e2e8f0" vertical={false} />
        <XAxis dataKey="label" tick={{ fontSize: 12, fill: "#475569" }} tickLine={false} axisLine={{ stroke: "#cbd5e1" }} minTickGap={8} />
        <YAxis tick={{ fontSize: 12, fill: "#475569" }} tickLine={false} axisLine={false} width={56} tickFormatter={compact} />
        <Tooltip content={<ChartTooltip />} cursor={{ fill: "#f1f5f9" }} />
        {children}
        <Bar dataKey="value" maxBarSize={36} radius={[4, 4, 0, 0]} isAnimationActive={false}>
          {data.map((row) => <Cell key={row.title} fill={row.value < 0 ? RED : BLUE} />)}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  );
}

export function PosAnalysisPage() {
  const [data, setData] = useState<Analysis | null>(null);
  const [span, setSpan] = useState<DateSpan>(() => rangeDates("month"));
  const [draft, setDraft] = useState<DateSpan>(span);
  const [error, setError] = useState("");
  const [reportId, setReportId] = useState<number | null>(null);

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams();
    if (span.dateFrom) params.set("date_from", span.dateFrom);
    if (span.dateTo) params.set("date_to", span.dateTo);
    setError("");
    api<Analysis>(`/api/analytics/pos?${params.toString()}`)
      .then((next) => { if (active) setData(next); })
      .catch((err) => { if (active) { setData(null); setError(err instanceof ApiError ? err.message : "تعذر تحميل التحليل."); } });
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

  const range = activeRange(span);
  return (
    <div>
      <div className="page-head"><h1>تحليل نقاط البيع</h1></div>
      <form className="panel invoices-filters" onSubmit={(event: FormEvent) => { event.preventDefault(); applySpan(draft); }} aria-label="فترة التحليل">
        <div className="invoices-ranges" role="group" aria-label="الفترة">
          {(Object.keys(RANGE_LABELS) as Range[]).map((key) => (
            <button key={key} type="button" className={`btn btn-small ${range === key ? "btn-primary" : "btn-muted"}`} onClick={() => applySpan(rangeDates(key))}>{RANGE_LABELS[key]}</button>
          ))}
        </div>
        <div className="invoices-fields">
          <label>من
            <input type="date" value={draft.dateFrom} max={draft.dateTo || undefined} onChange={(event) => setDraft({ ...draft, dateFrom: event.target.value })} />
          </label>
          <label>إلى
            <input type="date" value={draft.dateTo} min={draft.dateFrom || undefined} onChange={(event) => setDraft({ ...draft, dateTo: event.target.value })} />
          </label>
          <div className="invoices-buttons"><button className="btn btn-primary" type="submit">عرض</button></div>
        </div>
      </form>
      {error && <div className="error" role="alert">{error}</div>}
      {!data && !error && <p>جارٍ التحميل...</p>}
      {data && <Results data={data} onOpen={setReportId} />}
      {reportId !== null && <SessionReport key={reportId} sessionId={reportId} onClose={() => setReportId(null)} />}
    </div>
  );
}

function Results({ data, onOpen }: { data: Analysis; onOpen: (id: number) => void }) {
  const { totals, previous } = data;
  if (!totals.sales_count && !data.sessions.length && !totals.returns_count) return <p className="panel muted">لا توجد جلسات أو مبيعات في هذه الفترة.</p>;

  const monthly = data.over_time.unit === "month";
  const time = data.over_time.points.map((point) => {
    const [year, month, day] = point.label.split("-");
    return {
      label: monthly ? `${month}/${year}` : `${Number(day)}/${Number(month)}`,
      value: point.sales,
      title: monthly ? `${month}/${year}` : `${WEEKDAYS[(new Date(Number(year), Number(month) - 1, Number(day)).getDay() + 6) % 7]} ${Number(day)}/${Number(month)}`,
      lines: [`المبيعات: ${money(point.sales)}`, `الفواتير: ${point.count}`],
    };
  });
  const hours = data.hours.map((row) => ({ label: `${row.hour}:00`, value: row.average, title: `من ${row.hour}:00 لـ ${(row.hour + 1) % 24}:00`, lines: [`متوسط الفواتير في اليوم: ${row.average}`, `إجمالي الفواتير: ${row.count}`, `المبيعات: ${money(row.sales)}`] }));
  const weekdays = data.weekdays.map((row) => ({ label: WEEKDAYS[row.weekday], value: row.average, title: WEEKDAYS[row.weekday], lines: [`متوسط اليوم: ${money(row.average)}`, `محسوب من ${row.days} يوم`] }));
  const drawers = data.sessions.filter((row) => row.status === "CLOSED").slice(0, CHARTED_SESSIONS).reverse()
    .map((row) => ({ label: `#${row.id}`, value: row.difference || 0, title: `جلسة #${row.id}`, lines: [differenceText(row.difference || 0), `قفلها: ${row.closed_by || "—"}`, (row.closed_at || "").slice(0, 16)] }));
  const busiest = data.hours.length ? data.hours.reduce((best, row) => (row.count > best.count ? row : best)) : null;
  const bestDay = data.weekdays.length > 1 ? data.weekdays.reduce((best, row) => (row.average > best.average ? row : best)) : null;

  return (
    <>
      {previous && <p className="hint">المقارنة بالفترة اللي قبلها بنفس الطول: من <bdi>{previous.date_from}</bdi> لـ <bdi>{previous.date_to}</bdi>.</p>}
      <div className="cards pa-cards">
        <div className="card"><span>المبيعات (بالضريبة)</span><strong>{money(totals.sales)}</strong><small>{previous ? <Delta now={totals.sales} before={previous.sales} moreIsGood /> : `${data.active_days} يوم فيه بيع`}</small></div>
        {totals.profit !== null && <div className="card"><span>الربح قبل المصروفات</span><strong>{money(totals.profit)}</strong><small>{previous && previous.profit !== null ? <Delta now={totals.profit} before={previous.profit} moreIsGood /> : "بدون ضريبة وبعد المرتجعات"}</small></div>}
        <div className="card"><span>الفواتير</span><strong>{totals.sales_count}</strong><small>{previous ? <>قبلها {previous.sales_count}</> : `${totals.sessions} جلسة`}</small></div>
        <div className="card"><span>متوسط الفاتورة</span><strong>{money(totals.average_sale)}</strong><small>{previous && <Delta now={totals.average_sale} before={previous.average_sale} moreIsGood />}</small></div>
        <div className="card"><span>عجز الدرج</span><strong>{money(totals.shortage)}</strong><small>{totals.surplus ? `وزيادة ${money(totals.surplus)}` : "ومفيش زيادة"}{previous && ` (العجز قبلها ${money(previous.shortage)})`}</small></div>
        <div className="card"><span>جلسات درجها مظبوط</span><strong>{totals.exact_sessions} من {totals.closed_sessions}</strong><small>{previous && `قبلها ${previous.exact_sessions} من ${previous.closed_sessions}`}</small></div>
        <div className="card"><span>المرتجعات</span><strong>{money(totals.returns)}</strong><small>{totals.returns_percent}% من المبيعات{previous && ` (قبلها ${previous.returns_percent}%)`}</small></div>
        <div className="card"><span>الخصومات</span><strong>{money(totals.discounts)}</strong><small>{totals.discounts_percent}% من المبيعات قبل الخصم{previous && ` (قبلها ${previous.discounts_percent}%)`}</small></div>
      </div>

      {data.alerts.length > 0 && (
        <div className="session-alerts pa-alerts">
          <strong>⚠️ محتاج مراجعة</strong>
          <ul>{data.alerts.map((text) => <li key={text}>{text}</li>)}</ul>
        </div>
      )}

      {time.length > 1 && (
        <section className="panel pa-panel">
          <h2>{monthly ? "المبيعات كل شهر" : "المبيعات كل يوم"}</h2>
          <p className="hint">{bestDay ? `أقوى يوم في الأسبوع: ${WEEKDAYS[bestDay.weekday]}، بمتوسط ${money(bestDay.average)}` : "بالضريبة وبعد الخصم"}</p>
          <Columns data={time} />
        </section>
      )}
      <div className="charts">
        {hours.length > 0 && (
          <section className="panel pa-panel">
            <h2>ساعات الذروة</h2>
            <p className="hint">متوسط عدد الفواتير في الساعة{busiest && `. الأنشط من ${busiest.hour}:00 لـ ${(busiest.hour + 1) % 24}:00`}</p>
            <Columns data={hours} />
          </section>
        )}
        {weekdays.length > 0 && (
          <section className="panel pa-panel">
            <h2>أيام الأسبوع</h2>
            <p className="hint">متوسط مبيعات اليوم الواحد</p>
            <Columns data={weekdays} />
          </section>
        )}
      </div>

      <section className="panel pa-panel">
        <h2>أداء الكاشير</h2>
        <p className="hint">العجز بيتحسب على اللي قفل الجلسة. الأرقام صح بس لو كل واحد بيدخل بحسابه.</p>
        <div className="table-wrap">
          <table>
            <thead><tr><th>الكاشير</th><th>المبيعات</th><th>الفواتير</th><th>متوسط الفاتورة</th><th>الخصومات</th><th>المرتجعات</th><th>جلسات قفلها</th><th>جلسات بعجز</th><th>العجز</th><th>الزيادة</th></tr></thead>
            <tbody>
              {data.cashiers.map((row) => (
                <tr key={row.username}>
                  <td><strong>{row.username}</strong></td>
                  <td>{money(row.sales)}</td>
                  <td>{row.sales_count}</td>
                  <td>{money(row.average_sale)}</td>
                  <td>{money(row.discounts)} ({row.discounts_percent}%)</td>
                  <td>{money(row.returns)} ({row.returns_percent}%)</td>
                  <td>{row.closed_sessions}</td>
                  <td>{row.shortages}</td>
                  <td className={row.shortage ? "pa-short" : undefined}>{money(row.shortage)}</td>
                  <td>{money(row.surplus)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {drawers.length > 0 && (
        <section className="panel pa-panel">
          <h2>فرق الدرج في كل جلسة</h2>
          <p className="hint">
            <span className="pa-legend"><i style={{ background: RED }} />عجز (تحت الخط)</span>
            <span className="pa-legend"><i style={{ background: BLUE }} />زيادة (فوق الخط)</span>
            {drawers.length === CHARTED_SESSIONS && `آخر ${CHARTED_SESSIONS} جلسة مقفولة`}
          </p>
          <Columns data={drawers} height={200}>{[<ReferenceLine key="zero" y={0} stroke="#64748b" />]}</Columns>
        </section>
      )}

      <section className="panel pa-panel">
        <h2>الجلسات</h2>
        <p className="hint">اضغط على "التقرير" تشوف تفاصيل الجلسة.</p>
        <div className="table-wrap pa-sessions">
          <table>
            <thead><tr><th>الرقم</th><th>الفتح</th><th>القفل</th><th>المدة</th><th>الفواتير</th><th>المبيعات</th><th>الدرج</th><th>ملاحظات</th><th></th></tr></thead>
            <tbody>
              {data.sessions.map((row) => (
                <tr key={row.id}>
                  <td>{row.id}</td>
                  <td><bdi>{row.opened_at.slice(0, 16)}</bdi><br />{row.opened_by || "—"}</td>
                  <td>{row.closed_at ? <><bdi>{row.closed_at.slice(0, 16)}</bdi><br />{row.closed_by || "—"}</> : "لسه مفتوحة"}</td>
                  <td>{duration(row.duration_minutes)}</td>
                  <td>{row.sales_count}</td>
                  <td>{money(row.total_sales)}</td>
                  <td className={row.difference ? (row.difference < 0 ? "pa-short" : "pa-over") : undefined}>{row.difference === null ? "—" : differenceText(row.difference)}</td>
                  <td><div className="pa-flags" title={row.closing_notes || undefined}>{row.flags.filter((flag) => flag !== "عجز" && flag !== "زيادة").map((flag) => <span key={flag} className="badge badge-warning">{flag}</span>)}</div></td>
                  <td><button className="btn btn-muted btn-small" onClick={() => onOpen(row.id)}>التقرير</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
