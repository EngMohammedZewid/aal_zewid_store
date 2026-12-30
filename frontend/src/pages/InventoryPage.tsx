import { useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { CategoriesManager, Category } from "../components/CategoriesManager";
import { Modal } from "../components/Modal";
import { ProductImport } from "../components/ProductImport";
import { SectionsManager } from "../components/SectionsManager";
import { nameKey, OperationMode, ProductEditor, ProductRecord as Product, SupplierOption as Supplier } from "../components/ProductEditor";
import { money } from "../constants";

export function InventoryPage() {
  const [products, setProducts] = useState<Product[]>([]);
  const [categories, setCategories] = useState<Category[]>([]);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [query, setQuery] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [lowOnly, setLowOnly] = useState(false);
  const [selected, setSelected] = useState<Product | null>(null);
  const [editing, setEditing] = useState<Product | null | "new">(null);
  const [stockOpen, setStockOpen] = useState(false);
  const [stockQty, setStockQty] = useState("0");
  const [categoriesOpen, setCategoriesOpen] = useState(false);
  const [sectionsOpen, setSectionsOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [mode, setMode] = useState<OperationMode | null>(null);
  const [adjustReason, setAdjustReason] = useState("");

  async function load() {
    const params = new URLSearchParams();
    if (lowOnly) params.set("low_stock", "true");
    const [nextProducts, nextCategories, nextSuppliers] = await Promise.all([
      api<Product[]>(`/api/products?${params.toString()}`),
      api<Category[]>("/api/categories"),
      api<Supplier[]>("/api/suppliers/options"),
    ]);
    setProducts(nextProducts);
    setCategories(nextCategories);
    setSuppliers(nextSuppliers);
    api<OperationMode>("/api/operations/mode").then(setMode).catch(() => setMode(null));
  }

  useEffect(() => { load(); }, [lowOnly]);

  const visible = useMemo(() => {
    const words = nameKey(query).split(" ");
    return products.filter((product) => {
      if (categoryId && String(product.category_id) !== categoryId) return false;
      const text = nameKey(`${product.name} ${product.sku} ${product.category_name || ""}`);
      return words.every((word) => text.includes(word));
    });
  }, [products, categoryId, query]);

  // A product hidden by the filter must not stay selected for editing or deleting.
  useEffect(() => {
    setSelected((current) => (current && visible.some((product) => product.id === current.id) ? current : null));
  }, [visible]);

  function openEditor(product: Product | "new") {
    setError("");
    setNotice("");
    setEditing(product);
  }

  async function handleSaved(message: string, keepOpen: boolean) {
    setNotice(message);
    if (!keepOpen) setEditing(null);
    await load();
  }

  async function removeProduct() {
    if (!selected) return;
    if (!window.confirm(`حذف المنتج ${selected.name}؟`)) return;
    try {
      await api(`/api/products/${selected.id}`, { method: "DELETE" });
      setSelected(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر الحذف");
    }
  }

  async function applyStock() {
    if (!selected) return;
    try {
      if (mode?.decimal_posting) {
        if (!/^\d+(\.\d{1,4})?$/.test(stockQty.trim())) {
          setError("كمية التسوية غير صالحة.");
          return;
        }
        if (!adjustReason.trim()) {
          setError("سبب التسوية مطلوب.");
          return;
        }
        await api(`/api/products/${selected.id}/decimal-adjustment`, {
          method: "POST",
          body: JSON.stringify({ new_quantity: stockQty.trim(), reason: adjustReason.trim(), posting_key: crypto.randomUUID() }),
        });
      } else if (mode?.legacy_stock_writes) {
        await api(`/api/products/${selected.id}/stock`, { method: "POST", body: JSON.stringify({ new_quantity: Number(stockQty) }) });
      } else {
        setError(mode?.state === "CUTOVER_FROZEN" ? "المخزون مجمّد. التسوية متاحة بعد اعتماد الرصيد العشري." : "تسوية المخزون غير متاحة في هذا الوضع.");
        return;
      }
      setStockOpen(false);
      setAdjustReason("");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر تعديل المخزون");
    }
  }

  return (
    <div>
      <div className="page-head">
        <h1>المخزون والمنتجات</h1>
        <div className="actions">
          <button className="btn btn-primary" onClick={() => openEditor("new")}>+ إضافة منتج جديد</button>
          {mode?.legacy_stock_writes && <button className="btn btn-green" onClick={() => { setNotice(""); setImportOpen(true); }}>📊 استيراد من Excel</button>}
          <button className="btn btn-dark" onClick={() => setCategoriesOpen(true)}>🏷️ إدارة التصنيفات</button>
          <button className="btn btn-dark" onClick={() => setSectionsOpen(true)}>🗂️ المجالات</button>
          <button className="btn btn-muted" onClick={() => setLowOnly((value) => !value)}>{lowOnly ? "عرض كل المنتجات" : "⚠️ نواقص المخزون"}</button>
        </div>
      </div>
      {error && <div className="error">{error}</div>}
      {notice && <div className="success" role="status">{notice}</div>}
      <div className="toolbar">
        <input className="grow" type="search" aria-label="بحث في المنتجات" placeholder="بحث بالاسم أو SKU أو التصنيف" value={query} onChange={(event) => setQuery(event.target.value)} />
        <select value={categoryId} onChange={(event) => setCategoryId(event.target.value)}>
          <option value="">كل التصنيفات</option>
          {categories.map((category) => <option key={category.id} value={category.id}>{category.name}</option>)}
        </select>
      </div>
      <section className="panel">
        <div className="table-wrap inventory-scroll">
          <table>
            <thead>
              <tr><th>الرقم</th><th>SKU</th><th>الاسم</th><th>التصنيف</th><th>المورّد</th><th>التكلفة</th><th>البيع</th><th>المخزون</th><th>حد التنبيه</th></tr>
            </thead>
            <tbody>
              {visible.map((product) => (
                <tr key={product.id} className={`${product.inventory_authority === "decimal" || product.is_service ? "" : product.stock_quantity <= product.reorder_level ? "low-stock" : ""} ${selected?.id === product.id ? "selected" : ""} clickable`} onClick={() => setSelected(product)}>
                  <td>{product.id}</td><td>{product.sku}</td><td>{product.name}{product.investor_name && <> <span className="badge badge-code">{product.investor_name}</span></>}</td><td>{product.category_name || "—"}</td><td>{product.supplier_name || "—"}</td>
                  <td>{product.inventory_authority === "decimal" ? (product.on_hand_cost ?? "غير مهيأ") : money(product.cost_price)}</td><td>{money(product.selling_price)}</td><td>{product.is_service ? "خدمة" : product.inventory_authority === "decimal" ? product.on_hand_label : product.stock_quantity}</td><td>{product.is_service ? "—" : product.reorder_level}</td>
                </tr>
              ))}
              {products.length > 0 && visible.length === 0 && <tr><td colSpan={9} className="muted">لا توجد منتجات تطابق البحث.</td></tr>}
            </tbody>
          </table>
        </div>
        <div className="actions" style={{ marginTop: 12 }}>
          <button className="btn btn-muted" disabled={!selected} onClick={() => selected && openEditor(selected)}>تعديل المحدد</button>
          <button className="btn btn-muted" disabled={!selected || selected.is_service || (!mode?.legacy_stock_writes && !mode?.decimal_posting)} onClick={() => { if (!selected) return; setStockQty(mode?.decimal_posting ? "" : String(selected.stock_quantity)); setStockOpen(true); }}>تعديل المخزون</button>
          <button className="btn btn-danger" disabled={!selected} onClick={removeProduct}>حذف المحدد</button>
        </div>
      </section>

      {editing && (
        <ProductEditor
          key={editing === "new" ? "new" : editing.id}
          product={editing === "new" ? null : editing}
          categories={categories}
          suppliers={suppliers}
          products={products}
          mode={mode}
          onSaved={handleSaved}
          onClose={() => setEditing(null)}
          onManageCategories={() => setCategoriesOpen(true)}
        />
      )}

      {stockOpen && selected && (
        <Modal title="تعديل المخزون" onClose={() => setStockOpen(false)}>
          <p>{selected.name} — الحالي: {selected.inventory_authority === "decimal" ? selected.on_hand_label : selected.stock_quantity}</p>
          <input type={mode?.decimal_posting ? "text" : "number"} inputMode={mode?.decimal_posting ? "decimal" : undefined} value={stockQty} onChange={(event) => setStockQty(event.target.value)} />
          {mode?.decimal_posting && <input placeholder="سبب التسوية" value={adjustReason} onChange={(event) => setAdjustReason(event.target.value)} />}
          <div className="actions" style={{ marginTop: 12 }}><button className="btn btn-primary" onClick={applyStock}>تطبيق</button></div>
        </Modal>
      )}

      {importOpen && (
        <ProductImport
          onClose={() => setImportOpen(false)}
          onSaved={async (message) => { setImportOpen(false); setNotice(message); await load(); }}
        />
      )}

      {sectionsOpen && <SectionsManager onClose={() => setSectionsOpen(false)} />}

      {categoriesOpen && (
        <CategoriesManager categories={categories} onChanged={load} onClose={() => setCategoriesOpen(false)} />
      )}
    </div>
  );
}
