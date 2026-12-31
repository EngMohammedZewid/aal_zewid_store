from typing import List, Optional

from pydantic import BaseModel, field_validator

from core.decimals import DecimalInputError, accept_quantity


class LoginIn(BaseModel):
    username: str
    password: str


class UnitIn(BaseModel):
    unit_name: str
    pieces_per_unit: float
    cost_price: Optional[float] = None
    selling_price: Optional[float] = None
    is_default: bool = False


class ProductIn(BaseModel):
    sku: str = ""
    name: str
    category_id: Optional[int] = None
    cost_price: float
    selling_price: float
    stock_quantity: int = 0
    reorder_level: int = 5
    supplier_id: Optional[int] = None
    base_unit_name: Optional[str] = None
    units: Optional[List[UnitIn]] = None
    # Left out of the request, these keep their saved values.
    is_service: bool = False
    investor_id: Optional[int] = None


class BaseUnitIn(BaseModel):
    unit_name: str


class ConversionFactorIn(BaseModel):
    """Exact conversion text. Invalid precision, zero, and negative values are HTTP 422."""

    conversion_factor: str

    @field_validator("conversion_factor", mode="before")
    @classmethod
    def require_exact_conversion_text(cls, value):
        if isinstance(value, bool) or not isinstance(value, str):
            raise ValueError("معامل التحويل يجب أن يكون نصًا عشريًا")
        try:
            parsed = accept_quantity(value)
        except DecimalInputError as exc:
            raise ValueError("معامل التحويل غير صالح أو يتجاوز 4 خانات عشرية") from exc
        if parsed <= 0:
            raise ValueError("معامل التحويل يجب أن يكون أكبر من صفر")
        return value


class CategoryIn(BaseModel):
    name: str
    description: str = ""
    code: Optional[str] = None


class CustomerIn(BaseModel):
    name: str
    phone: str
    email: str = ""


class CustomerUpdate(BaseModel):
    name: str
    phone: str
    email: str = ""
    loyalty_points: int = 0


class SupplierIn(BaseModel):
    name: str
    contact_person: str = ""
    phone: str
    email: str = ""
    address: str = ""


class POItemIn(BaseModel):
    product_id: int
    quantity: int
    unit_cost: float


class PurchaseOrderIn(BaseModel):
    supplier_id: int
    items: List[POItemIn]


