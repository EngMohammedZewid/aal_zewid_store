from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_current_user, get_db_path, require_manager, unwrap
from core.db import get_dashboard_summary, get_recent_sales, get_returnable_sale_items, get_sale_details, get_sale_for_return, get_sale_return_history, search_sales

router = APIRouter(prefix="/api", tags=["dashboard"])


@router.get("/dashboard/summary")
def dashboard_summary(user=Depends(get_current_user)):
    summary = get_dashboard_summary(db_path=get_db_path())
    if user["role"] != "manager":
        # The expected drawer would give away the count at closing.
        summary["current_session_expected_cash"] = summary["net_cash_movement_today"] = None
    return summary


@router.get("/sales")
def list_sales(
    q: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    payment_method: Optional[str] = None,
    returns: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    user=Depends(require_manager),
):
    return unwrap(search_sales(q, date_from, date_to, payment_method, returns, page, page_size, db_path=get_db_path()))


@router.get("/sales/recent")
def recent_sales(limit: int = 20, user=Depends(get_current_user)):
    safe_limit = max(1, min(limit, 200))
    return get_recent_sales(limit=safe_limit, db_path=get_db_path())


@router.get("/sales/{sale_id}")
def sale_detail(sale_id: int, user=Depends(get_current_user)):
    sale = get_sale_for_return(sale_id, db_path=get_db_path())
    if not sale:
        raise HTTPException(status_code=404, detail="رقم الفاتورة غير موجود")
    extra = get_sale_return_history(sale_id, db_path=get_db_path())
    sale["cashier_name"] = extra["cashier_name"]
    items = get_sale_details(sale_id, db_path=get_db_path())
    if items and items[0].get("line_source") != "decimal":
        returned = {row["id"]: row["returned_quantity"] for row in get_returnable_sale_items(sale_id, db_path=get_db_path())}
        for item in items:
            item["returned_quantity"] = returned.get(item["id"], 0)
    return {"sale": sale, "items": items, "returns": extra["returns"]}
