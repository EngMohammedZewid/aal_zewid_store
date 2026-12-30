from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_current_user, get_db_path, require_manager, unwrap, unwrap_posting
from api.schemas import CashMovementIn, CloseSessionIn, DecimalCartPreviewIn, DecimalCustomerReturnIn, DecimalCustomerReturnPreviewIn, DecimalSaleIn, DecimalSalePreviewIn, ExpenseIn, OpenSessionIn, ReturnIn, SaleIn
from core.db import (
    add_expense,
    calculate_session_summary,
    calculate_tax,
    delete_expense,
    get_active_pos_session,
    get_expense,
    get_product_units,
    get_return_details,
    get_returnable_sale_items,
    get_sale_for_return,
    get_session_expenses,
    preview_sale_return,
    record_sale,
    record_sale_return,
    round_amount,
)
from core.pos_sessions import add_cash_movement, count_and_close, get_cash_movements, list_sessions, open_session as open_drawer, session_report
from core.settings import get_settings, tax_rate

router = APIRouter(prefix="/api/pos", tags=["pos"])


def _active_session_or_error():
    session = get_active_pos_session(db_path=get_db_path())
    if not session:
        raise HTTPException(status_code=400, detail="لا توجد جلسة كاشير مفتوحة")
    return session


def _priced_sale_lines(items):
    priced = []
    subtotal = 0.0
    for item in items:
        if item.quantity <= 0:
            raise HTTPException(status_code=400, detail="كمية البيع غير صحيحة")
        units = get_product_units(item.product_id, db_path=get_db_path())
        if not units:
            raise HTTPException(status_code=400, detail="المنتج غير موجود")
        selected = None
        if item.product_unit_id is not None:
            selected = next((unit for unit in units if unit["id"] == item.product_unit_id), None)
        else:
            selected = next((unit for unit in units if unit["is_default"]), units[0])
        if not selected:
            raise HTTPException(status_code=400, detail="وحدة المنتج غير موجودة")
        if abs(round_amount(item.unit_price) - round_amount(selected["selling_price"])) > 0.01:
            raise HTTPException(status_code=400, detail="سعر الوحدة لا يطابق سعر المنتج")
        unit_price = round_amount(selected["selling_price"])
        line_subtotal = round_amount(item.quantity * unit_price)
        subtotal = round_amount(subtotal + line_subtotal)
        priced.append(
            {
                "product_id": item.product_id,
                "product_unit_id": selected["id"],
                "unit_name": selected["unit_name"],
                "pieces_per_unit": selected["pieces_per_unit"],
                "quantity": item.quantity,
                "unit_price": unit_price,
                "subtotal": line_subtotal,
            }
        )
    return priced, subtotal


@router.get("/session")
def active_session(user=Depends(get_current_user)):
    session = get_active_pos_session(db_path=get_db_path())
    # Cashiers count the drawer without knowing what it should hold.
    summary = calculate_session_summary(session["id"], db_path=get_db_path()) if session and user["role"] == "manager" else None
    return {"session": session, "summary": summary}


@router.post("/session")
def open_session(body: OpenSessionIn, user=Depends(get_current_user)):
    return unwrap(open_drawer(body.opening_balance, body.notes, body.confirmed, get_db_path(), user_id=user["id"]))


@router.post("/session/close")
def close_session(body: CloseSessionIn, user=Depends(get_current_user)):
    session = _active_session_or_error()
    return unwrap(count_and_close(session["id"], body.actual_balance, body.notes, get_db_path(), user_id=user["id"]))


@router.get("/session/movements")
def cash_movements(user=Depends(get_current_user)):
    return get_cash_movements(_active_session_or_error()["id"], get_db_path())


@router.post("/session/movements")
def create_cash_movement(body: CashMovementIn, user=Depends(get_current_user)):
    session = _active_session_or_error()
    return unwrap(add_cash_movement(session["id"], body.kind, body.amount, body.reason, get_db_path(), user_id=user["id"]))


@router.get("/sessions")
def session_history(user=Depends(require_manager)):
    return list_sessions(get_db_path())


