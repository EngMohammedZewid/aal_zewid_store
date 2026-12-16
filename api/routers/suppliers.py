from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_db_path, require_manager, unwrap, unwrap_posting
from api.schemas import DecimalPurchaseOrderIn, DecimalPurchaseReturnIn, PostingKeyIn, PurchaseOrderIn, PurchasePreviewIn, SupplierIn
from core.db import add_supplier, create_purchase_order, get_all_purchase_orders, get_all_suppliers, get_po_items, mark_po_received, round_amount
from core.decimals import WEIGHTED_AVERAGE_COST_ENABLED, DecimalInputError, decimal_from_storage, decimal_to_text
from core.phase3_purchasing import create_snapshot_purchase_order, quote_payload, resolve_purchase_conversion

router = APIRouter(prefix="/api", tags=["suppliers"])


@router.get("/suppliers")
def list_suppliers(user=Depends(require_manager)):
    return get_all_suppliers(db_path=get_db_path())


@router.post("/suppliers")
def create_supplier(body: SupplierIn, user=Depends(require_manager)):
    if not body.name.strip() or not body.phone.strip():
        raise HTTPException(status_code=400, detail="اسم الشركة ورقم الهاتف مطلوبان.")
    return unwrap(
        add_supplier(
            body.name.strip(),
            body.contact_person.strip(),
            body.phone.strip(),
            body.email.strip(),
            body.address.strip(),
            db_path=get_db_path(),
        )
    )


@router.get("/purchase-orders")
def list_purchase_orders(user=Depends(require_manager)):
    return get_all_purchase_orders(db_path=get_db_path())


@router.get("/purchase-orders/{po_id}/items")
def purchase_order_items(po_id: int, user=Depends(require_manager)):
    return get_po_items(po_id, db_path=get_db_path())


@router.post("/purchase-orders/cost-preview")
def preview_purchase_cost(body: PurchasePreviewIn, user=Depends(require_manager)):
    """Quote a purchase line. Weighted average stays empty while posting is disabled."""
    verified_quantity = None
    verified_average = None
    if WEIGHTED_AVERAGE_COST_ENABLED and body.product_id is not None:
        from core.db import get_connection

        connection = get_connection(get_db_path())
        try:
            row = connection.execute(
                "SELECT stock_quantity_decimal, average_cost FROM products WHERE id=?",
                (body.product_id,),
            ).fetchone()
        finally:
            connection.close()
        if row is not None:
            verified_quantity = decimal_from_storage(row["stock_quantity_decimal"]) or 0
            verified_average = decimal_from_storage(row["average_cost"])
    try:
        conversion = resolve_purchase_conversion(get_db_path(), body.purchase_unit_id, body.conversion_factor)
        return quote_payload(
            body.quantity,
            decimal_to_text(conversion),
            body.purchase_unit_cost,
            verified_quantity,
            verified_average,
        )
    except DecimalInputError as exc:
        raise HTTPException(status_code=422, detail="كمية الشراء أو معامل التحويل أو التكلفة غير صالحة.") from exc


@router.post("/purchase-orders/decimal")
def create_decimal_po(body: DecimalPurchaseOrderIn, user=Depends(require_manager)):
    """Save snapshotted purchase lines. This route does not receive inventory."""
    if not body.items:
        raise HTTPException(status_code=400, detail="أضف صنفاً واحداً على الأقل لأمر الشراء.")
    lines = [
        {
            "product_id": item.product_id,
            "purchase_unit_id": item.purchase_unit_id,
            "quantity": item.quantity,
            "conversion_factor": item.conversion_factor,
            "purchase_unit_cost": item.purchase_unit_cost,
        }
        for item in body.items
    ]
    return unwrap(create_snapshot_purchase_order(body.supplier_id, lines, db_path=get_db_path()))


@router.post("/purchase-orders")
def create_po(body: PurchaseOrderIn, user=Depends(require_manager)):
    if not body.items:
        raise HTTPException(status_code=400, detail="أضف صنفاً واحداً على الأقل لأمر الشراء.")
    items = []
    total = 0.0
    for item in body.items:
        if item.quantity <= 0:
            raise HTTPException(status_code=400, detail="كمية أمر الشراء غير صحيحة")
        items.append((item.product_id, item.quantity, item.unit_cost))
        total = round_amount(total + (item.quantity * item.unit_cost))
    return unwrap(create_purchase_order(body.supplier_id, items, total, db_path=get_db_path()))


@router.post("/purchase-orders/{po_id}/receive")
def receive_po(po_id: int, user=Depends(require_manager)):
    return unwrap(mark_po_received(po_id, db_path=get_db_path()))


@router.post("/purchase-orders/{po_id}/receive-decimal")
def receive_decimal_po(po_id: int, body: PostingKeyIn, user=Depends(require_manager)):
    from core.phase3_purchasing import post_purchase_receipt

    return unwrap_posting(post_purchase_receipt(po_id, body.posting_key, get_db_path()))


@router.post("/purchase-returns/decimal")
def commit_decimal_purchase_return(body: DecimalPurchaseReturnIn, user=Depends(require_manager)):
    from core.phase4_sales import post_purchase_return

    return unwrap_posting(post_purchase_return(body.purchase_order_item_id, body.quantity, body.posting_key, get_db_path()))
