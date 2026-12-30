import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { Modal } from "../components/Modal";
import { money } from "../constants";
import { activeRange, DateSpan, isoDay, RANGE_LABELS, Range, rangeDates } from "../dateRanges";

type Investor = {
  id: number;
  name: string;
  phone: string;
  notes: string;
  profit_percent: number;
  deposit: number;
  capital_return: number;
  profit_payment: number;
  goods_in: number;
  adjustments: number;
  goods_now: number;
  net_sales: number;
  net_cogs: number;
  profit: number;
  investor_profit: number;
  shop_profit: number;
  capital_cash: number;
  profit_due: number;
  total_due: number;
};
type Period = { net_sales: number; net_cogs: number; profit: number; investor_profit: number };
type ProductRow = Period & { id: number; sku: string; name: string; stock: number; goods_now: number; sold: number };
type Entry = { id: number; kind: EntryKind; amount: number; entry_date: string; notes: string };
type Details = { account: Investor; period: Period; products: ProductRow[]; entries: Entry[] };
type EntryKind = "deposit" | "profit_payment" | "capital_return";

const ENTRY_LABELS: Record<EntryKind, string> = { deposit: "دفع لك فلوس", profit_payment: "سلّمته أرباح", capital_return: "رجّعت له من رأس المال" };

function message(err: unknown, fallback: string) {
  return err instanceof ApiError ? err.message : fallback;
}

