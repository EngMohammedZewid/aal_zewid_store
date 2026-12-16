import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";

type ProductSummary = {
  id: number;
  sku: string;
  name: string;
  category_name: string | null;
  stock_quantity: number;
  configuration_status: string | null;
  unresolved_exceptions: string[];
};

type UnitRow = {
  product_unit_id: number;
  unit_id: number;
  unit_name: string;
  pieces_per_unit: number;
  selling_price: number;
  is_default: number;
};

type LineRow = {
  product_unit_id: number;
  conversion_factor: string | null;
  selling_price: string;
  is_purchase_unit: number;
  conversion_confirmed: number;
};

type Detail = {
  product: {
    id: number;
    sku: string;
    name: string;
    category_name: string | null;
    stock_quantity: number;
    cost_price: number;
    selling_price: number;
  };
  units: UnitRow[];
  revision: {
    status: string;
    revision_number: number;
    notes: string | null;
    prepared_by: string | null;
    base_unit_id: number | null;
    physical_count_quantity: string | null;
    physical_count_unit_id: number | null;
    opening_cost: string | null;
    zero_count_authorized: number;
    zero_cost_authorized: number;
  } | null;
  lines: LineRow[];
  unresolved_exceptions: string[];
  legacy_stock_reference: number;
  posts_stock: boolean;
};

type DraftLine = {
  product_unit_id: number;
  unit_name: string;
  pieces_per_unit: number;
  conversion_factor: string;
  selling_price: string;
  is_purchase_unit: boolean;
  conversion_confirmed: boolean;
};

const STATUS_LABEL: Record<string, string> = {
  DRAFT: "مسودة",
  REVIEWED: "رُوجعت",
  APPROVED: "معتمدة — بلا ترحيل",
  CUTOVER_REVALIDATION_REQUIRED: "يلزم جرد جديد عند التحويل",
};

