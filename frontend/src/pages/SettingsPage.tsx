import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { useBranding } from "../branding";
import { LogoSettings } from "../components/LogoSettings";
import { ShopSettings, useSettings } from "../settings";

type BackupStatus = { enabled: boolean; directory: string | null; extra_directory: string | null; last_backup_at: string | null; count: number; error: string | null };

export function SettingsPage() {
  const { settings, reload } = useSettings();
  const { reload: reloadBranding } = useBranding();
  const [form, setForm] = useState<ShopSettings | null>(null);
  const [backup, setBackup] = useState<BackupStatus | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => { if (settings) setForm(settings); }, [settings]);
  useEffect(() => { api<BackupStatus>("/api/backups").then(setBackup).catch(() => setBackup(null)); }, []);

  function set<K extends keyof ShopSettings>(key: K, value: ShopSettings[K]) {
    setForm((current) => (current ? { ...current, [key]: value } : current));
    setNotice("");
  }

  async function run(action: () => Promise<string>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      setNotice(await action());
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "حدث خطأ.");
    } finally {
      setBusy(false);
    }
  }

  function save(event: FormEvent) {
    event.preventDefault();
    run(async () => {
      await api("/api/settings", { method: "PUT", body: JSON.stringify(form) });
      await Promise.all([reload(), reloadBranding()]);
      return "تم حفظ الإعدادات.";
    });
  }

  function backUpNow() {
    run(async () => {
      setBackup(await api<BackupStatus>("/api/backups", { method: "POST" }));
      return "تم إنشاء النسخة الاحتياطية.";
    });
  }

  return (
    <div>
      <div className="page-head"><h1>الإعدادات</h1></div>
      {error && <div className="error" role="alert">{error}</div>}
      {notice && <div className="success" role="status">{notice}</div>}
      {form && (
        <form className="panel form-grid settings-form" onSubmit={save}>
          <h2>اسم البرنامج</h2>
          <label>الاسم
            <input value={form.app_name} maxLength={40} onChange={(event) => set("app_name", event.target.value)} />
            <span className="field-hint">بيظهر فوق القائمة، وفي صفحة الدخول، وعنوان المتصفح. لو سبته فاضي بيرجع "إدارة المتجر".</span>
          </label>
          <label>الجملة اللي تحت الاسم
            <input value={form.app_tagline} maxLength={60} onChange={(event) => set("app_tagline", event.target.value)} />
            <span className="field-hint">سيبها فاضية لو مش عايزها تظهر.</span>
          </label>
          <h2>الضريبة</h2>
          <label>نسبة الضريبة %
            <input value={form.tax_percent} dir="ltr" inputMode="decimal" onChange={(event) => set("tax_percent", event.target.value)} required />
            <span className="field-hint">تُضاف فوق سعر البيع في الفواتير الجديدة فقط. اكتب 0 لو أسعارك شاملة الضريبة أو غير مسجّل.</span>
          </label>
          <h2>الفاتورة المطبوعة</h2>
          <label>اسم المحل على الفاتورة<input value={form.store_name} maxLength={80} onChange={(event) => set("store_name", event.target.value)} /></label>
          <label>العنوان<input value={form.store_address} maxLength={160} onChange={(event) => set("store_address", event.target.value)} /></label>
          <label>التليفون<input value={form.store_phone} maxLength={40} dir="ltr" onChange={(event) => set("store_phone", event.target.value)} /></label>
          <label>رسالة آخر الفاتورة<input value={form.receipt_footer} maxLength={200} onChange={(event) => set("receipt_footer", event.target.value)} /></label>
          <label>ورق الطابعة
            <select value={form.receipt_paper} onChange={(event) => set("receipt_paper", event.target.value as ShopSettings["receipt_paper"])}>
              <option value="80">إيصالات 80 مم</option>
              <option value="58">إيصالات 58 مم</option>
              <option value="A5">A5 (نص ورقة A4)</option>
              <option value="A4">A4</option>
            </select>
          </label>
          <label className="settings-check">
            <input type="checkbox" checked={form.receipt_logo === "1"} onChange={(event) => set("receipt_logo", event.target.checked ? "1" : "0")} />
            اطبع اللوجو على الفاتورة وتقرير الجلسة
          </label>
          <button className="btn btn-primary" type="submit" disabled={busy}>حفظ الإعدادات</button>
        </form>
      )}
      <LogoSettings />
      <section className="panel settings-form">
        <h2>النسخ الاحتياطي</h2>
        {backup?.enabled ? (
          <>
            {backup.error && <div className="error" role="alert">{backup.error}</div>}
            <p>آخر نسخة: <strong dir="ltr">{backup.last_backup_at || "لا توجد"}</strong> — محفوظ {backup.count} يوم.</p>
            <p>المكان: <span dir="ltr">{backup.directory}</span></p>
            <p>النسخة الثانية: {backup.extra_directory ? <span dir="ltr">{backup.extra_directory}</span> : "غير محددة. الأفضل تحديد فلاشة أو هارد خارجي وقت التثبيت."}</p>
            <button className="btn btn-green" type="button" disabled={busy} onClick={backUpNow}>نسخة احتياطية الآن</button>
          </>
        ) : <p className="hint">النسخ التلقائي يعمل على جهاز المحل بعد تثبيت البرنامج بسكريبت التثبيت.</p>}
      </section>
    </div>
  );
}