@router.get("/sessions/{session_id}/report")
def full_session_report(session_id: int, user=Depends(get_current_user)):
    """Managers see every session. A cashier only gets the session they closed, without profit."""
    manager = user["role"] == "manager"
    report = session_report(session_id, get_db_path(), include_profit=manager)
    if not manager and (report is None or report["status"] != "CLOSED" or report["closed_by_user_id"] != user["id"]):
        raise HTTPException(status_code=403, detail="هذه العملية متاحة للمدير فقط")
    if report is None:
        raise HTTPException(status_code=404, detail="الجلسة غير موجودة")
    return report


@router.get("/sessions/{session_id}/summary")
def session_summary(session_id: int, user=Depends(require_manager)):
    summary = calculate_session_summary(session_id, db_path=get_db_path())
    if not summary:
        raise HTTPException(status_code=404, detail="الجلسة غير موجودة")
    return summary


@router.get("/sessions/{session_id}/expenses")
def session_expenses(session_id: int, user=Depends(get_current_user)):
    if user["role"] != "manager" and _active_session_or_error()["id"] != session_id:
        raise HTTPException(status_code=403, detail="هذه العملية متاحة للمدير فقط")
    return get_session_expenses(session_id, db_path=get_db_path())


@router.post("/expenses")
def create_expense(body: ExpenseIn, user=Depends(get_current_user)):
    session = _active_session_or_error()
    return unwrap(
        add_expense(
            session["id"],
            body.category,
            body.description,
            body.amount,
            payment_method=body.payment_method,
            reference_number=body.reference_number,
            notes=body.notes,
            db_path=get_db_path(),
            user_id=user["id"],
        )
    )


@router.get("/expenses/{expense_id}")
def expense_detail(expense_id: int, user=Depends(get_current_user)):
    expense = get_expense(expense_id, db_path=get_db_path())
    if not expense:
        raise HTTPException(status_code=404, detail="المصروف غير موجود")
    return expense


@router.delete("/expenses/{expense_id}")
def remove_expense(expense_id: int, user=Depends(get_current_user)):
    return unwrap(delete_expense(expense_id, db_path=get_db_path(), user_id=user["id"]))


@router.post("/sales")
def create_sale(body: SaleIn, user=Depends(get_current_user)):
    session = _active_session_or_error()
    if not body.items:
        raise HTTPException(status_code=400, detail="سلة المشتريات فارغة")
    if not (body.payment_method or "").strip():
        raise HTTPException(status_code=400, detail="طريقة الدفع مطلوبة")
    priced, subtotal = _priced_sale_lines(body.items)
    discount = round_amount(body.discount)
    if discount < 0:
        raise HTTPException(status_code=400, detail="الخصم غير صحيح")
    tax = calculate_tax(subtotal, tax_rate(get_settings(get_db_path())))
    total = round_amount(subtotal + tax - discount)
    if total < 0:
        raise HTTPException(status_code=400, detail="الخصم أكبر من قيمة الفاتورة")
    if abs(round_amount(body.tax_amount) - tax) > 0.01 or abs(round_amount(body.total_amount) - total) > 0.01:
        raise HTTPException(status_code=400, detail="الإجمالي لا يطابق الحساب. لو نسبة الضريبة اتغيّرت حدّث الصفحة وأعد المحاولة.")
    return unwrap(
        record_sale(
            body.customer_id,
            priced,
            total,
            discount,
            tax,
            body.payment_method.strip(),
            session_id=session["id"],
            db_path=get_db_path(),
            user_id=user["id"],
        )
    )


@router.get("/returns/lookup/{sale_id}")
def lookup_return(sale_id: int, user=Depends(get_current_user)):
    sale = get_sale_for_return(sale_id, db_path=get_db_path())
    if not sale:
        raise HTTPException(status_code=404, detail="رقم الفاتورة غير موجود")
    return {"sale": sale, "items": get_returnable_sale_items(sale_id, db_path=get_db_path())}


@router.post("/returns/preview")
def preview_return(body: ReturnIn, user=Depends(get_current_user)):
    items = [{"original_sale_item_id": item.original_sale_item_id, "quantity": item.quantity} for item in body.items]
    return unwrap(preview_sale_return(body.original_sale_id, items, body.refund_method, db_path=get_db_path()))


