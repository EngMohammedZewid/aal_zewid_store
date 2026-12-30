import { expect, test } from "@playwright/test";

const managerPassword = process.env.STORE_MANAGER_PASSWORD || "staging-manager-pass";

test("decimal staging covers inventory, purchasing, POS, returns, and reports", async ({ page }) => {
  await page.goto("/login");
  await expect(page.getByText("manager123")).toHaveCount(0);
  await expect(page.getByText("cashier123")).toHaveCount(0);
  await page.getByLabel("اسم المستخدم").fill("manager");
  await page.getByLabel("كلمة المرور").fill(managerPassword);
  await page.getByRole("button", { name: "دخول" }).click();
  await expect(page.getByTestId("operating-mode")).toContainText("الترحيل العشري يعمل");

  await page.getByRole("link", { name: "المخزون والمنتجات" }).click();
  await page.getByRole("button", { name: "إدارة التصنيفات" }).click();
  const categoriesModal = page.locator(".modal").filter({ hasText: "تصنيفات المنتجات" });
  await categoriesModal.getByLabel("الرمز").fill("SH");
  await categoriesModal.getByLabel("اسم التصنيف").fill("Paper");
  await categoriesModal.getByRole("button", { name: "إضافة" }).click();
  await expect(categoriesModal.getByRole("status")).toContainText("Paper");
  await expect(categoriesModal.getByRole("cell", { name: "SH", exact: true })).toBeVisible();
  await expect(categoriesModal.getByRole("cell", { name: "SH0001" })).toBeVisible();
  await categoriesModal.getByRole("button", { name: "إغلاق" }).click();

  await page.getByRole("button", { name: "إضافة منتج جديد" }).click();
  const productModal = page.locator(".modal").filter({ hasText: "إضافة منتج" });
  await productModal.getByLabel("اسم المنتج").fill("Staging Sheet");
  await productModal.getByLabel("التصنيف").selectOption({ label: "Paper — SH" });
  await productModal.getByLabel("سعر التكلفة").fill("10");
  await productModal.getByLabel("سعر البيع").fill("20");
  await productModal.getByLabel("حد التنبيه").fill("1");
  await expect(productModal.getByLabel("الكمية")).toHaveAttribute("readonly", "");
  await productModal.getByLabel("الوحدة الأساسية").selectOption("Sheet");
  await productModal.getByRole("button", { name: "إضافة وحدة" }).click();
  await productModal.getByLabel("الوحدة", { exact: true }).nth(1).selectOption("Piece");
  await productModal.getByLabel("عدد القطع").nth(1).fill("1");
  await productModal.getByLabel("سعر بيع الوحدة").fill("8");
  await productModal.getByLabel("معامل التحويل العشري").fill("0.2500");
  await productModal.getByRole("button", { name: "حفظ المنتج" }).click();
  await expect(page.getByRole("status")).toContainText("Staging Sheet");
  await expect(page.getByRole("cell", { name: "SH0001" })).toBeVisible();

  const productSearch = page.getByRole("searchbox", { name: "بحث في المنتجات" });
  await productSearch.fill("no such product");
  await expect(page.getByText("لا توجد منتجات تطابق البحث.")).toBeVisible();
  await productSearch.fill("sheet stag");
  await expect(page.getByRole("cell", { name: "SH0001" })).toBeVisible();
  await productSearch.fill("");

  await page.getByRole("cell", { name: "Staging Sheet" }).click();
  await page.getByRole("button", { name: "تعديل المحدد" }).click();
  const editModal = page.locator(".modal").filter({ hasText: "تعديل «Staging Sheet»" });
  await editModal.getByLabel("اسم المنتج").fill("Staging Sheet Revised");
  await expect(editModal.getByLabel("سعر التكلفة")).toHaveAttribute("readonly", "");
  await expect(editModal.getByLabel("الكمية")).toHaveAttribute("readonly", "");
  await editModal.getByRole("button", { name: "حفظ التعديلات" }).click();
  await expect(page.getByRole("cell", { name: "Staging Sheet Revised" })).toBeVisible();

  await page.getByRole("link", { name: "المورّدون والمشتريات" }).click();
  await page.getByRole("button", { name: "إضافة مورّد جديد" }).click();
  const supplierModal = page.locator(".modal").filter({ hasText: "إضافة مورّد" });
  await supplierModal.getByLabel("اسم الشركة").fill("Staging Supplier");
  await supplierModal.getByLabel("الهاتف").fill("0500000000");
  await supplierModal.getByRole("button", { name: "حفظ" }).click();
  await page.getByRole("button", { name: "أوامر الشراء" }).click();
  await page.getByRole("button", { name: "إنشاء أمر شراء" }).click();
  const orderModal = page.locator(".modal").filter({ hasText: "أمر شراء جديد" });
  await orderModal.getByLabel("المورّد").selectOption({ label: "Staging Supplier" });
  await orderModal.getByRole("combobox", { name: "المنتج" }).fill("revised");
  await orderModal.getByRole("option", { name: "Staging Sheet Revised" }).click();
  await expect(orderModal.getByRole("combobox", { name: "المنتج" })).toHaveValue("Staging Sheet Revised");
  await expect(orderModal.getByLabel("وحدة الشراء").locator("option")).toHaveCount(3);
  await orderModal.getByLabel("وحدة الشراء").selectOption({ index: 1 });
  await orderModal.getByPlaceholder("كمية الشراء").fill("4");
  await orderModal.getByPlaceholder("تكلفة وحدة الشراء").fill("5.00");
  await orderModal.getByRole("button", { name: "معاينة" }).click();
  await orderModal.getByRole("button", { name: "إضافة" }).click();
  await orderModal.getByRole("button", { name: "حفظ الأمر" }).click();
  await page.getByRole("button", { name: "تسجيل الاستلام" }).click();
  await expect(page.getByText("تم الاستلام").first()).toBeVisible();

  await page.goto("/pos");
  await page.getByRole("button", { name: "فتح جلسة" }).click();
  await page.getByLabel("الرصيد الافتتاحي").fill("100");
  await page.getByRole("button", { name: "فتح", exact: true }).click();
  const catalog = page.locator("section").filter({ has: page.getByRole("heading", { name: "الكتالوج" }) });
  await catalog.getByRole("cell", { name: "Staging Sheet Revised" }).click();
  const unitSelect = catalog.locator("select");
  async function chooseUnit(text: string) {
    const option = unitSelect.locator("option", { hasText: text });
    await expect(option).toHaveCount(1);
    await unitSelect.selectOption((await option.getAttribute("value")) || "");
  }
  await chooseUnit("قطعة");
  await catalog.locator("input").nth(1).fill("0.5");
  await page.getByRole("button", { name: "إضافة للسلة" }).click();
  await chooseUnit("لوح");
  await catalog.locator("input").nth(1).fill("1");
  await page.getByRole("button", { name: "إضافة للسلة" }).click();
  await page.getByLabel("كمية السلة").first().fill("0.5");
  await page.getByRole("button", { name: "معاينة الضريبة والخصم والمخزون" }).click();
  await expect(page.getByText("معاينة الخادم")).toBeVisible();
  await page.getByRole("button", { name: "تأكيد العملية" }).click();
  await expect(page.getByText("تم إصدار الفاتورة")).toBeVisible();

  await page.getByRole("button", { name: "استرجاع" }).click();
  const returnModal = page.locator(".modal").filter({ hasText: "فاتورة استرجاع" });
  await returnModal.getByPlaceholder("رقم الفاتورة الأصلية").fill("1");
  await returnModal.getByRole("button", { name: "بحث" }).click();
  await expect(returnModal.getByRole("columnheader", { name: "المتاح" })).toBeVisible();
  await returnModal.locator("tbody input").first().fill("0.25");
  await returnModal.getByRole("button", { name: "معاينة" }).click();
  await expect(returnModal.getByText("المتبقي بعد المرتجع")).toBeVisible();
  await returnModal.getByRole("button", { name: "اعتماد الاسترجاع" }).click();
  await expect(page.getByText(/تم إصدار (مرتجع عشري|فاتورة الاسترجاع)/)).toBeVisible();

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "أحدث العمليات والفواتير" })).toBeVisible();
  const inventoryCard = page.locator(".card").filter({ hasText: "إجمالي قيمة المخزون" });
  await expect(inventoryCard).not.toContainText("مجمّد");
  await expect(inventoryCard.locator("strong")).not.toHaveText("0.00");
  await page.getByRole("cell", { name: "عميل عام (نقدي)" }).click();
  const receiptModal = page.locator(".modal").filter({ hasText: "فاتورة مبيعات #1" });
  await expect(receiptModal.getByText("فواتير الاسترجاع (1)")).toBeVisible();
  await receiptModal.getByRole("button", { name: "إغلاق" }).click();

  await page.getByRole("link", { name: "عرض كل الفواتير" }).click();
  await expect(page.getByRole("heading", { name: "فواتير المبيعات" })).toBeVisible();
  await expect(page.locator(".card").filter({ hasText: "عدد الفواتير" })).toContainText("1");
  await expect(page.locator(".card").filter({ hasText: "مرتجع من هذه الفواتير" }).locator("strong")).not.toHaveText("0.00");
  await page.getByLabel("المرتجعات").selectOption("without");
  await expect(page.getByText("لا توجد فواتير تطابق البحث.")).toBeVisible();
  await page.getByLabel("المرتجعات").selectOption("with");
  await page.getByRole("cell", { name: "#1" }).click();
  await expect(page.locator(".modal").filter({ hasText: "فاتورة مبيعات #1" }).getByText("Staging Sheet Revised")).toBeVisible();
  await page.locator(".modal").getByRole("button", { name: "إغلاق" }).click();

  await page.goto("/analytics");
  await expect(page.getByText("صافي المبيعات", { exact: true })).toBeVisible();
  await expect(page.getByText("صافي تكلفة البضاعة", { exact: true })).toBeVisible();
  await expect(page.getByText("الربح بعد المرتجعات", { exact: true })).toBeVisible();
  await expect(page.getByText("يستبعد الضريبة المحصلة")).toBeVisible();
  await expect(page.getByRole("heading", { name: "الأرباح: هذا الشهر" })).toBeVisible();
  await page.getByRole("group", { name: "الفترة" }).getByRole("button", { name: "اليوم" }).click();
  await expect(page.getByRole("heading", { name: "الأرباح: اليوم" })).toBeVisible();
  await expect(page.locator(".card").filter({ hasText: "صافي المبيعات" }).first().locator("strong")).not.toHaveText("0.00");
  await expect(page.getByText("الضريبة المحصلة (ليست ربحاً)")).toBeVisible();
  await expect(page.getByRole("heading", { name: "أكثر 5 منتجات مبيعاً بوحدة الأساس" })).toBeVisible();
  const exportResponse = page.waitForResponse((response) => response.url().includes("/api/analytics/export.csv") && response.ok());
  await page.getByRole("button", { name: "تصدير التقرير (CSV)" }).click();
  const response = await exportResponse;
  let csv = await response.text();
  if (!csv) {
    csv = await page.evaluate(async () => {
      const downloaded = await fetch("/api/analytics/export.csv", { credentials: "include" });
      return downloaded.text();
    });
  }
  expect(csv).toContain("نوع العملية");
  expect(csv).toContain("بيع");
  expect(csv).toContain("استرجاع");
});
