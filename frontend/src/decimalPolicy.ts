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

/** Blank is allowed because the inventory form omits an empty conversion. */
export function conversionFactorError(value: string): string | null {
  const text = value.trim();
  if (text === "") return null;
  if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(text)) return "معامل التحويل غير صالح.";
  const negative = text.startsWith("-");
  const unsigned = text.replace(/^[+-]/, "");
  const [whole, fraction = ""] = unsigned.endsWith(".")
    ? [unsigned.slice(0, -1), ""]
    : unsigned.split(".");
  const significantFraction = fraction.replace(/0+$/, "");
  if (significantFraction.length > CONVERSION_PLACES) return "معامل التحويل يقبل 4 خانات عشرية كحد أقصى.";
  if (/^0*$/.test(`${whole}${fraction}`)) return "معامل التحويل يجب أن يكون أكبر من صفر.";
  if (negative) return "معامل التحويل يجب أن يكون أكبر من صفر.";
  return null;
}
