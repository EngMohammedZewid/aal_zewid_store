import { ChangeEvent, useState } from "react";
import { api, ApiError } from "../api";
import { Modal } from "./Modal";

type ImportRow = {
  row: number;
  action: "add" | "update" | "same" | "error";
  sku?: string;
  name: string;
  details: string[];
  errors: string[];
  warnings: string[];
};

type Preview = {
  digest: string;
  counts: { add: number; update: number; same: number; error: number };
  new_categories?: string[];
  rows: ImportRow[];
};

const ACTIONS = { add: "جديد", update: "تعديل", same: "بدون تغيير", error: "خطأ" };
const ORDER = { error: 0, add: 1, update: 1, same: 2 };
const MAX_BYTES = 5 * 1024 * 1024;

const KINDS = {
  products: {
    path: "/api/product-import",
    title: "استيراد المنتجات من Excel",
    item: "منتج",
    column: "المنتج",
    empty: "نموذج فاضي للمنتجات الجديدة",
    current: "منتجاتي الحالية للتعديل والجرد",
    currentQuery: "products=true",
    hint: "",
  },
  suppliers: {
    path: "/api/supplier-import",
    title: "استيراد المورّدين من Excel",
    item: "مورّد",
    column: "المورّد",
    empty: "نموذج فاضي للمورّدين الجداد",
    current: "المورّدين الحاليين للتعديل أو النقل لجهاز تاني",
    currentQuery: "current=true",
    hint: "المورّد بيتعرف باسمه: لو الاسم موجود بياناته بتتعدّل، ولو جديد بيتضاف. الخانة الفاضية بتسيب القيمة القديمة.",
  },
  categories: {
    path: "/api/category-import",
    title: "استيراد التصنيفات من Excel",
    item: "تصنيف",
    column: "التصنيف",
    empty: "نموذج فاضي للتصنيفات الجديدة",
    current: "التصنيفات الحالية للتعديل أو النقل لجهاز تاني",
    currentQuery: "current=true",
    hint: "التصنيف بيتعرف باسمه: لو الاسم موجود بياناته بتتعدّل، ولو جديد بيتضاف. الخانة الفاضية بتسيب القيمة القديمة.",
  },
};

/** Upload an Excel file, show what it would change, and save only after the user confirms. */
export function ExcelImport({ kind, onClose, onSaved }: { kind: keyof typeof KINDS; onClose: () => void; onSaved: (message: string) => void }) {
  const { path, title, item, column, empty, current, currentQuery, hint } = KINDS[kind];
  const [file, setFile] = useState<ArrayBuffer | null>(null);
  const [fileName, setFileName] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function choose(event: ChangeEvent<HTMLInputElement>) {
    const picked = event.target.files?.[0];
    event.target.value = ""; // picking the same file again after fixing it must work
    if (!picked) return;
    setPreview(null);
    setFile(null);
    setError("");
    setFileName(picked.name);
    if (picked.size > MAX_BYTES) {
      setError("الملف أكبر من 5 ميجا.");
      return;
    }
    setBusy(true);
    try {
      const content = await picked.arrayBuffer();
      setPreview(await send<Preview>(`${path}/preview`, content));
      setFile(content);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر قراءة الملف. اقفله في Excel وجرّب تاني.");
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (!file || !preview) return;
    setBusy(true);
    setError("");
    try {
      const result = await send<{ added: number; updated: number }>(`${path}/apply?digest=${preview.digest}`, file);
      onSaved(`تم الاستيراد: ${result.added} ${item} جديد، و${result.updated} ${item} اتعدّل.`);
    } catch (err) {
      setPreview(null);
      setFile(null);
      setError(err instanceof ApiError ? err.message : "تعذر الاتصال بالبرنامج. راجع البيانات قبل ما تعيد المحاولة.");
    } finally {
      setBusy(false);
    }
  }

  const changes = preview ? preview.counts.add + preview.counts.update : 0;
  const rows = preview ? [...preview.rows].sort((a, b) => ORDER[a.action] - ORDER[b.action] || a.row - b.row) : [];

  return (
    <Modal title={title} onClose={() => { if (!busy) onClose(); }} wide>
      <div className="import-steps">
        <div>
          <p>1. نزّل ملف واملاه:</p>
          <div className="actions">
            <a className="btn btn-muted" href={`${path}/template`} download>{empty}</a>
            <a className="btn btn-muted" href={`${path}/template?${currentQuery}`} download>{current}</a>
          </div>
          {hint && <p className="hint">{hint}</p>}
        </div>
        <label>2. ارفع الملف بعد ما تحفظه. مفيش حاجة هتتحفظ قبل ما تأكّد.
          <input type="file" accept=".xlsx" disabled={busy} onChange={choose} />
        </label>
        {busy && <p className="hint" role="status">جارٍ العمل…</p>}
        {error && <div className="error" role="alert">{error}</div>}
        {preview && (
          <>
            <p role="status">
              <strong>{fileName}</strong>: {preview.counts.add} جديد، {preview.counts.update} تعديل، {preview.counts.same} بدون تغيير، {preview.counts.error} فيهم أخطاء.
            </p>
            {!!preview.new_categories?.length && <p>فئات جديدة هتتعمل: {preview.new_categories.join("، ")}</p>}
            {rows.length > 0 && (
              <div className="table-wrap import-rows">
                <table>
                  <thead><tr><th>السطر</th><th>الحالة</th>{kind === "products" && <th>SKU</th>}<th>{column}</th><th>التفاصيل</th></tr></thead>
                  <tbody>
                    {rows.map((row) => (
                      <tr key={row.row}>
                        <td>{row.row}</td>
                        <td className={row.action === "error" ? "import-error" : undefined}>{ACTIONS[row.action]}</td>
                        {kind === "products" && <td dir="ltr">{row.sku || "—"}</td>}
                        <td>{row.name || "—"}</td>
                        <td>
                          {row.errors.map((text) => <p key={text} className="import-error">✖ {text}</p>)}
                          {row.warnings.map((text) => <p key={text} className="import-warning">⚠ {text}</p>)}
                          {row.details.length > 0 && <p>{row.details.join(" — ")}</p>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {preview.counts.error > 0 && <div className="error">صلّح الأخطاء في الملف واحفظه، وبعدها ارفعه تاني.</div>}
            {preview.counts.error === 0 && changes === 0 && <p>مفيش تغييرات تتحفظ.</p>}
            {preview.counts.error === 0 && changes > 0 && (
              <button className="btn btn-primary" disabled={busy} onClick={save}>3. تأكيد وحفظ {changes} {item}</button>
            )}
          </>
        )}
      </div>
    </Modal>
  );
}

function send<T>(path: string, content: ArrayBuffer) {
  return api<T>(path, { method: "POST", body: content, headers: { "Content-Type": "application/octet-stream" } });
}