export function InventoryConfigurationPage() {
  const [products, setProducts] = useState<ProductSummary[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [lines, setLines] = useState<DraftLine[]>([]);
  const [baseUnitId, setBaseUnitId] = useState("");
  const [countQuantity, setCountQuantity] = useState("");
  const [countUnitId, setCountUnitId] = useState("");
  const [openingCost, setOpeningCost] = useState("");
  const [zeroCount, setZeroCount] = useState(false);
  const [zeroCost, setZeroCost] = useState(false);
  const [notes, setNotes] = useState("");
  const [preparedBy, setPreparedBy] = useState("");
  const [personName, setPersonName] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  async function loadProducts() {
    const rows = await api<ProductSummary[]>("/api/inventory-configuration/products");
    if (!Array.isArray(rows)) {
      setError("تعذر قراءة قائمة المنتجات");
      return;
    }
    setProducts(rows);
  }

  async function loadDetail(productId: number) {
    const next = await api<Detail>(`/api/inventory-configuration/products/${productId}`);
    setDetail(next);
    const saved = new Map(next.lines.map((line) => [line.product_unit_id, line]));
    setLines(
      next.units.map((unit) => {
        const line = saved.get(unit.product_unit_id);
        return {
          product_unit_id: unit.product_unit_id,
          unit_name: unit.unit_name,
          pieces_per_unit: unit.pieces_per_unit,
          conversion_factor: line?.conversion_factor ?? "",
          selling_price: line?.selling_price ?? String(unit.selling_price),
          is_purchase_unit: Boolean(line?.is_purchase_unit),
          conversion_confirmed: Boolean(line?.conversion_confirmed),
        };
      }),
    );
    const revision = next.revision;
    setBaseUnitId(revision?.base_unit_id ? String(revision.base_unit_id) : "");
    setCountQuantity(revision?.physical_count_quantity ?? "");
    setCountUnitId(revision?.physical_count_unit_id ? String(revision.physical_count_unit_id) : "");
    setOpeningCost(revision?.opening_cost ?? "");
    setZeroCount(Boolean(revision?.zero_count_authorized));
    setZeroCost(Boolean(revision?.zero_cost_authorized));
    setNotes(revision?.notes ?? "");
    setPreparedBy(revision?.prepared_by ?? "");
    setError("");
  }

  useEffect(() => {
    loadProducts().catch((reason: unknown) => setError(reason instanceof ApiError ? reason.message : "تعذر تحميل المنتجات"));
  }, []);

  useEffect(() => {
    if (selectedId === null) return;
    setMessage("");
    loadDetail(selectedId).catch((reason: unknown) => setError(reason instanceof ApiError ? reason.message : "تعذر تحميل المنتج"));
  }, [selectedId]);

  function draftBody() {
    return {
      base_unit_id: baseUnitId ? Number(baseUnitId) : null,
      physical_count_quantity: countQuantity.trim() ? countQuantity.trim() : null,
      physical_count_unit_id: countUnitId ? Number(countUnitId) : null,
      opening_cost: openingCost.trim() ? openingCost.trim() : null,
      zero_count_authorized: zeroCount,
      zero_cost_authorized: zeroCost,
      notes,
      prepared_by: preparedBy,
      lines: lines.map((line) => ({
        product_unit_id: line.product_unit_id,
        conversion_factor: line.conversion_factor.trim() ? line.conversion_factor.trim() : null,
        selling_price: line.selling_price.trim() ? line.selling_price.trim() : null,
        is_purchase_unit: line.is_purchase_unit,
        conversion_confirmed: line.conversion_confirmed,
      })),
    };
  }

  async function onSave(event: FormEvent) {
    event.preventDefault();
    if (selectedId === null) return;
    setError("");
    try {
      await api(`/api/inventory-configuration/products/${selectedId}`, { method: "PUT", body: JSON.stringify(draftBody()) });
      await loadProducts();
      await loadDetail(selectedId);
      setMessage("حُفظت المسودة. لم يُرحَّل مخزون عشري.");
    } catch (reason: unknown) {
      setMessage("");
      setError(reason instanceof ApiError ? reason.message : "تعذر الحفظ");
    }
  }

  async function onPrices() {
    if (selectedId === null) return;
    setError("");
    try {
      await api(`/api/inventory-configuration/products/${selectedId}/selling-prices`, {
        method: "PUT",
        body: JSON.stringify({ prices: lines.map((line) => ({ product_unit_id: line.product_unit_id, selling_price: line.selling_price })) }),
      });
      await loadDetail(selectedId);
      setMessage("تحدّث سعر البيع. كمية المخزون والتكلفة العشرية لم تتغيرا.");
    } catch (reason: unknown) {
      setMessage("");
      setError(reason instanceof ApiError ? reason.message : "تعذر حفظ السعر");
    }
  }

  async function post(path: string, body?: unknown) {
    if (selectedId === null) return;
    setError("");
    try {
      await api(`/api/inventory-configuration/products/${selectedId}/${path}`, {
        method: "POST",
        body: body ? JSON.stringify(body) : "{}",
      });
      await loadProducts();
      await loadDetail(selectedId);
      setMessage("تم تسجيل الخطوة. لم يُرحَّل رصيد افتتاحي.");
    } catch (reason: unknown) {
      setMessage("");
      setError(reason instanceof ApiError ? reason.message : "تعذر تنفيذ الخطوة");
    }
  }

  const status = detail?.revision?.status ?? null;

  return (
    <div>
      <div className="page-head">
        <h1>تهيئة المخزون</h1>
      </div>
      <p className="note">القيم هنا مسودة للمراجعة. رصيد النظام الظاهر مرجع فقط، والفراغ ليس صفراً، والاعتماد لا يرحّل رصيداً افتتاحياً.</p>
      {error && <p className="error">{error}</p>}
      {message && <p className="hint">{message}</p>}
      <div className="pos-layout">
        <section className="panel">
          <h2>المنتجات</h2>
          <div className="table-wrap inventory-scroll">
            <table>
              <thead>
                <tr><th>SKU</th><th>المنتج</th><th>الحالة</th></tr>
              </thead>
              <tbody>
                {products.map((product) => (
                  <tr key={product.id} className={selectedId === product.id ? "selected clickable" : "clickable"} onClick={() => setSelectedId(product.id)}>
                    <td>{product.sku}</td>
                    <td>{product.name}</td>
                    <td>{product.configuration_status ? STATUS_LABEL[product.configuration_status] : "بلا مسودة"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
        <section className="panel">
          {detail ? (
            <form className="form-grid" onSubmit={onSave}>
              <h2>{detail.product.name}</h2>
              <p className="hint">SKU {detail.product.sku} — التصنيف {detail.product.category_name || "بدون"} — رصيد النظام المرجعي {detail.legacy_stock_reference}</p>
              <p className="hint">الحالة: {status ? STATUS_LABEL[status] : "بلا مسودة"} — الترحيل العشري من هذه الشاشة: {detail.posts_stock ? "نعم" : "لا"}</p>
              {detail.unresolved_exceptions.length > 0 && (
                <div className="note">
                  {detail.unresolved_exceptions.map((item) => <div key={item}>{item}</div>)}
                </div>
              )}
              <label>الوحدة الأساسية المؤكدة
                <select value={baseUnitId} onChange={(event) => setBaseUnitId(event.target.value)}>
                  <option value="">لم تُؤكد بعد</option>
                  {detail.units.map((unit) => <option key={unit.unit_id} value={unit.unit_id}>{unit.unit_name}</option>)}
                </select>
              </label>
              <label>كمية الجرد الفعلي
                <input value={countQuantity} onChange={(event) => setCountQuantity(event.target.value)} placeholder="اتركها فارغة حتى يتم الجرد" />
              </label>
              <label>وحدة الجرد
                <select value={countUnitId} onChange={(event) => setCountUnitId(event.target.value)}>
                  <option value="">لم تُحدد</option>
                  {detail.units.map((unit) => <option key={unit.unit_id} value={unit.unit_id}>{unit.unit_name}</option>)}
                </select>
              </label>
              <label>تكلفة الافتتاح لكل وحدة أساسية
                <input value={openingCost} onChange={(event) => setOpeningCost(event.target.value)} placeholder="لا تُنسخ من تكلفة النظام" />
              </label>
              <label><input type="checkbox" checked={zeroCount} onChange={(event) => setZeroCount(event.target.checked)} /> اعتماد جرد صفري صريح</label>
              <label><input type="checkbox" checked={zeroCost} onChange={(event) => setZeroCost(event.target.checked)} /> اعتماد تكلفة صفرية صريحة</label>
              <label>من أجرى الجرد<input value={preparedBy} onChange={(event) => setPreparedBy(event.target.value)} /></label>
              <label>ملاحظات<textarea value={notes} onChange={(event) => setNotes(event.target.value)} /></label>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr><th>الوحدة</th><th>المعامل القديم</th><th>معامل عشري مؤكد</th><th>سعر البيع</th><th>وحدة شراء</th><th>تأكيد المعامل</th></tr>
                  </thead>
                  <tbody>
                    {lines.map((line, index) => (
                      <tr key={line.product_unit_id}>
                        <td>{line.unit_name}</td>
                        <td>{line.pieces_per_unit}</td>
                        <td><input value={line.conversion_factor} onChange={(event) => setLines(lines.map((item, itemIndex) => itemIndex === index ? { ...item, conversion_factor: event.target.value } : item))} /></td>
                        <td><input value={line.selling_price} onChange={(event) => setLines(lines.map((item, itemIndex) => itemIndex === index ? { ...item, selling_price: event.target.value } : item))} /></td>
                        <td><input type="checkbox" checked={line.is_purchase_unit} onChange={(event) => setLines(lines.map((item, itemIndex) => itemIndex === index ? { ...item, is_purchase_unit: event.target.checked } : { ...item, is_purchase_unit: event.target.checked ? false : item.is_purchase_unit }))} /></td>
                        <td><input type="checkbox" checked={line.conversion_confirmed} onChange={(event) => setLines(lines.map((item, itemIndex) => itemIndex === index ? { ...item, conversion_confirmed: event.target.checked } : item))} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="actions">
                <button className="btn btn-primary" type="submit">حفظ المسودة</button>
                <button className="btn btn-muted" type="button" onClick={onPrices}>حفظ أسعار البيع فقط</button>
              </div>
              <label>اسم المراجع أو المعتمد<input value={personName} onChange={(event) => setPersonName(event.target.value)} /></label>
              <div className="actions">
                <button className="btn btn-muted" type="button" onClick={() => post("review", { name: personName })}>تعليم كمراجعة</button>
                <button className="btn btn-green" type="button" onClick={() => post("approve", { name: personName })}>اعتماد بلا ترحيل</button>
                <button className="btn btn-dark" type="button" onClick={() => post("revalidation")}>يلزم جرد عند التحويل</button>
                <button className="btn btn-muted" type="button" onClick={() => post("reopen")}>إعادة فتح المسودة</button>
                <button className="btn btn-muted" type="button" onClick={() => post("revise")}>مراجعة جديدة بعد الاعتماد</button>
              </div>
            </form>
          ) : <p className="hint">اختر منتجاً لتهيئة وحدته وجرده.</p>}
        </section>
      </div>
    </div>
  );
}
