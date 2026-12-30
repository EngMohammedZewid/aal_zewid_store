import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { Modal } from "./Modal";

type Section = { id: number; name: string };
type CategoryRow = { id: number; name: string; section_id: number | null; product_count: number };

/** Name the shop's business sections and choose the section of every category. */
export function SectionsManager({ onClose }: { onClose: () => void }) {
  const [sections, setSections] = useState<Section[]>([]);
  const [categories, setCategories] = useState<CategoryRow[]>([]);
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    const next = await api<{ sections: Section[]; categories: CategoryRow[] }>("/api/sections");
    setSections(next.sections);
    setCategories(next.categories);
  }

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
      await load();
      return true;
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ المجالات.");
      return false;
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => { run(async () => undefined); }, []);

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (await run(() => api("/api/sections", { method: "POST", body: JSON.stringify({ name }) }))) setName("");
  }

  function rename(section: Section) {
    const next = window.prompt("اسم المجال", section.name);
    if (next !== null && next.trim() !== section.name) run(() => api(`/api/sections/${section.id}`, { method: "PUT", body: JSON.stringify({ name: next }) }));
  }

  function remove(section: Section) {
    if (window.confirm(`حذف المجال «${section.name}»؟ الفئات والمنتجات هتفضل موجودة، بس من غير مجال.`)) {
      run(() => api(`/api/sections/${section.id}`, { method: "DELETE" }));
    }
  }

  return (
    <Modal title="مجالات المحل" onClose={onClose}>
      <p className="hint">اكتب مجالات شغلك، وبعدها اختار لكل فئة المجال بتاعها. التقرير بيتقسم على الأساس ده، حتى للمبيعات القديمة.</p>
      {error && <div className="error" role="alert">{error}</div>}
      <form className="toolbar" onSubmit={add}>
        <input className="grow" aria-label="اسم المجال الجديد" placeholder="مثال: تعبئة وتغليف" maxLength={60} value={name} onChange={(event) => setName(event.target.value)} />
        <button className="btn btn-primary" type="submit" disabled={busy || !name.trim()}>+ إضافة مجال</button>
      </form>
      {sections.map((section) => (
        <div className="section-item" key={section.id}>
          <strong className="grow">{section.name}</strong>
          <button className="btn btn-muted btn-small" type="button" disabled={busy} onClick={() => rename(section)}>تعديل</button>
          <button className="btn btn-danger btn-small" type="button" disabled={busy} onClick={() => remove(section)}>حذف</button>
        </div>
      ))}
      <div className="table-wrap categories-scroll">
        <table>
          <thead><tr><th>الفئة</th><th>المنتجات</th><th>المجال</th></tr></thead>
          <tbody>
            {categories.map((category) => (
              <tr key={category.id}>
                <td>{category.name.trim() || "(بدون اسم)"}</td>
                <td>{category.product_count}</td>
                <td>
                  <select
                    aria-label={`مجال ${category.name}`}
                    value={category.section_id ?? ""}
                    disabled={busy || sections.length === 0}
                    onChange={(event) => run(() => api(`/api/categories/${category.id}/section`, { method: "PUT", body: JSON.stringify({ section_id: event.target.value ? Number(event.target.value) : null }) }))}
                  >
                    <option value="">بدون مجال</option>
                    {sections.map((section) => <option key={section.id} value={section.id}>{section.name}</option>)}
                  </select>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Modal>
  );
}
