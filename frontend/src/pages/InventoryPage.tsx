import { FormEvent, useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { Modal } from "../components/Modal";
import { money, UNIT_OPTIONS, unitLabel } from "../constants";
import { BASE_UNIT_PRESETS, conversionFactorError } from "../decimalPolicy";

type Product = {
  id: number;
  sku: string;
  name: string;
  category_id: number | null;
  category_name: string | null;
  supplier_id: number | null;
  supplier_name: string | null;
  cost_price: number;
  selling_price: number;
  stock_quantity: number;
  reorder_level: number;
  inventory_authority?: string;
  on_hand_label?: string;
  on_hand_cost?: string | number | null;
  cutover_state?: string | null;
};
type OperationMode = { state: string | null; decimal_posting: boolean; legacy_stock_writes: boolean; inventory_authority: string };
type Category = { id: number; name: string; description: string | null; code?: string | null };
type Supplier = { id: number; name: string };
type UnitRow = {
  productUnitId?: number;
  unit_name: string;
  pieces: string;
  cost: string;
  selling: string;
  is_default: boolean;
  decimalConversion: string;
};
type UnitConfiguration = {
  base_unit_name: string | null;
  fractional_posting_enabled: boolean;
  weighted_average_cost_enabled: boolean;
  units: Array<{
    id: number;
    unit_name: string;
    conversion_factor: string | null;
    calculated_unit_cost: string | null;
    costing_verified: boolean;
    legacy_unit_cost: number;
  }>;
};

const emptyUnit = (): UnitRow => ({ unit_name: "Piece", pieces: "1", cost: "", selling: "", is_default: true, decimalConversion: "" });

export function InventoryPage() {
  const [products, setProducts] = useState<Product[]>([]);
  const [categories, setCategories] = useState<Category[]>([]);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [query, setQuery] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [lowOnly, setLowOnly] = useState(false);
  const [selected, setSelected] = useState<Product | null>(null);
  const [editing, setEditing] = useState<Product | null | "new">(null);
  const [units, setUnits] = useState<UnitRow[]>([emptyUnit()]);
  const [stockOpen, setStockOpen] = useState(false);
  const [stockQty, setStockQty] = useState("0");
  const [categoriesOpen, setCategoriesOpen] = useState(false);
  const [catName, setCatName] = useState("");
  const [catCode, setCatCode] = useState("");
  const [catDesc, setCatDesc] = useState("");
  const [error, setError] = useState("");
  const [savedMessage, setSavedMessage] = useState("");
  const [productFormKey, setProductFormKey] = useState(0);
  const [baseUnitName, setBaseUnitName] = useState("Piece");
  const [unitConfig, setUnitConfig] = useState<UnitConfiguration | null>(null);
  const [mode, setMode] = useState<OperationMode | null>(null);
  const [adjustReason, setAdjustReason] = useState("");

  async function load() {
    const params = new URLSearchParams();
    if (lowOnly) params.set("low_stock", "true");
    if (query.trim()) params.set("q", query.trim());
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
    return products.filter((product) => !categoryId || String(product.category_id) === categoryId);
  }, [products, categoryId]);

  async function openEditor(product: Product | "new") {
    setError("");
    setSavedMessage("");
    if (product === "new") {
      setEditing("new");
      setUnits([emptyUnit()]);
      setUnitConfig(null);
      setBaseUnitName("Piece");
      return;
    }
    setEditing(product);
    const [existing, configuration] = await Promise.all([
      api<Array<{ id: number; unit_name: string; pieces_per_unit: number; cost_price: number; selling_price: number; is_default: number }>>(`/api/products/${product.id}/units`),
      api<UnitConfiguration>(`/api/products/${product.id}/unit-configuration`),
    ]);
    setUnitConfig(configuration);
    setBaseUnitName(configuration.base_unit_name || "Piece");
    const conversions = new Map(configuration.units.map((unit) => [unit.id, unit.conversion_factor || ""]));
    setUnits(existing.length ? existing.map((unit) => ({
      productUnitId: unit.id,
      unit_name: unit.unit_name,
      pieces: String(unit.pieces_per_unit),
      cost: String(unit.cost_price),
      selling: String(unit.selling_price),
      is_default: Boolean(unit.is_default),
      decimalConversion: conversions.get(unit.id) || "",
    })) : [emptyUnit()]);
  }

  async function saveProduct(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    for (const unit of units) {
      const conversionError = conversionFactorError(unit.decimalConversion);
      if (conversionError) {
        setError(conversionError);
        return;
      }
    }
    const payload = {
      sku: String(form.get("sku") || ""),
      name: String(form.get("name") || ""),
      category_id: form.get("category_id") ? Number(form.get("category_id")) : null,
      supplier_id: form.get("supplier_id") ? Number(form.get("supplier_id")) : null,
      cost_price: Number(form.get("cost_price") || 0),
      selling_price: Number(form.get("selling_price") || 0),
      stock_quantity: Number(form.get("stock_quantity") || 0),
      reorder_level: Number(form.get("reorder_level") || 0),
      base_unit_name: editing === "new" && mode && !mode.legacy_stock_writes ? baseUnitName : undefined,
    };
    try {
      let savedSku = payload.sku;
      if (editing === "new") {
        const created = await api<{ sku?: string }>("/api/products", { method: "POST", body: JSON.stringify(payload) });
        savedSku = created.sku || payload.sku;
      } else if (editing) {
        await api(`/api/products/${editing.id}`, { method: "PUT", body: JSON.stringify(payload) });
      }
      const refreshed = await api<Product[]>(`/api/products?q=${encodeURIComponent(savedSku)}`);
      const saved = refreshed.find((product) => product.sku === savedSku);
      if (saved) {
        for (const unit of units) {
          await api(`/api/products/${saved.id}/units`, {
            method: "POST",
            body: JSON.stringify({
              unit_name: unit.unit_name,
              pieces_per_unit: Number(unit.pieces),
              cost_price: Number(unit.cost || payload.cost_price),
              selling_price: Number(unit.selling || payload.selling_price),
              is_default: unit.is_default,
            }),
          });
        }
        const configuration = await api<UnitConfiguration>(`/api/products/${saved.id}/unit-configuration`);
        for (const unit of units) {
          const conversion = unit.decimalConversion.trim();
          if (!conversion) continue;
          const match = configuration.units.find((row) => row.unit_name === unit.unit_name);
          if (!match) continue;
          await api(`/api/products/${saved.id}/units/${match.id}/conversion`, {
            method: "PUT",
            body: JSON.stringify({ conversion_factor: conversion }),
          });
        }
      }
      if (editing === "new") {
        setUnits([emptyUnit()]);
        setProductFormKey((key) => key + 1);
        setSavedMessage("تم حفظ المنتج بنجاح. يمكنك إضافة المنتج التالي.");
        setError("");
      } else {
        setEditing(null);
      }
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ المنتج");
    }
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

  async function addCategory() {
    try {
      await api("/api/categories", { method: "POST", body: JSON.stringify({ name: catName, description: catDesc, code: catCode.trim().toUpperCase() || null }) });
      setCatName("");
      setCatCode("");
      setCatDesc("");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر إضافة التصنيف");
    }
  }

  async function saveBaseUnit() {
    if (!draft) return;
    try {
      await api(`/api/products/${draft.id}/base-unit`, {
        method: "PUT",
        body: JSON.stringify({ unit_name: baseUnitName }),
      });
      setUnitConfig(await api<UnitConfiguration>(`/api/products/${draft.id}/unit-configuration`));
      setError("");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ الوحدة الأساسية");
    }
  }

  const draft = editing && editing !== "new" ? editing : null;

  return (
    <div>
      <div className="page-head">
        <h1>المخزون والمنتجات</h1>
        <div className="actions">
          <button className="btn btn-primary" onClick={() => openEditor("new")}>+ إضافة منتج جديد</button>
          <button className="btn btn-dark" onClick={() => setCategoriesOpen(true)}>🏷️ إدارة التصنيفات</button>
          <button className="btn btn-muted" onClick={() => setLowOnly((value) => !value)}>{lowOnly ? "عرض كل المنتجات" : "⚠️ نواقص المخزون"}</button>
        </div>
      </div>
      {error && <div className="error">{error}</div>}
      <div className="toolbar">
        <input className="grow" placeholder="بحث بالاسم أو SKU أو التصنيف" value={query} onChange={(event) => setQuery(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") load(); }} />
        <select value={categoryId} onChange={(event) => setCategoryId(event.target.value)}>
          <option value="">كل التصنيفات</option>
          {categories.map((category) => <option key={category.id} value={category.id}>{category.name}</option>)}
        </select>
        <button className="btn btn-muted" onClick={load}>بحث</button>
      </div>
      <section className="panel">
        <div className="table-wrap inventory-scroll">
          <table>
            <thead>
              <tr><th>الرقم</th><th>SKU</th><th>الاسم</th><th>التصنيف</th><th>المورّد</th><th>التكلفة</th><th>البيع</th><th>المخزون</th><th>حد التنبيه</th></tr>
            </thead>
            <tbody>
              {visible.map((product) => (
                <tr key={product.id} className={`${product.inventory_authority === "decimal" ? "" : product.stock_quantity <= product.reorder_level ? "low-stock" : ""} ${selected?.id === product.id ? "selected" : ""} clickable`} onClick={() => setSelected(product)}>
                  <td>{product.id}</td><td>{product.sku}</td><td>{product.name}</td><td>{product.category_name || "—"}</td><td>{product.supplier_name || "—"}</td>
                  <td>{product.inventory_authority === "decimal" ? (product.on_hand_cost ?? "غير مهيأ") : money(product.cost_price)}</td><td>{money(product.selling_price)}</td><td>{product.inventory_authority === "decimal" ? product.on_hand_label : product.stock_quantity}</td><td>{product.reorder_level}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="actions" style={{ marginTop: 12 }}>
          <button className="btn btn-muted" disabled={!selected} onClick={() => selected && openEditor(selected)}>تعديل المحدد</button>
          <button className="btn btn-muted" disabled={!selected || (!mode?.legacy_stock_writes && !mode?.decimal_posting)} onClick={() => { if (!selected) return; setStockQty(mode?.decimal_posting ? "" : String(selected.stock_quantity)); setStockOpen(true); }}>تعديل المخزون</button>
          <button className="btn btn-danger" disabled={!selected} onClick={removeProduct}>حذف المحدد</button>
        </div>
      </section>

      {editing && (
        <Modal title={editing === "new" ? "إضافة منتج" : "تعديل منتج"} onClose={() => setEditing(null)}>
          {savedMessage && editing === "new" && <div className="note">{savedMessage}</div>}
          <form key={productFormKey} className="form-grid" onSubmit={saveProduct}>
            {error && <div className="error">{error}</div>}
            <label>SKU<input name="sku" defaultValue={draft?.sku || ""} placeholder="يُولَّد من رمز التصنيف إذا تُرك فارغاً" required={editing !== "new"} /></label>
            <label>اسم المنتج<input name="name" defaultValue={draft?.name || ""} required /></label>
            <label>التصنيف
              <select name="category_id" defaultValue={draft?.category_id || ""}>
                <option value="">بدون</option>
                {categories.map((category) => <option key={category.id} value={category.id}>{category.name}</option>)}
              </select>
            </label>
            <label>المورّد
              <select name="supplier_id" defaultValue={draft?.supplier_id || ""}>
                <option value="">بدون</option>
                {suppliers.map((supplier) => <option key={supplier.id} value={supplier.id}>{supplier.name}</option>)}
              </select>
            </label>
            <label>سعر التكلفة<input name="cost_price" type="number" step="0.01" defaultValue={draft ? draft.cost_price : ""} required readOnly={Boolean(mode && !mode.legacy_stock_writes && draft)} /></label>
            <label>سعر البيع<input name="selling_price" type="number" step="0.01" defaultValue={draft ? draft.selling_price : ""} required /></label>
            <label>الكمية<input name="stock_quantity" type="number" defaultValue={draft ? draft.stock_quantity : 0} required readOnly={Boolean(mode && !mode.legacy_stock_writes)} /></label>
            <label>حد التنبيه<input name="reorder_level" type="number" defaultValue={draft ? draft.reorder_level : ""} required /></label>
            <h3>وحدات البيع</h3>
            <p className="note">{mode?.inventory_authority === "decimal"
              ? "الرصيد الظاهر هو الكمية العشرية ومتوسط التكلفة. تعديل الكمية يتم من تسوية المخزون، لا من حقل الكمية في بطاقة المنتج."
              : "المخزون الحالي كمية صحيحة. الرصيد العشري لا يُعتمد إلا بعد التحويل."}</p>
            {(draft || (mode && !mode.legacy_stock_writes)) && (
              <div className="toolbar">
                <label>الوحدة الأساسية
                  <select value={baseUnitName} onChange={(event) => setBaseUnitName(event.target.value)}>
                    {BASE_UNIT_PRESETS.map((name) => <option key={name} value={name}>{unitLabel(name)}</option>)}
                  </select>
                </label>
                {draft && <button type="button" className="btn btn-muted" onClick={saveBaseUnit}>حفظ الوحدة الأساسية</button>}
                <span>{unitConfig?.base_unit_name ? `الحالية: ${unitLabel(unitConfig.base_unit_name)}` : "تُحفظ مع المنتج الجديد"}</span>
              </div>
            )}
            {units.map((unit, index) => (
              <div className="toolbar" key={index}>
                <select value={unit.unit_name} onChange={(event) => setUnits(units.map((row, rowIndex) => rowIndex === index ? { ...row, unit_name: event.target.value } : row))}>
                  {UNIT_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select>
                <input placeholder="التحويل الحالي" value={unit.pieces} onChange={(event) => setUnits(units.map((row, rowIndex) => rowIndex === index ? { ...row, pieces: event.target.value } : row))} />
                <input placeholder="تكلفة الوحدة المحفوظة" value={unit.cost} onChange={(event) => setUnits(units.map((row, rowIndex) => rowIndex === index ? { ...row, cost: event.target.value } : row))} />
                <input placeholder="سعر الوحدة" value={unit.selling} onChange={(event) => setUnits(units.map((row, rowIndex) => rowIndex === index ? { ...row, selling: event.target.value } : row))} />
                <input placeholder="معامل التحويل العشري" value={unit.decimalConversion} onChange={(event) => setUnits(units.map((row, rowIndex) => rowIndex === index ? { ...row, decimalConversion: event.target.value } : row))} />
                <span>التكلفة المحسوبة: {unitConfig?.units.find((row) => row.id === unit.productUnitId)?.costing_verified ? unitConfig?.units.find((row) => row.id === unit.productUnitId)?.calculated_unit_cost : "غير متاحة"}</span>
                <label><input type="radio" checked={unit.is_default} onChange={() => setUnits(units.map((row, rowIndex) => ({ ...row, is_default: rowIndex === index })))} /> افتراضية</label>
              </div>
            ))}
            <button type="button" className="btn btn-muted" onClick={() => setUnits([...units, { ...emptyUnit(), is_default: false }])}>إضافة وحدة ({unitLabel("Piece")} / باكو / كرتونة)</button>
            <button className="btn btn-primary" type="submit">حفظ</button>
          </form>
        </Modal>
      )}

      {stockOpen && selected && (
        <Modal title="تعديل المخزون" onClose={() => setStockOpen(false)}>
          <p>{selected.name} — الحالي: {selected.inventory_authority === "decimal" ? selected.on_hand_label : selected.stock_quantity}</p>
          <input type={mode?.decimal_posting ? "text" : "number"} inputMode={mode?.decimal_posting ? "decimal" : undefined} value={stockQty} onChange={(event) => setStockQty(event.target.value)} />
          {mode?.decimal_posting && <input placeholder="سبب التسوية" value={adjustReason} onChange={(event) => setAdjustReason(event.target.value)} />}
          <div className="actions" style={{ marginTop: 12 }}><button className="btn btn-primary" onClick={applyStock}>تطبيق</button></div>
        </Modal>
      )}

      {categoriesOpen && (
        <Modal title="تصنيفات المنتجات" onClose={() => setCategoriesOpen(false)}>
          <table><thead><tr><th>الرمز</th><th>الاسم</th><th>الوصف</th></tr></thead><tbody>{categories.map((category) => <tr key={category.id}><td>{category.code || "—"}</td><td>{category.name}</td><td>{category.description || "—"}</td></tr>)}</tbody></table>
          <div className="form-grid" style={{ marginTop: 12 }}>
            <input placeholder="رمز التصنيف" value={catCode} onChange={(event) => setCatCode(event.target.value.toUpperCase())} />
            <input placeholder="اسم التصنيف" value={catName} onChange={(event) => setCatName(event.target.value)} />
            <input placeholder="الوصف" value={catDesc} onChange={(event) => setCatDesc(event.target.value)} />
            <button className="btn btn-primary" onClick={addCategory}>إضافة التصنيف</button>
          </div>
        </Modal>
      )}
    </div>
  );
}