export function InvestorsPage() {
  const [investors, setInvestors] = useState<Investor[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [details, setDetails] = useState<Details | null>(null);
  const [span, setSpan] = useState<DateSpan>(() => rangeDates("all"));
  const [editing, setEditing] = useState<Investor | "new" | null>(null);
  const [entryOpen, setEntryOpen] = useState(false);
  const [version, setVersion] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    api<Investor[]>("/api/investors").then(setInvestors).catch((err) => setError(message(err, "تعذر تحميل الممولين.")));
  }, [version]);

  useEffect(() => {
    if (selectedId === null) { setDetails(null); return; }
    let active = true;
    const params = new URLSearchParams();
    if (span.dateFrom) params.set("date_from", span.dateFrom);
    if (span.dateTo) params.set("date_to", span.dateTo);
    api<Details>(`/api/investors/${selectedId}?${params.toString()}`)
      .then((next) => { if (active) { setDetails(next); setError(""); } })
      .catch((err) => { if (active) setError(message(err, "تعذر تحميل حساب الممول.")); });
    return () => { active = false; };
  }, [selectedId, span, version]);

  async function remove(path: string, question: string, after?: () => void) {
    if (!window.confirm(question)) return;
    try {
      await api(path, { method: "DELETE" });
      setError("");
      after?.();
      setVersion((value) => value + 1);
    } catch (err) {
      setError(message(err, "تعذر الحذف."));
    }
  }

  const account = details?.account;
  const range = activeRange(span);
  const cards: Array<[string, string, boolean?]> = account ? [
    ["دفع", money(account.deposit)],
    ["اشتريت له بضاعة بـ", money(account.goods_in)],
    ["بضاعته في المحل (بالتكلفة)", money(account.goods_now)],
    ["كاش من فلوسه", money(account.capital_cash)],
    ["مبيعات بضاعته", money(account.net_sales)],
    ["تكلفة اللي اتباع", money(account.net_cogs)],
    ["الربح", money(account.profit)],
    [`نصيبه من الربح`, money(account.investor_profit)],
    ["نصيبك من الربح", money(account.shop_profit)],
    ["سلّمته أرباح", money(account.profit_payment)],
    ["أرباح لسه ليه", money(account.profit_due), true],
    ["إجمالي حسابه (كاش + بضاعة + أرباح)", money(account.total_due), true],
  ] : [];

  return (
    <div>
      <div className="page-head">
        <h1>الممولين</h1>
        <button className="btn btn-primary" onClick={() => setEditing("new")}>+ إضافة ممول</button>
      </div>
      {error && <div className="error" role="alert">{error}</div>}
      <section className="panel report-panel">
        <div className="table-wrap">
          <table>
            <thead><tr><th>الممول</th><th>نسبته من الربح</th><th>دفع</th><th>بضاعته في المحل</th><th>المبيعات</th><th>الربح</th><th>نصيبه</th><th>أرباح لسه ليه</th></tr></thead>
            <tbody>
              {investors.map((row) => (
                <tr key={row.id} className={`clickable ${row.id === selectedId ? "selected" : ""}`} onClick={() => setSelectedId(row.id)}>
                  <td><button type="button" className="link-button">{row.name}</button></td><td>{row.profit_percent}%</td><td>{money(row.deposit)}</td><td>{money(row.goods_now)}</td><td>{money(row.net_sales)}</td><td>{money(row.profit)}</td><td>{money(row.investor_profit)}</td><td>{money(row.profit_due)}</td>
                </tr>
              ))}
              {investors.length === 0 && <tr><td colSpan={8} className="muted">لسه مفيش ممولين. ضيف الممول، وبعدها اختاره في صفحة المنتج اللي اتشرى بفلوسه.</td></tr>}
            </tbody>
          </table>
        </div>
      </section>

      {account && details && (
        <>
          <div className="page-head">
            <h2>حساب {account.name}</h2>
            <div className="actions">
              <button className="btn btn-green" onClick={() => setEntryOpen(true)}>+ تسجيل فلوس</button>
              <button className="btn btn-muted" onClick={() => setEditing(account)}>تعديل البيانات</button>
              <button className="btn btn-danger" onClick={() => remove(`/api/investors/${account.id}`, `حذف الممول «${account.name}»؟`, () => setSelectedId(null))}>حذف</button>
            </div>
          </div>
          {account.capital_cash < 0 && <div className="note">البضاعة المسجلة عليه أكتر من فلوسه بـ {money(-account.capital_cash)}. سجّل الفلوس اللي دفعها، أو راجع المنتجات.</div>}
          {account.adjustments !== 0 && <div className="note">فيه تعديلات كمية بقيمة {money(account.adjustments)} (جرد أو تصحيح). مش بتغيّر إجمالي حسابه.</div>}
          <div className="cards">{cards.map(([label, value, due]) => <div className={`card ${due ? "investor-due" : ""}`} key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>

          <section className="panel report-panel">
            <h2>منتجاته ومبيعاتها</h2>
            <div className="toolbar">
              <div className="invoices-ranges" role="group" aria-label="الفترة">
                {(Object.keys(RANGE_LABELS) as Range[]).map((key) => (
                  <button key={key} type="button" className={`btn btn-small ${range === key ? "btn-primary" : "btn-muted"}`} onClick={() => setSpan(rangeDates(key))}>{RANGE_LABELS[key]}</button>
                ))}
              </div>
              <label>من <input type="date" value={span.dateFrom} max={span.dateTo || undefined} onChange={(event) => setSpan({ ...span, dateFrom: event.target.value })} /></label>
              <label>إلى <input type="date" value={span.dateTo} min={span.dateFrom || undefined} onChange={(event) => setSpan({ ...span, dateTo: event.target.value })} /></label>
            </div>
            <p className="hint">الفترة بتغيّر أعمدة المبيعات بس. الكمية والبضاعة هما الموجود دلوقتي.</p>
            <div className="table-wrap">
              <table>
                <thead><tr><th>المنتج</th><th>الكمية الموجودة</th><th>قيمتها بالتكلفة</th><th>اتباع (قطعة)</th><th>المبيعات</th><th>التكلفة</th><th>الربح</th><th>نصيبه</th></tr></thead>
                <tbody>
                  {details.products.map((row) => (
                    <tr key={row.id}><td>{row.name}</td><td>{row.stock}</td><td>{money(row.goods_now)}</td><td>{row.sold}</td><td>{money(row.net_sales)}</td><td>{money(row.net_cogs)}</td><td>{money(row.profit)}</td><td>{money(row.investor_profit)}</td></tr>
                  ))}
                  {details.products.length === 0
                    ? <tr><td colSpan={8} className="muted">مفيش منتجات عليه. افتح المنتج من صفحة المخزون واختار اسمه في «اتشرى بفلوس مين؟».</td></tr>
                    : <tr className="totals-row"><td colSpan={4}>إجمالي الفترة</td><td>{money(details.period.net_sales)}</td><td>{money(details.period.net_cogs)}</td><td>{money(details.period.profit)}</td><td>{money(details.period.investor_profit)}</td></tr>}
                </tbody>
              </table>
            </div>
          </section>

          <section className="panel">
            <h2>حركة الفلوس</h2>
            <div className="table-wrap">
              <table>
                <thead><tr><th>التاريخ</th><th>الحركة</th><th>المبلغ</th><th>ملاحظات</th><th></th></tr></thead>
                <tbody>
                  {details.entries.map((entry) => (
                    <tr key={entry.id}>
                      <td>{entry.entry_date}</td><td>{ENTRY_LABELS[entry.kind]}</td><td>{money(entry.amount)}</td><td>{entry.notes || "—"}</td>
                      <td><button className="btn btn-danger btn-small" onClick={() => remove(`/api/investors/${account.id}/entries/${entry.id}`, `حذف حركة «${ENTRY_LABELS[entry.kind]}» بمبلغ ${money(entry.amount)}؟`)}>حذف</button></td>
                    </tr>
                  ))}
                  {details.entries.length === 0 && <tr><td colSpan={5} className="muted">لسه مفيش حركات. سجّل المبلغ اللي دفعه.</td></tr>}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {editing && (
        <InvestorDialog
          investor={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={(id) => { setEditing(null); setSelectedId(id); setVersion((value) => value + 1); }}
        />
      )}
      {entryOpen && account && (
        <EntryDialog account={account} onClose={() => setEntryOpen(false)} onSaved={() => { setEntryOpen(false); setVersion((value) => value + 1); }} />
      )}
    </div>
  );
}

function InvestorDialog({ investor, onClose, onSaved }: { investor: Investor | null; onClose: () => void; onSaved: (id: number) => void }) {
  const [name, setName] = useState(investor?.name ?? "");
  const [phone, setPhone] = useState(investor?.phone ?? "");
  const [percent, setPercent] = useState(investor ? String(investor.profit_percent) : "50");
  const [notes, setNotes] = useState(investor?.notes ?? "");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    try {
      const saved = await api<{ id: number }>(investor ? `/api/investors/${investor.id}` : "/api/investors", {
        method: investor ? "PUT" : "POST",
        body: JSON.stringify({ name, phone, notes, profit_percent: percent }),
      });
      onSaved(saved.id);
    } catch (err) {
      setError(message(err, "تعذر حفظ الممول."));
      setBusy(false);
    }
  }

  return (
    <Modal title={investor ? `تعديل «${investor.name}»` : "إضافة ممول"} onClose={onClose}>
      <form className="form-grid" onSubmit={submit}>
        {error && <div className="error" role="alert">{error}</div>}
        <label>الاسم *<input value={name} autoFocus maxLength={80} onChange={(event) => setName(event.target.value)} /></label>
        <label>نسبته من الربح % *<input value={percent} dir="ltr" inputMode="decimal" onChange={(event) => setPercent(event.target.value)} />
          <span className="field-hint">{investor ? "النسبة الجديدة للمبيعات الجاية بس. القديمة هتفضل بنسبتها." : "الباقي نصيبك إنت."}</span>
        </label>
        <label>التليفون<input value={phone} dir="ltr" maxLength={40} onChange={(event) => setPhone(event.target.value)} /></label>
        <label>ملاحظات<input value={notes} maxLength={300} onChange={(event) => setNotes(event.target.value)} /></label>
        <button className="btn btn-primary" type="submit" disabled={busy}>حفظ الممول</button>
      </form>
    </Modal>
  );
}

function EntryDialog({ account, onClose, onSaved }: { account: Investor; onClose: () => void; onSaved: () => void }) {
  const [kind, setKind] = useState<EntryKind>("deposit");
  const [amount, setAmount] = useState("");
  const [day, setDay] = useState(() => isoDay(new Date()));
  const [notes, setNotes] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const available = kind === "profit_payment" ? account.profit_due : kind === "capital_return" ? account.capital_cash : null;
    if (available !== null && Number(amount) > available && !window.confirm(`المبلغ أكتر من المتاح (${money(available)}). تسجّله برضه؟`)) return;
    setBusy(true);
    try {
      await api(`/api/investors/${account.id}/entries`, { method: "POST", body: JSON.stringify({ kind, amount, entry_date: day, notes }) });
      onSaved();
    } catch (err) {
      setError(message(err, "تعذر تسجيل الحركة."));
      setBusy(false);
    }
  }

  return (
    <Modal title={`تسجيل فلوس: ${account.name}`} onClose={onClose}>
      <form className="form-grid" onSubmit={submit}>
        {error && <div className="error" role="alert">{error}</div>}
        <label>نوع الحركة
          <select value={kind} onChange={(event) => setKind(event.target.value as EntryKind)}>
            {(Object.keys(ENTRY_LABELS) as EntryKind[]).map((key) => <option key={key} value={key}>{ENTRY_LABELS[key]}</option>)}
          </select>
        </label>
        <label>المبلغ *<input value={amount} dir="ltr" inputMode="decimal" onChange={(event) => setAmount(event.target.value)} /></label>
        <label>التاريخ<input type="date" value={day} onChange={(event) => setDay(event.target.value)} /></label>
        <label>ملاحظات<input value={notes} maxLength={300} onChange={(event) => setNotes(event.target.value)} /></label>
        <p className="hint">الحركة دي بتتسجل في حساب الممول بس، ومش بتأثر على درج الكاشير.</p>
        <button className="btn btn-primary" type="submit" disabled={busy}>حفظ الحركة</button>
      </form>
    </Modal>
  );
}
