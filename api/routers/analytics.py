import csv
import io
from datetime import datetime
from decimal import Decimal

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from api.deps import get_db_path, require_manager
from core.db import get_combined_report_rows, get_financial_overview, get_sales_chart_data, get_top_selling_products_data
from core.pos_analysis import pos_analysis

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


@router.get("/overview")
def overview(date_from: Optional[str] = None, date_to: Optional[str] = None, user=Depends(require_manager)):
    try:
        return get_financial_overview(db_path=get_db_path(), date_from=date_from, date_to=date_to)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/pos")
def point_of_sale(date_from: Optional[str] = None, date_to: Optional[str] = None, user=Depends(require_manager)):
    try:
        return pos_analysis(get_db_path(), date_from, date_to)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/decimal-overview")
def decimal_overview(user=Depends(require_manager)):
    """Development report. Production and disabled posting return before any calculation."""
    from core.phase1_foundation import is_production_database
    from core.phase4_sales import _posting_enabled, decimal_financial_report

    if is_production_database(get_db_path()) or not _posting_enabled():
        return {"enabled": False}
    success, payload = decimal_financial_report(get_db_path())
    if not success:
        return {"enabled": False, "detail": payload}
    payload["enabled"] = True
    return payload


@router.get("/charts")
def charts(user=Depends(require_manager)):
    from core.phase5_operations import sales_amount_basis

    days, revenues = get_sales_chart_data(db_path=get_db_path())
    names, quantities = get_top_selling_products_data(db_path=get_db_path())
    return {
        "daily_sales": {"labels": days, "values": revenues, "amount_basis": sales_amount_basis(get_db_path())},
        "top_products": {"labels": names, "values": quantities, "quantity_basis": "base_unit"},
    }


@router.get("/export.csv")
def export_csv(user=Depends(require_manager)):
    rows = get_combined_report_rows(db_path=get_db_path())
    headers = [
        "نوع العملية",
        "رقم المستند",
        "رقم الفاتورة الأصلية",
        "رقم الجلسة",
        "التاريخ",
        "العميل/الوصف",
        "المبلغ",
        "طريقة الدفع/الاسترجاع",
        "الفئة/السبب",
        "ملاحظات",
    ]
    labels = {"Sale": "بيع", "Return": "استرجاع", "Expense": "مصروف"}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(
            [
                labels.get(row["transaction_type"], row["transaction_type"]),
                row["document_id"],
                row["original_sale_id"] or "",
                row["session_id"] or "",
                row["transaction_date"],
                row["subject_name"],
                f"{Decimal(str(row['amount'] or 0)).quantize(Decimal('0.01')):.2f}",
                row["payment_method"],
                row["category"] or "",
                row["notes"] or "",
            ]
        )
    filename = f"report_{datetime.now().strftime('%Y%m%d')}.csv"
    payload = buffer.getvalue().encode("utf-8-sig")
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
