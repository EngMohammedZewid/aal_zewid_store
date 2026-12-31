import { FormEvent, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { ExcelImport } from "./ExcelImport";
import { Modal } from "./Modal";

export type Category = {
  id: number;
  name: string;
  description: string | null;
  code?: string | null;
  product_count?: number;
  next_sku?: string | null;
  code_locked?: boolean;
};

type Filter = "all" | "no_code" | "empty";

const CODE_PATTERN = /^[A-Z]{1,10}$/;

function categoryLabel(category: Category) {
  return category.name.trim() || "(بدون اسم)";
}

export function CategoriesManager({
  categories,
  onChanged,
  onClose,
}: {
  categories: Category[];
  onChanged: () => Promise<void>;
  onClose: () => void;
}) {
  const [editingId, setEditingId] = useState<number | null>(null);
  const [name, setName] = useState("");
  const [code, setCode] = useState("");
  const [description, setDescription] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [importing, setImporting] = useState(false);

  const editing = categories.find((category) => category.id === editingId) || null;
  const codeLocked = Boolean(editing?.code_locked);
  const withoutCode = categories.filter((category) => !category.code).length;

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return categories.filter((category) => {
      if (filter === "no_code" && category.code) return false;
      if (filter === "empty" && (category.product_count || 0) > 0) return false;
      if (!needle) return true;
      return [category.name, category.code || "", category.description || ""].some((value) => value.toLowerCase().includes(needle));
    });
  }, [categories, search, filter]);

  function resetForm() {
    setEditingId(null);
    setName("");
    setCode("");
    setDescription("");
  }

  function startEdit(category: Category) {
    setEditingId(category.id);
    setName(category.name);
    setCode(category.code || "");
    setDescription(category.description || "");
    setError("");
    setNotice("");
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const cleanName = name.trim();
    const cleanCode = code.trim().toUpperCase();
    if (!cleanName) {
      setError("اسم التصنيف مطلوب.");
      return;
    }
    if (cleanCode && !CODE_PATTERN.test(cleanCode)) {
      setError("رمز التصنيف يجب أن يكون حروفاً إنجليزية من 1 إلى 10.");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const body = JSON.stringify({ name: cleanName, description: description.trim(), code: cleanCode || null });
      if (editingId === null) {
        await api("/api/categories", { method: "POST", body });
        setNotice(`تمت إضافة «${cleanName}».`);
      } else {
        await api(`/api/categories/${editingId}`, { method: "PUT", body });
        setNotice(`تم حفظ «${cleanName}».`);
      }
      resetForm();
      await onChanged();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ التصنيف.");
    } finally {
      setBusy(false);
    }
  }

  async function remove(category: Category) {
    setNotice("");
    const count = category.product_count || 0;
    if (count > 0) {
      setError(`لا يمكن حذف «${categoryLabel(category)}» لأن فيه ${count} منتج. انقل المنتجات لتصنيف آخر أولاً.`);
      return;
    }
    if (!window.confirm(`حذف التصنيف «${categoryLabel(category)}»؟`)) return;
    setBusy(true);
    setError("");
    try {
      await api(`/api/categories/${category.id}`, { method: "DELETE" });
      if (editingId === category.id) resetForm();
      setNotice(`تم حذف «${categoryLabel(category)}».`);
      await onChanged();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حذف التصنيف.");
    } finally {
      setBusy(false);
    }
  }

  if (importing) {
    return (
      <ExcelImport
        kind="categories"
        onClose={() => setImporting(false)}
        onSaved={async (message) => { setImporting(false); resetForm(); setNotice(message); await onChanged(); }}
      />
    );
  }

  return (
    <Modal title="تصنيفات المنتجات" onClose={onClose}>
      <div className="categories-top">
        <p className="hint categories-summary">
          {categories.length} تصنيف
          {withoutCode > 0 && <> · <span className="categories-warning-text">{withoutCode} بدون رمز (لا يولّدون SKU تلقائياً)</span></>}
        </p>
        <button className="btn btn-green btn-small" type="button" disabled={busy} onClick={() => { setError(""); setNotice(""); setImporting(true); }}>📊 استيراد من Excel</button>
      </div>

      <form className="categories-form" onSubmit={submit}>
        <label>الرمز (اختياري)
          <input
            value={code}
            dir="ltr"
            maxLength={10}
            placeholder="BEV"
            readOnly={codeLocked}
            title={codeLocked ? "الرمز مقفول لأن منتجات لها SKU مولّد منه" : undefined}
            onChange={(event) => setCode(event.target.value.toUpperCase())}
          />
        </label>
        <label>اسم التصنيف *
          <input value={name} placeholder="مشروبات" maxLength={80} onChange={(event) => setName(event.target.value)} />
        </label>
        <label>الوصف
          <input value={description} placeholder="عصائر ومياه ومشروبات غازية" maxLength={200} onChange={(event) => setDescription(event.target.value)} />
        </label>
        <div className="categories-form-actions">
          <button className="btn btn-primary" type="submit" disabled={busy}>
            {busy ? "جارٍ الحفظ…" : editingId === null ? "+ إضافة" : "حفظ التعديل"}
          </button>
          {editingId !== null && <button className="btn btn-muted" type="button" onClick={resetForm}>إلغاء</button>}
        </div>
      </form>
      <p className="hint categories-help">
        {codeLocked
          ? `الرمز «${editing?.code}» مقفول لأن منتجات لها SKU مولّد منه. تقدر تعدّل الاسم والوصف.`
          : "الرمز من 1 إلى 10 حروف إنجليزية. لو موجود، SKU المنتجات الجديدة يتولّد منه، مثل BEV0001."}
      </p>
      {error && <div className="error" role="alert">{error}</div>}
      {notice && !error && <div className="success" role="status">{notice}</div>}

      <div className="toolbar">
        <input className="grow" placeholder="بحث بالاسم أو الرمز أو الوصف" value={search} onChange={(event) => setSearch(event.target.value)} />
        <select value={filter} onChange={(event) => setFilter(event.target.value as Filter)}>
          <option value="all">كل التصنيفات</option>
          <option value="no_code">بدون رمز</option>
          <option value="empty">بدون منتجات</option>
        </select>
      </div>

      <div className="table-wrap categories-scroll">
        <table className="categories-table">
          <colgroup>
            <col style={{ width: 92 }} />
            <col style={{ width: "28%" }} />
            <col />
            <col style={{ width: 72 }} />
            <col style={{ width: 92 }} />
            <col style={{ width: 112 }} />
          </colgroup>
          <thead>
            <tr><th>الرمز</th><th>الاسم</th><th>الوصف</th><th>المنتجات</th><th>SKU التالي</th><th></th></tr>
          </thead>
          <tbody>
            {visible.map((category) => (
              <tr key={category.id} className={category.id === editingId ? "selected" : ""}>
                <td>{category.code ? <span className="badge badge-code">{category.code}</span> : <span className="badge badge-warning">بدون رمز</span>}</td>
                <td className={category.name.trim() ? "truncate" : "truncate muted"} title={category.name}>{categoryLabel(category)}</td>
                <td className="truncate muted" title={category.description || ""}>{category.description || "—"}</td>
                <td className={category.product_count ? "" : "muted"}>{category.product_count ?? 0}</td>
                <td className={category.next_sku ? "mono" : "muted"}>{category.next_sku || "يدوي"}</td>
                <td className="row-actions">
                  <button className="btn btn-muted btn-small" type="button" onClick={() => startEdit(category)}>تعديل</button>
                  <button className="btn btn-danger btn-small" type="button" disabled={busy} onClick={() => remove(category)}>حذف</button>
                </td>
              </tr>
            ))}
            {visible.length === 0 && (
              <tr><td colSpan={6} className="muted categories-empty">{categories.length ? "لا توجد تصنيفات تطابق البحث." : "أضف أول تصنيف من النموذج بالأعلى."}</td></tr>
            )}
          </tbody>
        </table>
      </div>
      <p className="hint categories-help">الحذف متاح للتصنيف الذي ليس فيه منتجات فقط.</p>
    </Modal>
  );
}
