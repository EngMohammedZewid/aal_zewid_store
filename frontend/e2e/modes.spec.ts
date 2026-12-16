import { expect, test } from "@playwright/test";

const expected = process.env.STAGING_MODE_BANNER || "";
const managerPassword = process.env.STORE_MANAGER_PASSWORD || "staging-manager-pass";

test("operating mode is visible and the server refuses the blocked write", async ({ page }) => {
  test.skip(!expected, "Mode banner is supplied by the staging mode runner.");
  await page.goto("/login");
  await page.getByLabel("اسم المستخدم").fill("manager");
  await page.getByLabel("كلمة المرور").fill(managerPassword);
  await page.getByRole("button", { name: "دخول" }).click();
  await expect(page.getByTestId("operating-mode")).toContainText(expected);

  await page.goto("/pos");
  if (expected.includes("مجمّد") || expected.includes("غير متوافقة")) {
    await expect(page.getByText(expected.includes("مجمّد") ? "المخزون مجمّد. البيع متوقف حتى اعتماد الرصيد العشري." : "البيع العشري غير متاح في هذا الوضع.")).toBeVisible();
    await page.getByRole("button", { name: "فتح جلسة" }).click();
    await page.getByLabel("الرصيد الافتتاحي").fill("10");
    await page.getByRole("button", { name: "فتح", exact: true }).click();
    const refused = await page.request.post("/api/pos/decimal-sales", {
      data: {
        posting_key: "mode-browser-refusal",
        payment_method: "كاش (نقدي)",
        discount: "0.00",
        items: [{ product_id: 1, product_unit_id: 1, quantity: "1", conversion_factor: "1", unit_price: "1.00" }],
      },
    });
    expect(refused.status()).not.toBe(401);
    const detail = await refused.text();
    expect(detail).toContain(expected.includes("مجمّد") ? "اعتماد الرصيد العشري" : "غير مفعّل");
  } else if (expected.includes("الترحيل العشري يعمل")) {
    await expect(page.getByText("المخزون مجمّد")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "فتح جلسة" })).toBeEnabled();
  } else {
    await expect(page.getByText("المخزون مجمّد")).toHaveCount(0);
    const created = await page.request.post("/api/products", {
      data: { sku: "LEGACY1", name: "Legacy Item", cost_price: 2, selling_price: 3, stock_quantity: 4, reorder_level: 1 },
    });
    expect(created.ok()).toBeTruthy();
    await page.reload();
    await page.getByRole("button", { name: "فتح جلسة" }).click();
    await page.getByLabel("الرصيد الافتتاحي").fill("10");
    await page.getByRole("button", { name: "فتح", exact: true }).click();
    const catalog = page.locator("section").filter({ has: page.getByRole("heading", { name: "الكتالوج" }) });
    await catalog.getByRole("cell", { name: "Legacy Item" }).click();
    await expect(page.getByText("نقطة البيع تعمل على الكميات الصحيحة")).toBeVisible();
    await page.getByRole("button", { name: "إضافة للسلة" }).click();
    await page.getByRole("button", { name: "تأكيد العملية" }).click();
    await expect(page.getByText("تم إصدار الفاتورة")).toBeVisible();
  }
});
