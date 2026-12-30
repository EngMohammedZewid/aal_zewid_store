import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { money } from "../constants";
import { Modal } from "./Modal";
import { differenceText } from "./SessionReport";

const messageOf = (error: unknown, fallback: string) => (error instanceof ApiError ? error.message : fallback);
const post = <T,>(path: string, body: object) => api<T>(path, { method: "POST", body: JSON.stringify(body) });

/** Opens a session. An amount different from the last closing asks for a second confirmation. */
export function OpenSessionDialog({ onClose, onOpened }: { onClose: () => void; onOpened: () => void }) {
  const [balance, setBalance] = useState("");
  const [notes, setNotes] = useState("");
  const [previous, setPrevious] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await post<{ ok: boolean; previous_closing?: number }>("/api/pos/session", { opening_balance: Number(balance), notes, confirmed: previous !== null });
      if (result.ok) onOpened();
      else setPrevious(result.previous_closing ?? 0);
    } catch (err) {
      setError(messageOf(err, "تعذر فتح الجلسة"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="فتح جلسة الكاشير" onClose={onClose}>
      <form className="form-grid" onSubmit={submit}>
        <label>الرصيد الافتتاحي<input name="opening_balance" type="number" step="0.01" min="0" required value={balance} onChange={(event) => { setBalance(event.target.value); setPrevious(null); }} /></label>
        <label>ملاحظات<textarea name="notes" value={notes} onChange={(event) => setNotes(event.target.value)} /></label>
        {error && <div className="error" role="alert">{error}</div>}
        {previous !== null && <div className="note" role="alert">آخر جلسة اتقفلت على {money(previous)}، وإنت كاتب {money(Number(balance))}. عدّ الدرج تاني، ولو الرقم صح اكتب السبب في الملاحظات وأكّد.</div>}
        <button className="btn btn-green" type="submit" disabled={busy}>{previous !== null ? "تأكيد الفتح" : "فتح"}</button>
      </form>
    </Modal>
  );
}

/** The drawer is counted first. The difference shows afterwards and needs a reason. */
export function CloseSessionDialog({ onClose, onClosed }: { onClose: () => void; onClosed: () => void }) {
  const [counted, setCounted] = useState("");
  const [notes, setNotes] = useState("");
  const [difference, setDifference] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await post<{ ok: boolean; difference: number }>("/api/pos/session/close", { actual_balance: Number(counted), notes });
      if (result.ok) onClosed();
      else setDifference(result.difference);
    } catch (err) {
      setError(messageOf(err, "تعذر إغلاق الجلسة"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="إغلاق جلسة الكاشير" onClose={onClose}>
      <p>عدّ الفلوس الكاش اللي في الدرج واكتب المبلغ. البرنامج هيقارنه بحركة الجلسة.</p>
      <form className="form-grid" onSubmit={submit}>
        <label>الرصيد الفعلي في الدرج<input name="actual_balance" type="number" step="0.01" min="0" required value={counted} onChange={(event) => { setCounted(event.target.value); setDifference(null); }} /></label>
        <label>{difference !== null ? "سبب الفرق (مطلوب)" : "ملاحظات"}<textarea name="notes" required={difference !== null} value={notes} onChange={(event) => setNotes(event.target.value)} /></label>
        {error && <div className="error" role="alert">{error}</div>}
        {difference !== null && <div className="error" role="alert">فيه {differenceText(difference)}. عدّ الدرج تاني، ولو الرقم صح اكتب السبب واقفل. كل مرة عدّ بتتسجل في التقرير.</div>}
        <button className="btn btn-danger" type="submit" disabled={busy}>إغلاق الجلسة</button>
      </form>
    </Modal>
  );
}

type Movement = { id: number; kind: string; amount: number; reason: string; created_at: string; username: string | null };

/** Money the owner takes from the drawer or adds to it. */
export function CashMovementDialog({ onClose }: { onClose: () => void }) {
  const [movements, setMovements] = useState<Movement[]>([]);
  const [kind, setKind] = useState("withdrawal");
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = () => api<Movement[]>("/api/pos/session/movements").then(setMovements).catch((err) => setError(messageOf(err, "تعذر تحميل الحركات")));
  useEffect(() => { load(); }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await post("/api/pos/session/movements", { kind, amount: Number(amount), reason });
      setAmount("");
      setReason("");
      await load();
    } catch (err) {
      setError(messageOf(err, "تعذر تسجيل الحركة"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="سحب / إيداع في الدرج" onClose={onClose}>
      <p className="hint">لفلوس صاحب المحل أو الفكة، ومش بتتحسب مصروف. الحركة مش بتتمسح: لو غلطت، سجّل حركة عكسها بنفس المبلغ.</p>
      <form className="form-grid" onSubmit={submit}>
        <label>النوع
          <select name="kind" value={kind} onChange={(event) => setKind(event.target.value)}><option value="withdrawal">سحب من الدرج</option><option value="deposit">إيداع في الدرج</option></select>
        </label>
        <label>المبلغ<input name="amount" type="number" step="0.01" min="0.01" required value={amount} onChange={(event) => setAmount(event.target.value)} /></label>
        <label>السبب<input name="reason" required value={reason} onChange={(event) => setReason(event.target.value)} /></label>
        {error && <div className="error" role="alert">{error}</div>}
        <button className="btn btn-primary" type="submit" disabled={busy}>تسجيل الحركة</button>
      </form>
      {movements.length > 0 && (
        <table>
          <thead><tr><th>الوقت</th><th>النوع</th><th>المبلغ</th><th>السبب</th><th>المستخدم</th></tr></thead>
          <tbody>{movements.map((row) => <tr key={row.id}><td>{row.created_at.slice(11, 16)}</td><td>{row.kind === "deposit" ? "إيداع" : "سحب"}</td><td>{money(row.amount)}</td><td>{row.reason}</td><td>{row.username || "—"}</td></tr>)}</tbody>
        </table>
      )}
    </Modal>
  );
}