@router.post("/returns")
def commit_return(body: ReturnIn, user=Depends(get_current_user)):
    session = _active_session_or_error()
    items = [{"original_sale_item_id": item.original_sale_item_id, "quantity": item.quantity} for item in body.items]
    return unwrap(
        record_sale_return(
            body.original_sale_id,
            session["id"],
            items,
            body.refund_method,
            reason=body.reason,
            notes=body.notes,
            db_path=get_db_path(),
            user_id=user["id"],
        )
    )


@router.get("/returns/{return_id}")
def return_detail(return_id: int, user=Depends(get_current_user)):
    details = get_return_details(return_id, db_path=get_db_path())
    if not details:
        raise HTTPException(status_code=404, detail="فاتورة الاسترجاع غير موجودة")
    return details


@router.post("/decimal-sales/cart-preview")
def preview_decimal_cart(body: DecimalCartPreviewIn, user=Depends(get_current_user)):
    from core.phase5_operations import preview_decimal_cart as quote_cart

    lines = [
        {
            "product_id": item.product_id,
            "product_unit_id": item.product_unit_id,
            "quantity": item.quantity,
            "conversion_factor": item.conversion_factor,
            "unit_price": item.unit_price,
        }
        for item in body.items
    ]
    return unwrap(quote_cart(lines, body.discount, get_db_path()))


@router.post("/decimal-sales/preview")
def preview_decimal_sale(body: DecimalSalePreviewIn, user=Depends(get_current_user)):
    """Quote one decimal line. This route does not open the store database or post a sale."""
    from core.decimals import DecimalInputError, decimal_to_text
    from core.phase4_sales import _posting_enabled, quote_sale_line

    try:
        quote = quote_sale_line(body.quantity, body.conversion_factor, body.unit_price, body.average_cost)
    except DecimalInputError as exc:
        raise HTTPException(status_code=422, detail="كمية البيع أو معامل التحويل أو السعر غير صالح.") from exc
    return {
        "posting_enabled": _posting_enabled(),
        "quantity_decimal": decimal_to_text(quote["quantity"]),
        "conversion_factor_decimal": decimal_to_text(quote["conversion_factor"]),
        "base_quantity_decimal": decimal_to_text(quote["base_quantity"]),
        "unit_price_decimal": decimal_to_text(quote["unit_price"]),
        "subtotal_decimal": decimal_to_text(quote["subtotal"]),
        "cogs_amount": None if quote["cogs_amount"] is None else decimal_to_text(quote["cogs_amount"]),
    }


@router.post("/decimal-sales")
def commit_decimal_sale(body: DecimalSaleIn, user=Depends(get_current_user)):
    from core.phase4_sales import post_fractional_sale

    lines = [
        {
            "product_id": item.product_id,
            "product_unit_id": item.product_unit_id,
            "quantity": item.quantity,
            "conversion_factor": item.conversion_factor,
            "unit_price": item.unit_price,
        }
        for item in body.items
    ]
    session = _active_session_or_error()
    return unwrap_posting(
        post_fractional_sale(
            lines,
            body.discount,
            body.payment_method,
            body.posting_key,
            get_db_path(),
            customer_id=body.customer_id,
            session_id=session["id"],
        )
    )


@router.post("/decimal-returns/preview")
def preview_decimal_return(body: DecimalCustomerReturnPreviewIn, user=Depends(get_current_user)):
    from core.phase4_sales import preview_customer_return

    lines = [{"original_sale_item_id": item.original_sale_item_id, "quantity": item.quantity} for item in body.items]
    return unwrap(preview_customer_return(body.original_sale_id, lines, get_db_path(), refund_method=body.refund_method))


@router.post("/decimal-returns")
def commit_decimal_return(body: DecimalCustomerReturnIn, user=Depends(get_current_user)):
    from core.phase4_sales import post_customer_return

    session = _active_session_or_error()
    lines = [{"original_sale_item_id": item.original_sale_item_id, "quantity": item.quantity} for item in body.items]
    return unwrap_posting(
        post_customer_return(
            body.original_sale_id,
            lines,
            body.posting_key,
            get_db_path(),
            refund_method=body.refund_method,
            session_id=session["id"],
        )
    )