class DecimalPOItemIn(BaseModel):
    """Exact purchase line. Invalid precision is HTTP 422. Saving this line does not post stock."""

    product_id: int
    purchase_unit_id: int
    quantity: str
    conversion_factor: str
    purchase_unit_cost: str

    @field_validator("quantity", "conversion_factor", "purchase_unit_cost", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        if isinstance(value, bool) or not isinstance(value, str):
            raise ValueError("قيمة الشراء يجب أن تكون نصًا عشريًا")
        return value


class DecimalPurchaseOrderIn(BaseModel):
    supplier_id: int
    items: List[DecimalPOItemIn]


class PurchasePreviewIn(BaseModel):
    quantity: str
    conversion_factor: str
    purchase_unit_cost: str
    product_id: Optional[int] = None
    purchase_unit_id: Optional[int] = None

    @field_validator("quantity", "conversion_factor", "purchase_unit_cost", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        if isinstance(value, bool) or not isinstance(value, str):
            raise ValueError("قيمة الشراء يجب أن تكون نصًا عشريًا")
        return value


class StockIn(BaseModel):
    new_quantity: int


class OpenSessionIn(BaseModel):
    opening_balance: float
    notes: Optional[str] = None
    confirmed: bool = False


class CloseSessionIn(BaseModel):
    actual_balance: float
    notes: Optional[str] = None


class CashMovementIn(BaseModel):
    kind: str
    amount: float
    reason: str


class SaleItemIn(BaseModel):
    product_id: int
    product_unit_id: Optional[int] = None
    quantity: int
    unit_price: float


class SaleIn(BaseModel):
    customer_id: Optional[int] = None
    items: List[SaleItemIn]
    discount: float = 0
    tax_amount: float
    total_amount: float
    payment_method: str


class ExpenseIn(BaseModel):
    category: str
    description: str
    amount: float
    payment_method: str = "كاش"
    reference_number: Optional[str] = None
    notes: Optional[str] = None


class ReturnItemIn(BaseModel):
    original_sale_item_id: int
    quantity: int


class ReturnIn(BaseModel):
    original_sale_id: int
    items: List[ReturnItemIn]
    refund_method: str = "نفس طريقة الدفع الأصلية"
    reason: Optional[str] = None
    notes: Optional[str] = None


def _require_decimal_text(value):
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("القيمة يجب أن تكون نصًا عشريًا")
    return value


class DecimalSaleLineIn(BaseModel):
    product_id: int
    product_unit_id: int
    quantity: str
    conversion_factor: str
    unit_price: str

    @field_validator("quantity", "conversion_factor", "unit_price", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        return _require_decimal_text(value)


class DecimalSaleIn(BaseModel):
    items: List[DecimalSaleLineIn]
    discount: str = "0.00"
    payment_method: str
    customer_id: Optional[int] = None
    posting_key: str

    @field_validator("discount", mode="before")
    @classmethod
    def require_discount_text(cls, value):
        return _require_decimal_text(value)


class DecimalSalePreviewIn(BaseModel):
    quantity: str
    conversion_factor: str
    unit_price: str
    average_cost: Optional[str] = None

    @field_validator("quantity", "conversion_factor", "unit_price", "average_cost", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        if value is None:
            return None
        return _require_decimal_text(value)


class DecimalCustomerReturnLineIn(BaseModel):
    original_sale_item_id: int
    quantity: str

    @field_validator("quantity", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        return _require_decimal_text(value)


class DecimalCustomerReturnPreviewIn(BaseModel):
    original_sale_id: int
    items: List[DecimalCustomerReturnLineIn]
    refund_method: str = "نفس طريقة الدفع الأصلية"


class DecimalCustomerReturnIn(BaseModel):
    original_sale_id: int
    items: List[DecimalCustomerReturnLineIn]
    posting_key: str
    refund_method: str = "نفس طريقة الدفع الأصلية"


class DecimalCartPreviewIn(BaseModel):
    items: List[DecimalSaleLineIn]
    discount: str = "0.00"

    @field_validator("discount", mode="before")
    @classmethod
    def require_discount_text(cls, value):
        return _require_decimal_text(value)


class DecimalAdjustmentIn(BaseModel):
    new_quantity: str
    reason: str
    posting_key: str

    @field_validator("new_quantity", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        return _require_decimal_text(value)


class PostingKeyIn(BaseModel):
    posting_key: str


class DecimalPurchaseReturnIn(BaseModel):
    purchase_order_item_id: int
    quantity: str
    posting_key: str

    @field_validator("quantity", mode="before")
    @classmethod
    def require_decimal_text(cls, value):
        return _require_decimal_text(value)


class SettingsIn(BaseModel):
    app_name: Optional[str] = None
    app_tagline: Optional[str] = None
    tax_percent: Optional[str] = None
    store_name: Optional[str] = None
    store_phone: Optional[str] = None
    store_address: Optional[str] = None
    receipt_footer: Optional[str] = None
    receipt_paper: Optional[str] = None
    receipt_logo: Optional[str] = None


class SectionIn(BaseModel):
    name: str


class CategorySectionIn(BaseModel):
    section_id: Optional[int] = None


class InvestorIn(BaseModel):
    name: str
    phone: str = ""
    notes: str = ""
    profit_percent: str


class InvestorEntryIn(BaseModel):
    kind: str
    amount: str
    entry_date: Optional[str] = None
    notes: str = ""


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str


class UserIn(BaseModel):
    username: str
    password: str
    role: str


class UserUpdate(BaseModel):
    role: Optional[str] = None
    is_active: Optional[bool] = None
    password: Optional[str] = None


class ConfigurationLineIn(BaseModel):
    product_unit_id: int
    conversion_factor: Optional[str] = None
    selling_price: Optional[str] = None
    is_purchase_unit: bool = False
    conversion_confirmed: bool = False


class ConfigurationDraftIn(BaseModel):
    base_unit_id: Optional[int] = None
    physical_count_quantity: Optional[str] = None
    physical_count_unit_id: Optional[int] = None
    opening_cost: Optional[str] = None
    zero_count_authorized: bool = False
    zero_cost_authorized: bool = False
    notes: Optional[str] = None
    prepared_by: Optional[str] = None
    lines: List[ConfigurationLineIn] = []


class SellingPriceLineIn(BaseModel):
    product_unit_id: int
    selling_price: str


class SellingPricesIn(BaseModel):
    prices: List[SellingPriceLineIn]


class ConfigurationNameIn(BaseModel):
    name: str
