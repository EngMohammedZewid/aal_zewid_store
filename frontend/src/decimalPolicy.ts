/** Decimal policy shared with core/decimals.py.

Fractional sale posting and weighted average costing stay off. Quantity and
conversion settings saved from inventory are configuration only.
*/
export const QUANTITY_PLACES = 4;
export const CONVERSION_PLACES = 4;
export const CURRENCY_PLACES = 2;
export const AVERAGE_COST_PLACES = 6;
export const ROUNDING = "half-up";
export const FRACTIONAL_POSTING_ENABLED = false;
export const WEIGHTED_AVERAGE_COST_ENABLED = false;

export const BASE_UNIT_PRESETS = ["Sheet", "Piece", "Kilogram", "Meter"];

export function conversionFactorError(value: string): string | null {
  return scaledDecimalError(value, CONVERSION_PLACES, "معامل التحويل", true);
}

export function purchaseQuantityError(value: string): string | null {
  return scaledDecimalError(value, QUANTITY_PLACES, "كمية الشراء", false);
}

export function purchaseCostError(value: string): string | null {
  return scaledDecimalError(value, CURRENCY_PLACES, "تكلفة وحدة الشراء", false);
}

export function preferredPurchaseConversion(unit: {
  conversion_factor_decimal?: string | null;
  pieces_per_unit?: number | null;
}): string {
  const configured = unit.conversion_factor_decimal?.trim() ?? "";
  if (configured !== "") return configured;
  if (unit.pieces_per_unit === null || unit.pieces_per_unit === undefined || Number.isNaN(unit.pieces_per_unit)) return "";
  return String(unit.pieces_per_unit);
}

function scaledDecimalError(value: string, places: number, label: string, blankAllowed: boolean): string | null {
  const text = value.trim();
  if (text === "") return blankAllowed ? null : `${label} مطلوب.`;
  if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(text)) return `${label} غير صالح.`;
  const negative = text.startsWith("-");
  const unsigned = text.replace(/^[+-]/, "");
  const [whole, fraction = ""] = unsigned.endsWith(".")
    ? [unsigned.slice(0, -1), ""]
    : unsigned.split(".");
  const significantFraction = fraction.replace(/0+$/, "");
  if (significantFraction.length > places) return `${label} يتجاوز عدد الخانات العشرية المسموح.`;
  if (/^0*$/.test(`${whole}${fraction}`)) return `${label} يجب أن يكون أكبر من صفر.`;
  if (negative) return `${label} يجب أن يكون أكبر من صفر.`;
  return null;
}
