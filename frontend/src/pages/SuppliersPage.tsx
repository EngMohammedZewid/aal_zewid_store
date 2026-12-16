import { FormEvent, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { Modal } from "../components/Modal";
import { money } from "../constants";
import { conversionFactorError, preferredPurchaseConversion, purchaseCostError, purchaseQuantityError } from "../decimalPolicy";

type Supplier = { id: number; name: string; contact_person: string | null; phone: string | null; email: string | null; address: string | null };
type Product = { id: number; name: string; sku: string; cost_price: number };
type ProductUnit = { id: number; unit_name: string; pieces_per_unit: number; conversion_factor_decimal?: string | null };
type PO = { id: number; po_date: string; supplier_name: string; total_cost: number; status: string };
type POItem = { id: number; product_name: string; sku: string; quantity: number; unit_cost: number; quantity_decimal?: string | null; conversion_factor_decimal?: string | null; base_quantity_decimal?: string | null; base_unit_cost?: string | null };
type OperationMode = { decimal_posting: boolean; legacy_stock_writes: boolean; state: string | null };
type Quote = {
  quantity_decimal: string;
  conversion_factor_decimal: string;
  purchase_unit_cost_decimal: string;
  base_quantity_decimal: string;
  line_total_decimal: string;
  base_unit_cost: string;
  weighted_average_cost_enabled: boolean;
  weighted_average_preview: string | null;
};
type DraftItem = Quote & { product_id: number; purchase_unit_id: number; name: string };

export function SuppliersPage() {
  const [tab, setTab] = useState<"suppliers" | "orders">("suppliers");
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [orders, setOrders] = useState<PO[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  const [adding, setAdding] = useState(false);
  const [creating, setCreating] = useState(false);
  const [supplierId, setSupplierId] = useState("");
  const [productId, setProductId] = useState("");
  const [purchaseUnitId, setPurchaseUnitId] = useState("");
  const [productUnits, setProductUnits] = useState<ProductUnit[]>([]);
  const [quantity, setQuantity] = useState("1");
  const [conversion, setConversion] = useState("");
  const [unitCost, setUnitCost] = useState("0");
  const [draft, setDraft] = useState<DraftItem[]>([]);
  const [preview, setPreview] = useState<Quote | null>(null);
  const [details, setDetails] = useState<{ po: PO; items: POItem[] } | null>(null);
  const [error, setError] = useState("");
  const [mode, setMode] = useState<OperationMode | null>(null);
  const [returnQty, setReturnQty] = useState<Record<number, string>>({});

  async function load() {
    const [nextSuppliers, nextOrders, nextProducts] = await Promise.all([
      api<Supplier[]>("/api/suppliers"),
      api<PO[]>("/api/purchase-orders"),
      api<Product[]>("/api/products"),
    ]);
    setSuppliers(nextSuppliers);
    setOrders(nextOrders);
    api<OperationMode>("/api/operations/mode").then(setMode).catch(() => setMode(null));
    setProducts(nextProducts);
  }

  useEffect(() => { load(); }, []);

  async function saveSupplier(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    try {
      await api("/api/suppliers", {
        method: "POST",
        body: JSON.stringify({
          name: form.get("name"),
          contact_person: form.get("contact_person"),
          phone: form.get("phone"),
          email: form.get("email"),
          address: form.get("address"),
        }),
      });
      setAdding(false);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ المورّد");
    }
  }

  function validatePurchaseInputs() {
    return purchaseQuantityError(quantity) || conversionFactorError(conversion) || (conversion.trim() === "" ? "معامل التحويل مطلوب." : null) || purchaseCostError(unitCost);
  }

  async function loadUnits(nextProductId: string) {
    setProductId(nextProductId);
    setPurchaseUnitId("");
    setConversion("");
    setPreview(null);
    if (!nextProductId) {
      setProductUnits([]);
      return;
    }
    const units = await api<ProductUnit[]>(`/api/products/${nextProductId}/units`);
    setProductUnits(units);
  }

  function chooseUnit(nextUnitId: string) {
    setPurchaseUnitId(nextUnitId);
    const unit = productUnits.find((item) => item.id === Number(nextUnitId));
    setConversion(unit ? preferredPurchaseConversion(unit) : "");
    setPreview(null);
  }

  async function previewLine() {
    const message = validatePurchaseInputs();
    if (!purchaseUnitId) {
      setError("اختر وحدة الشراء.");
      setPreview(null);
      return;
    }
    if (message) {
      setError(message);
      setPreview(null);
      return;
    }
    try {
      const quote = await api<Quote>("/api/purchase-orders/cost-preview", {
        method: "POST",
        body: JSON.stringify({
          product_id: Number(productId),
          purchase_unit_id: Number(purchaseUnitId),
          quantity: quantity.trim(),
          conversion_factor: conversion.trim(),
          purchase_unit_cost: unitCost.trim(),
        }),
      });
      setPreview(quote);
      setError("");
    } catch (err) {
      setPreview(null);
      setError(err instanceof ApiError ? err.message : "تعذر حساب تكلفة الشراء");
    }
  }

  function addDraft() {
    const product = products.find((item) => item.id === Number(productId));
    if (!product || !preview || !purchaseUnitId) {
      setError("اعرض تكلفة السطر قبل إضافته.");
      return;
    }
    setDraft([...draft, { ...preview, product_id: product.id, purchase_unit_id: Number(purchaseUnitId), name: product.name }]);
    setPreview(null);
    setError("");
  }

  async function saveOrder() {
    try {
      await api("/api/purchase-orders/decimal", {
        method: "POST",
        body: JSON.stringify({
          supplier_id: Number(supplierId),
          items: draft.map((item) => ({
            product_id: item.product_id,
            purchase_unit_id: item.purchase_unit_id,
            quantity: item.quantity_decimal,
            conversion_factor: item.conversion_factor_decimal,
            purchase_unit_cost: item.purchase_unit_cost_decimal,
          })),
        }),
      });
      setCreating(false);
      setDraft([]);
      setPreview(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر إنشاء أمر الشراء");
    }
  }

  async function receive(po: PO) {
    try {
      if (mode?.decimal_posting) {
        await api(`/api/purchase-orders/${po.id}/receive-decimal`, { method: "POST", body: JSON.stringify({ posting_key: crypto.randomUUID() }) });
      } else if (mode?.legacy_stock_writes) {
        await api(`/api/purchase-orders/${po.id}/receive`, { method: "POST" });
      } else {
        setError(mode?.state === "CUTOVER_FROZEN" ? "المخزون مجمّد. الاستلام متوقف حتى اعتماد الرصيد العشري." : "استلام الكميات العشرية غير متاح في هذا الوضع.");
        return;
      }
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر الاستلام");
    }
  }

  async function returnPurchase(item: POItem) {
    const quantity = (returnQty[item.id] || "").trim();
    if (!quantity) {
      setError("أدخل كمية مرتجع الشراء.");
      return;
    }
    try {
      await api("/api/purchase-returns/decimal", {
        method: "POST",
        body: JSON.stringify({ purchase_order_item_id: item.id, quantity, posting_key: crypto.randomUUID() }),
      });
      setError("");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر مرتجع الشراء");
    }
  }

  async function view(po: PO) {
    const items = await api<POItem[]>(`/api/purchase-orders/${po.id}/items`);
    setDetails({ po, items });
  }

  return (
    <div>
      <div className="page-head"><h1>المورّدون وطلبات الشراء</h1></div>
      {error && <div className="error">{error}</div>}
      <div className="tabs">
        <button className={tab === "suppliers" ? "active" : ""} onClick={() => setTab("suppliers")}>دليل المورّدين</button>
        <button className={tab === "orders" ? "active" : ""} onClick={() => setTab("orders")}>أوامر الشراء</button>
      </div>
      {tab === "suppliers" ? (
        <section className="panel">
          <div className="page-head"><h2>الشركات والمورّدون</h2><button className="btn btn-primary" onClick={() => setAdding(true)}>+ إضافة مورّد جديد</button></div>
          <table>
            <thead><tr><th>الرقم</th><th>الاسم</th><th>المسؤول</th><th>الهاتف</th><th>البريد</th><th>العنوان</th></tr></thead>
            <tbody>{suppliers.map((supplier) => <tr key={supplier.id}><td>{supplier.id}</td><td>{supplier.name}</td><td>{supplier.contact_person || "—"}</td><td>{supplier.phone || "—"}</td><td>{supplier.email || "—"}</td><td>{supplier.address || "—"}</td></tr>)}</tbody>
          </table>
        </section>
      ) : (
        <section className="panel">
          <div className="page-head"><h2>سجل أوامر الشراء</h2><button className="btn btn-green" onClick={() => setCreating(true)}>إنشاء أمر شراء</button></div>
          <table>
            <thead><tr><th>الرقم</th><th>التاريخ</th><th>المورّد</th><th>التكلفة</th><th>الحالة</th><th></th></tr></thead>
            <tbody>
              {orders.map((order) => (
                <tr key={order.id}>
                  <td>{order.id}</td><td>{order.po_date}</td><td>{order.supplier_name}</td><td>{money(order.total_cost)}</td>
                  <td className={order.status === "تم الاستلام" ? "status-open" : "status-closed"}>{order.status}</td>
                  <td>
                    <button className="btn btn-muted" onClick={() => view(order)}>التفاصيل</button>{" "}
                    <button className="btn btn-primary" disabled={order.status === "تم الاستلام"} onClick={() => receive(order)}>تسجيل الاستلام</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {adding && (
        <Modal title="إضافة مورّد" onClose={() => setAdding(false)}>
          <form className="form-grid" onSubmit={saveSupplier}>
            <label>اسم الشركة<input name="name" required /></label>
            <label>الشخص المسؤول<input name="contact_person" /></label>
            <label>الهاتف<input name="phone" required /></label>
            <label>البريد<input name="email" /></label>
            <label>العنوان<input name="address" /></label>
            <button className="btn btn-primary" type="submit">حفظ</button>
          </form>
        </Modal>
      )}
      {creating && (
        <Modal title="أمر شراء جديد" onClose={() => setCreating(false)}>
          <div className="form-grid">
            <label>المورّد
              <select value={supplierId} onChange={(event) => setSupplierId(event.target.value)}>
                <option value="">اختر</option>
                {suppliers.map((supplier) => <option key={supplier.id} value={supplier.id}>{supplier.name}</option>)}
              </select>
            </label>
            <div className="toolbar">
              <select value={productId} onChange={(event) => loadUnits(event.target.value)}>
                <option value="">المنتج</option>
                {products.map((product) => <option key={product.id} value={product.id}>{product.name}</option>)}
              </select>
              <select value={purchaseUnitId} onChange={(event) => chooseUnit(event.target.value)}>
                <option value="">وحدة الشراء</option>
                {productUnits.map((unit) => <option key={unit.id} value={unit.id}>{unit.unit_name}</option>)}
              </select>
              <input type="text" inputMode="decimal" value={quantity} onChange={(event) => { setQuantity(event.target.value); setPreview(null); }} placeholder="كمية الشراء" />
              <input type="text" inputMode="decimal" value={conversion} onChange={(event) => { setConversion(event.target.value); setPreview(null); }} placeholder="معامل التحويل" />
              <input type="text" inputMode="decimal" value={unitCost} onChange={(event) => { setUnitCost(event.target.value); setPreview(null); }} placeholder="تكلفة وحدة الشراء" />
              <button className="btn btn-muted" type="button" onClick={previewLine}>معاينة</button>
              <button className="btn btn-muted" type="button" onClick={addDraft}>إضافة</button>
            </div>
            <p className="note">{mode?.decimal_posting
              ? "الاستلام يرحّل الكمية العشرية ومتوسط التكلفة بعد اعتماد الرصيد."
              : "أمر الشراء العشري يُحفظ للمعاينة. ترحيل الاستلام يعمل فقط بعد اعتماد الرصيد العشري وتوافق مؤشرات التشغيل."}</p>
            {preview && (
              <p className="note">
                الكمية الأساسية: {preview.base_quantity_decimal} — إجمالي التكلفة: {preview.line_total_decimal} — تكلفة الوحدة الأساسية: {preview.base_unit_cost}
                {" — "}متوسط التكلفة الجديد: {preview.weighted_average_preview ?? "غير متاح"}
              </p>
            )}
            <ul>{draft.map((item, index) => <li key={index}>{item.name} × {item.quantity_decimal} × {item.conversion_factor_decimal} = {item.base_quantity_decimal} بتكلفة {item.line_total_decimal}</li>)}</ul>
            <button className="btn btn-primary" disabled={!supplierId || draft.length === 0} onClick={saveOrder}>حفظ الأمر</button>
          </div>
        </Modal>
      )}
      {details && (
        <Modal title={`أمر شراء #${details.po.id}`} onClose={() => setDetails(null)}>
          <table>
            <thead><tr><th>المنتج</th><th>كمية الشراء</th><th>معامل التحويل</th><th>الكمية الأساسية</th><th>تكلفة وحدة الشراء</th><th>تكلفة الوحدة الأساسية</th><th>مرتجع</th></tr></thead>
            <tbody>{details.items.map((item) => <tr key={item.id}><td>[{item.sku}] {item.product_name}</td><td>{item.quantity_decimal ?? item.quantity}</td><td>{item.conversion_factor_decimal ?? "—"}</td><td>{item.base_quantity_decimal ?? "—"}</td><td>{item.unit_cost}</td><td>{item.base_unit_cost ?? "—"}</td><td>{mode?.decimal_posting && <><input value={returnQty[item.id] || ""} onChange={(event) => setReturnQty({ ...returnQty, [item.id]: event.target.value })} placeholder="كمية المرتجع" /><button className="btn btn-muted" onClick={() => returnPurchase(item)}>مرتجع</button></>}</td></tr>)}</tbody>
          </table>
        </Modal>
      )}
    </div>
  );
}
