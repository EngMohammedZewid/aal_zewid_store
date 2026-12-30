import { FormEvent, useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { money, UNIT_OPTIONS, unitLabel } from "../constants";
import { BASE_UNIT_PRESETS, conversionFactorError } from "../decimalPolicy";
import { Category } from "./CategoriesManager";
import { Modal } from "./Modal";

export type ProductRecord = {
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
  is_service?: boolean;
  investor_id?: number | null;
  investor_name?: string | null;
};
export type OperationMode = { state: string | null; decimal_posting: boolean; legacy_stock_writes: boolean; inventory_authority: string };
export type SupplierOption = { id: number; name: string };

type UnitRow = {
  key: number;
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
  units: Array<{ id: number; unit_name: string; conversion_factor: string | null; calculated_unit_cost: string | null; costing_verified: boolean }>;
};
type FieldErrors = Partial<Record<"name" | "sku" | "cost" | "selling" | "stock" | "reorder" | "units", string>>;

const ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩";
const SKU_MAX = 40;
const NAME_MAX = 120;
let rowKey = 0;

function normalizeNumber(value: string) {
  return value
    .trim()
    .replace(/[٠-٩]/g, (digit) => String(ARABIC_DIGITS.indexOf(digit)))
    .replace(/[٫,]/g, ".");
}

function parseAmount(value: string): number | null {
  const text = normalizeNumber(value);
  if (text === "" || !/^\d+(\.\d{1,2})?$/.test(text)) return null;
  return Number(text);
}

function parseCount(value: string): number | null {
  const text = normalizeNumber(value);
  if (text === "" || !/^\d+$/.test(text)) return null;
  return Number(text);
}

export function nameKey(name: string) {
  return name
    .replace(/[ً-ْٰـ]/g, "")
    .replace(/[أإآٱ]/g, "ا")
    .replace(/ى/g, "ي")
    .replace(/ة/g, "ه")
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
}

function newRow(unit_name = "Carton", is_default = false): UnitRow {
  rowKey += 1;
  return { key: rowKey, unit_name, pieces: unit_name === "Piece" ? "1" : "", cost: "", selling: "", is_default, decimalConversion: "" };
}

function isBaseRow(row: UnitRow, baseUnitName: string, decimalInventory: boolean) {
  // Decimal inventory measures every unit against the configured base unit.
  // Legacy inventory has no base unit, so the one-piece row plays that role.
  return decimalInventory ? row.unit_name === baseUnitName : normalizeNumber(row.pieces) === "1";
}

export function ProductEditor({
  product,
  categories,
  suppliers,
  products,
  mode,
  stockFromPurchase = false,
  onSaved,
  onClose,
  onManageCategories,
}: {
  product: ProductRecord | null;
  categories: Category[];
  suppliers: SupplierOption[];
  products: ProductRecord[];
  mode: OperationMode | null;
  /** The product is being added from a purchase invoice, which will bring its stock. */
  stockFromPurchase?: boolean;
  onSaved: (message: string, keepOpen: boolean, productId: number) => Promise<void>;
  onClose: () => void;
  onManageCategories: () => void;
}) {
  const isNew = product === null;
  const decimalInventory = Boolean(mode && !mode.legacy_stock_writes);
  const costLocked = decimalInventory && !isNew;
  const stockLocked = decimalInventory || stockFromPurchase;

  const [name, setName] = useState(product?.name ?? "");
  const [sku, setSku] = useState(product?.sku ?? "");
  const [categoryId, setCategoryId] = useState(product?.category_id ? String(product.category_id) : "");
  const [supplierId, setSupplierId] = useState(product?.supplier_id ? String(product.supplier_id) : "");
  const [cost, setCost] = useState(product ? String(product.cost_price) : "");
  const [selling, setSelling] = useState(product ? String(product.selling_price) : "");
  const [stock, setStock] = useState(product ? String(product.stock_quantity) : "0");
  const [reorder, setReorder] = useState(product ? String(product.reorder_level) : "5");
  const [isService, setIsService] = useState(Boolean(product?.is_service));
  const [investorId, setInvestorId] = useState(product?.investor_id ? String(product.investor_id) : "");
  const [investors, setInvestors] = useState<Array<{ id: number; name: string }>>([]);
  const [baseUnitName, setBaseUnitName] = useState("Piece");
  const [units, setUnits] = useState<UnitRow[]>(() => [newRow("Piece", true)]);
  const [unitConfig, setUnitConfig] = useState<UnitConfiguration | null>(null);
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadingUnits, setLoadingUnits] = useState(!isNew);

  useEffect(() => {
    if (decimalInventory) return;
    api<Array<{ id: number; name: string }>>("/api/investors")
      .then(setInvestors)
      .catch(() => setError("تعذر تحميل الممولين. اقفل الشاشة وافتحها تاني."));
  }, [decimalInventory]);

  useEffect(() => {
    if (!product) return;
    let cancelled = false;
    Promise.all([
      api<Array<{ id: number; unit_name: string; pieces_per_unit: number; cost_price: number; selling_price: number; is_default: number }>>(`/api/products/${product.id}/units`),
      api<UnitConfiguration>(`/api/products/${product.id}/unit-configuration`),
    ])
      .then(([existing, configuration]) => {
        if (cancelled) return;
        setUnitConfig(configuration);
        setBaseUnitName(configuration.base_unit_name || "Piece");
        const conversions = new Map(configuration.units.map((unit) => [unit.id, unit.conversion_factor || ""]));
        const rows = existing
          .map((unit) => {
            rowKey += 1;
            return {
              key: rowKey,
              productUnitId: unit.id,
              unit_name: unit.unit_name,
              pieces: String(unit.pieces_per_unit),
              cost: String(unit.cost_price),
              selling: String(unit.selling_price),
              is_default: Boolean(unit.is_default),
              decimalConversion: conversions.get(unit.id) || "",
            };
          })
          .sort((left, right) => {
            const baseName = configuration.base_unit_name;
            const rank = (row: UnitRow) => (baseName ? row.unit_name === baseName : row.pieces === "1") ? 1 : 0;
            return rank(right) - rank(left);
          });
        setUnits(rows.length ? rows : [newRow("Piece", true)]);
      })
      .catch((err) => setError(err instanceof ApiError ? err.message : "تعذر تحميل وحدات المنتج."))
      .finally(() => { if (!cancelled) setLoadingUnits(false); });
    return () => { cancelled = true; };
  }, [product]);

  const category = categories.find((row) => String(row.id) === categoryId) || null;
  const costValue = parseAmount(cost);
  const sellingValue = parseAmount(selling);
  const profit = costValue !== null && sellingValue !== null ? sellingValue - costValue : null;
  const marginPercent = profit !== null && sellingValue ? (profit / sellingValue) * 100 : null;

  const duplicate = useMemo(() => {
    const key = nameKey(name);
    if (!key) return null;
    return products.find((row) => row.id !== product?.id && nameKey(row.name) === key) || null;
  }, [name, products, product]);

  const warnings = [
    duplicate ? `يوجد منتج بنفس الاسم: «${duplicate.name}» (${duplicate.sku}).` : null,
    sellingValue === 0 ? "سعر البيع صفر." : null,
    profit !== null && profit < 0 ? "سعر البيع أقل من التكلفة، والمنتج سيُباع بخسارة." : null,
  ].filter(Boolean) as string[];

  const skuHint = sku.trim()
    ? null
    : !isNew
      ? null
      : !category
        ? "اختر تصنيفاً له رمز ليتولّد SKU تلقائياً، أو اكتب SKU يدوياً."
        : category.next_sku
          ? `سيتولّد تلقائياً: ${category.next_sku}`
          : `التصنيف «${category.name}» ليس له رمز. اكتب SKU أو أضف رمزاً للتصنيف.`;

  function changeBaseUnit(unitName: string) {
    setBaseUnitName(unitName);
    if (isNew) {
      setUnits((rows) => rows.map((row, index) => (index === 0 && row.unit_name === baseUnitName ? { ...row, unit_name: unitName, pieces: "1" } : row)));
    }
  }

  function updateRow(key: number, patch: Partial<UnitRow>) {
    setUnits((rows) => rows.map((row) => (row.key === key ? { ...row, ...patch } : row)));
    setFieldErrors((errors) => ({ ...errors, units: undefined }));
    setError("");
  }

  function setDefault(key: number) {
    setUnits((rows) => rows.map((row) => ({ ...row, is_default: row.key === key })));
  }

  function removeRow(key: number) {
    setUnits((rows) => {
      const next = rows.filter((row) => row.key !== key);
      if (next.length && !next.some((row) => row.is_default)) next[0] = { ...next[0], is_default: true };
      return next;
    });
  }

  function suggested(row: UnitRow, base: number | null) {
    const pieces = Number(normalizeNumber(row.pieces));
    if (base === null || !pieces) return "";
    return (base * pieces).toFixed(2);
  }

  function validate(): FieldErrors {
    const errors: FieldErrors = {};
    const cleanName = name.trim();
    if (!cleanName) errors.name = "اسم المنتج مطلوب.";
    else if (cleanName.length > NAME_MAX) errors.name = `الاسم أطول من ${NAME_MAX} حرفاً.`;
    const cleanSku = sku.trim();
    if (!cleanSku && !isNew) errors.sku = "SKU مطلوب.";
    else if (/\s/.test(cleanSku)) errors.sku = "SKU لا يجب أن يحتوي على مسافات.";
    else if (cleanSku.length > SKU_MAX) errors.sku = `SKU أطول من ${SKU_MAX} حرفاً.`;
    else if (cleanSku && products.some((row) => row.id !== product?.id && row.sku.toLowerCase() === cleanSku.toLowerCase())) errors.sku = "SKU مستخدم لمنتج آخر.";
    else if (!cleanSku && isNew && !category?.next_sku) errors.sku = "اكتب SKU أو اختر تصنيفاً له رمز.";
    if (!costLocked && costValue === null) errors.cost = "أدخل سعر تكلفة صحيحاً (رقم موجب، حتى خانتين عشريتين).";
    if (sellingValue === null) errors.selling = "أدخل سعر بيع صحيحاً (رقم موجب، حتى خانتين عشريتين).";
    if (!stockLocked && !isService && parseCount(stock) === null) errors.stock = "الكمية رقم صحيح موجب.";
    if (!isService && parseCount(reorder) === null) errors.reorder = "حد التنبيه رقم صحيح موجب.";
    const names = new Set<string>();
    for (const row of units) {
      const pieces = Number(normalizeNumber(row.pieces));
      if (!row.pieces.trim() || !(pieces > 0)) { errors.units = `أدخل عدد القطع لوحدة «${unitLabel(row.unit_name)}».`; break; }
      if (names.has(row.unit_name)) { errors.units = `الوحدة «${unitLabel(row.unit_name)}» مكررة.`; break; }
      names.add(row.unit_name);
      if (!isBaseRow(row, baseUnitName, decimalInventory) && ((row.cost.trim() && parseAmount(row.cost) === null) || (row.selling.trim() && parseAmount(row.selling) === null))) {
        errors.units = `سعر وحدة «${unitLabel(row.unit_name)}» غير صحيح.`; break;
      }
      const conversionError = conversionFactorError(row.decimalConversion);
      if (conversionError) { errors.units = conversionError; break; }
    }
    if (!errors.units && units.length && units.filter((row) => row.is_default).length !== 1) errors.units = "اختر وحدة افتراضية واحدة.";
    return errors;
  }

  async function submit(event: FormEvent<HTMLFormElement>, keepOpen = false) {
    event.preventDefault();
    if (busy) return;
    setNotice("");
    const errors = validate();
    setFieldErrors(errors);
    if (Object.values(errors).some(Boolean)) {
      setError("راجع الحقول المحددة بالأحمر.");
      return;
    }
    if (warnings.length && !window.confirm(`${warnings.join("\n")}\n\nهل تريد الحفظ؟`)) return;
    setBusy(true);
    setError("");
    const payload = {
      sku: sku.trim(),
      name: name.trim(),
      category_id: categoryId ? Number(categoryId) : null,
      supplier_id: supplierId ? Number(supplierId) : null,
      cost_price: costLocked ? Number(product?.cost_price ?? 0) : costValue,
      selling_price: sellingValue,
      stock_quantity: stockLocked || isService ? Number(product?.stock_quantity ?? 0) : parseCount(stock),
      reorder_level: isService ? 0 : parseCount(reorder),
      ...(decimalInventory ? {} : { is_service: isService, investor_id: investorId && !isService ? Number(investorId) : null }),
      base_unit_name: isNew && decimalInventory ? baseUnitName : undefined,
      units: units.map((row) => ({
        unit_name: row.unit_name,
        pieces_per_unit: Number(normalizeNumber(row.pieces)),
        cost_price: isBaseRow(row, baseUnitName, decimalInventory) || !row.cost.trim() ? null : parseAmount(row.cost),
        selling_price: isBaseRow(row, baseUnitName, decimalInventory) || !row.selling.trim() ? null : parseAmount(row.selling),
        is_default: row.is_default,
      })),
    };
    try {
      let productId = product?.id ?? 0;
      let savedSku = payload.sku;
      if (isNew) {
        const created = await api<{ id: number; sku: string }>("/api/products", { method: "POST", body: JSON.stringify(payload) });
        productId = created.id;
        savedSku = created.sku;
      } else {
        await api(`/api/products/${productId}`, { method: "PUT", body: JSON.stringify(payload) });
      }
      const conversions = units.filter((row) => row.decimalConversion.trim());
      if (conversions.length) {
        const configuration = await api<UnitConfiguration>(`/api/products/${productId}/unit-configuration`);
        for (const row of conversions) {
          const match = configuration.units.find((unit) => unit.unit_name === row.unit_name);
          if (!match) continue;
          await api(`/api/products/${productId}/units/${match.id}/conversion`, {
            method: "PUT",
            body: JSON.stringify({ conversion_factor: row.decimalConversion.trim() }),
          });
        }
      }
      const message = isNew ? `تمت إضافة «${payload.name}» برقم ${savedSku}.` : `تم حفظ «${payload.name}».`;
      await onSaved(message, keepOpen, productId);
      if (keepOpen) {
        setName("");
        setSku("");
        setCost("");
        setSelling("");
        setStock("0");
        setUnits([newRow("Piece", true)]);
        setFieldErrors({});
        setNotice(`${message} أدخل المنتج التالي.`);
      }
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ المنتج.");
    } finally {
      setBusy(false);
    }
  }

  async function saveBaseUnit() {
    if (!product) return;
    try {
      await api(`/api/products/${product.id}/base-unit`, { method: "PUT", body: JSON.stringify({ unit_name: baseUnitName }) });
      setUnitConfig(await api<UnitConfiguration>(`/api/products/${product.id}/unit-configuration`));
      setNotice("تم حفظ الوحدة الأساسية.");
      setError("");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر حفظ الوحدة الأساسية.");
    }
  }

  const fieldClass = (key: keyof FieldErrors) => (fieldErrors[key] ? "field-invalid" : "");
  const clearField = (key: keyof FieldErrors) => {
    setFieldErrors((errors) => ({ ...errors, [key]: undefined }));
    setError("");
  };

  return (
    <Modal title={isNew ? "إضافة منتج" : `تعديل «${product?.name}»`} onClose={onClose} wide>
      <form className="product-editor" onSubmit={(event) => submit(event)} noValidate>
        {notice && <div className="success" role="status">{notice}</div>}

        <section className="pe-section">
          <h3>البيانات الأساسية</h3>
          <div className="pe-grid">
            <label className="pe-span-2">اسم المنتج *
              <input value={name} maxLength={NAME_MAX} className={fieldClass("name")} autoFocus={isNew} placeholder="مياه معدنية 600 مل" onChange={(event) => { setName(event.target.value); clearField("name"); }} />
              {fieldErrors.name ? <span className="field-error">{fieldErrors.name}</span> : duplicate && <span className="field-warning">يوجد منتج بنفس الاسم: {duplicate.sku}</span>}
            </label>
            <div className="pe-field">
              <label>التصنيف
                <select value={categoryId} onChange={(event) => { setCategoryId(event.target.value); clearField("sku"); }}>
                  <option value="">بدون تصنيف</option>
                  {categories.map((row) => <option key={row.id} value={row.id}>{row.name || "(بدون اسم)"}{row.code ? ` — ${row.code}` : ""}</option>)}
                </select>
              </label>
              <button type="button" className="link-button" onClick={onManageCategories}>إدارة التصنيفات</button>
            </div>
            <label>SKU {isNew ? "(اختياري)" : "*"}
              <input value={sku} dir="ltr" maxLength={SKU_MAX} className={fieldClass("sku")} placeholder={category?.next_sku || "مثال: BEV0001"} onChange={(event) => { setSku(event.target.value); clearField("sku"); }} />
              {fieldErrors.sku ? <span className="field-error">{fieldErrors.sku}</span> : skuHint && <span className="field-hint">{skuHint}</span>}
            </label>
            <label>المورّد
              <select value={supplierId} onChange={(event) => setSupplierId(event.target.value)}>
                <option value="">بدون مورّد</option>
                {suppliers.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}
              </select>
            </label>
            {!decimalInventory && !stockFromPurchase && (
              <label>النوع
                <select value={isService ? "service" : "goods"} onChange={(event) => setIsService(event.target.value === "service")}>
                  <option value="goods">بضاعة لها مخزون</option>
                  <option value="service">خدمة بدون مخزون (زي التصوير)</option>
                </select>
              </label>
            )}
            {!decimalInventory && !isService && (
              <label>اتشرى بفلوس مين؟
                <select value={investorId} onChange={(event) => setInvestorId(event.target.value)}>
                  <option value="">فلوس المحل</option>
                  {investors.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}
                </select>
                {!isNew && investorId !== String(product?.investor_id ?? "") && <span className="field-hint">المخزون الموجود هينتقل للاختيار الجديد. المبيعات القديمة هتفضل على صاحبها.</span>}
              </label>
            )}
          </div>
        </section>

        <section className="pe-section">
          <h3>التسعير والمخزون <span className="pe-sub">لكل {unitLabel(baseUnitName)}</span></h3>
          <div className="pe-grid pe-grid-4">
            <label>سعر التكلفة *
              <input value={cost} dir="ltr" inputMode="decimal" className={fieldClass("cost")} readOnly={costLocked} placeholder="0.00" onChange={(event) => { setCost(event.target.value); clearField("cost"); }} />
              {fieldErrors.cost ? <span className="field-error">{fieldErrors.cost}</span> : costLocked && <span className="field-hint">تُحسب من متوسط تكلفة المشتريات.</span>}
            </label>
            <label>سعر البيع *
              <input value={selling} dir="ltr" inputMode="decimal" className={fieldClass("selling")} placeholder="0.00" onChange={(event) => { setSelling(event.target.value); clearField("selling"); }} />
              {fieldErrors.selling && <span className="field-error">{fieldErrors.selling}</span>}
            </label>
            {!isService && <label>الكمية الحالية
              <input value={stock} dir="ltr" inputMode="numeric" className={fieldClass("stock")} readOnly={stockLocked} onChange={(event) => { setStock(event.target.value); clearField("stock"); }} />
              {fieldErrors.stock ? <span className="field-error">{fieldErrors.stock}</span> : stockLocked && <span className="field-hint">{stockFromPurchase ? "تزيد عند استلام الفاتورة." : "تُعدَّل من تسوية المخزون."}</span>}
            </label>}
            {!isService && <label>حد التنبيه *
              <input value={reorder} dir="ltr" inputMode="numeric" className={fieldClass("reorder")} onChange={(event) => { setReorder(event.target.value); clearField("reorder"); }} />
              {fieldErrors.reorder ? <span className="field-error">{fieldErrors.reorder}</span> : <span className="field-hint">ينبّهك عندما يقل المخزون عنه.</span>}
            </label>}
          </div>
          <div className={`pe-margin ${profit !== null && profit < 0 ? "is-loss" : ""}`}>
            {profit === null
              ? "أدخل سعر التكلفة وسعر البيع لحساب الربح."
              : <>الربح لكل {unitLabel(baseUnitName)}: <strong dir="ltr">{money(profit)}</strong>{marginPercent !== null && <> · هامش الربح <strong dir="ltr">{marginPercent.toFixed(1)}%</strong></>}</>}
          </div>
        </section>

        <section className="pe-section">
          <div className="pe-section-head">
            <h3>وحدات البيع</h3>
            {(!isNew || decimalInventory) && (
              <div className="pe-base-unit">
                <label>الوحدة الأساسية
                  <select value={baseUnitName} onChange={(event) => changeBaseUnit(event.target.value)}>
                    {BASE_UNIT_PRESETS.map((unit) => <option key={unit} value={unit}>{unitLabel(unit)}</option>)}
                  </select>
                </label>
                {!isNew && <button type="button" className="btn btn-muted btn-small" onClick={saveBaseUnit}>حفظ</button>}
              </div>
            )}
          </div>
          <p className="field-hint pe-units-help">الوحدة التي عددها 1 تتبع سعر المنتج. لو تركت سعر وحدة أكبر فارغاً يُحسب تلقائياً = سعر القطعة × العدد.</p>
          {loadingUnits ? <p className="hint">جارٍ تحميل الوحدات…</p> : (
            <div className="table-wrap">
              <table className={`pe-units ${fieldErrors.units ? "has-error" : ""}`}>
                <thead>
                  <tr>
                    <th>الوحدة</th><th>عدد القطع</th><th>سعر التكلفة</th><th>سعر البيع</th>
                    {decimalInventory && <th>معامل عشري</th>}
                    <th>افتراضية</th><th></th>
                  </tr>
                </thead>
                <tbody>
                  {units.map((row) => {
                    const base = isBaseRow(row, baseUnitName, decimalInventory);
                    const computed = unitConfig?.units.find((unit) => unit.id === row.productUnitId);
                    return (
                      <tr key={row.key}>
                        <td>
                          <select aria-label="الوحدة" value={row.unit_name} onChange={(event) => updateRow(row.key, { unit_name: event.target.value })}>
                            {UNIT_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                          </select>
                        </td>
                        <td><input aria-label="عدد القطع" value={row.pieces} dir="ltr" inputMode="decimal" placeholder="العدد" onChange={(event) => updateRow(row.key, { pieces: event.target.value })} /></td>
                        <td>{base
                          ? <span className="pe-follow" dir="ltr">{costValue !== null ? money(costValue) : "—"}</span>
                          : <input aria-label="تكلفة الوحدة" value={row.cost} dir="ltr" inputMode="decimal" placeholder={suggested(row, costValue)} onChange={(event) => updateRow(row.key, { cost: event.target.value })} />}
                          {decimalInventory && computed?.costing_verified && <span className="field-hint">محسوبة: {computed.calculated_unit_cost}</span>}
                        </td>
                        <td>{base
                          ? <span className="pe-follow" dir="ltr">{sellingValue !== null ? money(sellingValue) : "—"}</span>
                          : <input aria-label="سعر بيع الوحدة" value={row.selling} dir="ltr" inputMode="decimal" placeholder={suggested(row, sellingValue)} onChange={(event) => updateRow(row.key, { selling: event.target.value })} />}
                        </td>
                        {decimalInventory && <td>{base
                          ? <span className="pe-follow">1</span>
                          : <input aria-label="معامل التحويل العشري" value={row.decimalConversion} dir="ltr" inputMode="decimal" placeholder="اختياري" onChange={(event) => updateRow(row.key, { decimalConversion: event.target.value })} />}</td>}
                        <td className="pe-center"><input type="radio" name="default-unit" aria-label={`${unitLabel(row.unit_name)} افتراضية`} checked={row.is_default} onChange={() => setDefault(row.key)} /></td>
                        <td className="pe-center">
                          {!row.productUnitId && !base && (
                            <button type="button" className="icon-button" aria-label={`حذف وحدة ${unitLabel(row.unit_name)}`} onClick={() => removeRow(row.key)}>✕</button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          {fieldErrors.units && <span className="field-error">{fieldErrors.units}</span>}
          <button type="button" className="btn btn-muted btn-small pe-add-unit" onClick={() => setUnits((rows) => [...rows, newRow(rows.some((row) => row.unit_name === "Carton") ? "Pack" : "Carton")])}>+ إضافة وحدة</button>
        </section>

        <footer className="pe-footer">
          <div className="pe-messages">
            {error && <div className="error" role="alert">{error}</div>}
            {!error && warnings.length > 0 && <div className="note">{warnings.join(" ")}</div>}
          </div>
          <div className="pe-actions">
            <button type="button" className="btn btn-muted" onClick={onClose}>إلغاء</button>
            {isNew && <button type="button" className="btn btn-muted" disabled={busy || loadingUnits} onClick={(event) => submit(event as unknown as FormEvent<HTMLFormElement>, true)}>حفظ وإضافة آخر</button>}
            <button type="submit" className="btn btn-primary" disabled={busy || loadingUnits}>{busy ? "جارٍ الحفظ…" : isNew ? "حفظ المنتج" : "حفظ التعديلات"}</button>
          </div>
        </footer>
      </form>
    </Modal>
  );
}
