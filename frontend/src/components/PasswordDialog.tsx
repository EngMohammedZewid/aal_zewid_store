import { FormEvent, useState } from "react";
import { api, ApiError, User } from "../api";
import { Modal } from "./Modal";

/** Without a target, changes the signed-in user's own password and asks for the current one. */
export function PasswordDialog({ target, onClose, onSaved }: { target?: User; onClose: () => void; onSaved: (message: string) => void }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (next !== confirm) {
      setError("كلمتا المرور الجديدتان غير متطابقتين.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      if (target) await api(`/api/users/${target.id}`, { method: "PUT", body: JSON.stringify({ password: next }) });
      else await api("/api/auth/password", { method: "POST", body: JSON.stringify({ current_password: current, new_password: next }) });
      onSaved(target ? `تم تغيير كلمة مرور «${target.username}». سيحتاج إلى تسجيل الدخول من جديد.` : "تم تغيير كلمة المرور.");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر تغيير كلمة المرور.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={target ? `تغيير كلمة مرور «${target.username}»` : "تغيير كلمة المرور"} onClose={onClose}>
      <form className="form-grid" onSubmit={save}>
        {error && <div className="error" role="alert">{error}</div>}
        {!target && <label>كلمة المرور الحالية<input type="password" autoComplete="current-password" value={current} onChange={(event) => setCurrent(event.target.value)} required autoFocus /></label>}
        <label>كلمة المرور الجديدة<input type="password" autoComplete="new-password" value={next} onChange={(event) => setNext(event.target.value)} required /></label>
        <label>تأكيد كلمة المرور الجديدة<input type="password" autoComplete="new-password" value={confirm} onChange={(event) => setConfirm(event.target.value)} required /></label>
        <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? "جارٍ الحفظ…" : "حفظ كلمة المرور"}</button>
      </form>
    </Modal>
  );
}
