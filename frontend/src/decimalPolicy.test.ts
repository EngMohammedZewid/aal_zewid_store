import assert from "node:assert/strict";
import test from "node:test";

import { preferredPurchaseConversion } from "./decimalPolicy.ts";

test("configured decimal conversion takes precedence over the legacy piece count", () => {
  assert.equal(preferredPurchaseConversion({ conversion_factor_decimal: "24.5000", pieces_per_unit: 24 }), "24.5000");
});

test("legacy piece count is used only when no decimal conversion is configured", () => {
  assert.equal(preferredPurchaseConversion({ conversion_factor_decimal: null, pieces_per_unit: 24 }), "24");
  assert.equal(preferredPurchaseConversion({ conversion_factor_decimal: "  ", pieces_per_unit: 6 }), "6");
});
