from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_current_user, get_db_path, require_manager, unwrap, unwrap_posting
from api.schemas import BaseUnitIn, CategoryIn, ConversionFactorIn, DecimalAdjustmentIn, ProductIn, StockIn, UnitIn
from core.db import (
    add_category,
    add_product,
    adjust_stock,
    delete_category,
    delete_product,
    ensure_product_unit,
    get_all_categories,
    get_all_products,
    get_all_suppliers,
    get_low_stock_products,
    get_product_units,
    get_unit_configuration,
    search_products,
    set_product_base_unit,
    set_unit_conversion_factor,
    update_category,
    update_product,
)

router = APIRouter(prefix="/api", tags=["catalog"])


def _empty_to_none(value):
    return value if value else None


def _unit_payload(body):
    if body.units is None:
        return None
    return [unit.model_dump() for unit in body.units]


def _extras_payload(body):
    """Only the fields the client sent, so older clients leave the others unchanged."""
    return {key: getattr(body, key) for key in ("is_service", "investor_id") if key in body.model_fields_set}


def _for_role(products, user):
    """Cashiers do not see which goods belong to an investor."""
    if user["role"] != "manager":
        for product in products:
            product.pop("investor_id", None)
            product.pop("investor_name", None)
    return products


@router.get("/products")
def list_products(low_stock: bool = False, q: str = "", user=Depends(get_current_user)):
    db_path = get_db_path()
    if q.strip():
        return _for_role(search_products(q.strip(), db_path=db_path), user)
    if low_stock:
        return _for_role(get_low_stock_products(db_path=db_path), user)
    return _for_role(get_all_products(db_path=db_path), user)


@router.get("/products/{product_id}/units")
def list_units(product_id: int, user=Depends(get_current_user)):
    return get_product_units(product_id, db_path=get_db_path())


@router.get("/products/{product_id}/unit-configuration")
def unit_configuration(product_id: int, user=Depends(get_current_user)):
    return unwrap(get_unit_configuration(product_id, db_path=get_db_path()))


@router.put("/products/{product_id}/base-unit")
def save_base_unit(product_id: int, body: BaseUnitIn, user=Depends(require_manager)):
    return unwrap(set_product_base_unit(product_id, body.unit_name, db_path=get_db_path()))


@router.put("/products/{product_id}/units/{product_unit_id}/conversion")
def save_conversion(product_id: int, product_unit_id: int, body: ConversionFactorIn, user=Depends(require_manager)):
    """Persist one exact conversion. ConversionFactorIn rejects invalid values with HTTP 422."""
    configuration = get_unit_configuration(product_id, db_path=get_db_path())
    if not configuration[0]:
        return unwrap(configuration)
    unit_ids = {unit["id"] for unit in configuration[1]["units"]}
    if product_unit_id not in unit_ids:
        raise HTTPException(status_code=404, detail="وحدة المنتج غير موجودة")
    return unwrap(set_unit_conversion_factor(product_unit_id, body.conversion_factor, db_path=get_db_path()))


@router.post("/products")
def create_product(body: ProductIn, user=Depends(require_manager)):
    return unwrap(
        add_product(
            body.sku,
            body.name,
            _empty_to_none(body.category_id),
            body.cost_price,
            body.selling_price,
            body.stock_quantity,
            body.reorder_level,
            _empty_to_none(body.supplier_id),
            db_path=get_db_path(),
            base_unit_name=body.base_unit_name,
            units=_unit_payload(body),
            extras=_extras_payload(body),
        )
    )


@router.put("/products/{product_id}")
def edit_product(product_id: int, body: ProductIn, user=Depends(require_manager)):
    return unwrap(
        update_product(
            product_id,
            body.sku,
            body.name,
            _empty_to_none(body.category_id),
            body.cost_price,
            body.selling_price,
            body.stock_quantity,
            body.reorder_level,
            _empty_to_none(body.supplier_id),
            db_path=get_db_path(),
            units=_unit_payload(body),
            extras=_extras_payload(body),
        )
    )


@router.delete("/products/{product_id}")
def remove_product(product_id: int, user=Depends(require_manager)):
    return unwrap(delete_product(product_id, db_path=get_db_path()))


@router.post("/products/{product_id}/stock")
def set_stock(product_id: int, body: StockIn, user=Depends(require_manager)):
    if body.new_quantity < 0:
        raise HTTPException(status_code=400, detail="كمية المخزون غير صحيحة")
    return unwrap(adjust_stock(product_id, body.new_quantity, db_path=get_db_path()))


@router.post("/products/{product_id}/decimal-adjustment")
def adjust_decimal_stock(product_id: int, body: DecimalAdjustmentIn, user=Depends(require_manager)):
    from core.phase5_operations import post_stock_adjustment

    return unwrap_posting(
        post_stock_adjustment(
            product_id,
            body.new_quantity,
            body.reason,
            body.posting_key,
            get_db_path(),
            user_id=user["id"],
        )
    )


@router.post("/products/{product_id}/units")
def save_unit(product_id: int, body: UnitIn, user=Depends(require_manager)):
    return unwrap(
        ensure_product_unit(
            product_id,
            body.unit_name.strip(),
            body.pieces_per_unit,
            cost_price=body.cost_price,
            selling_price=body.selling_price,
            is_default=body.is_default,
            db_path=get_db_path(),
        )
    )


@router.get("/categories")
def list_categories(user=Depends(get_current_user)):
    return get_all_categories(db_path=get_db_path())


def _unwrap_category(result):
    success, payload = result
    if not success and isinstance(payload, dict) and payload.get("status_code") == 404:
        raise HTTPException(status_code=404, detail=payload.get("detail") or "التصنيف غير موجود.")
    return unwrap(result)


@router.post("/categories")
def create_category(body: CategoryIn, user=Depends(require_manager)):
    return unwrap(add_category(body.name, body.description, db_path=get_db_path(), code=body.code))


@router.put("/categories/{category_id}")
def edit_category(category_id: int, body: CategoryIn, user=Depends(require_manager)):
    return _unwrap_category(update_category(category_id, body.name, body.description, code=body.code, db_path=get_db_path()))


@router.delete("/categories/{category_id}")
def remove_category(category_id: int, user=Depends(require_manager)):
    return _unwrap_category(delete_category(category_id, db_path=get_db_path()))


@router.get("/categories/{category_id}/next-sku")
def next_category_sku(category_id: int, user=Depends(require_manager)):
    from core.phase6_catalog import preview_category_sku

    return unwrap(preview_category_sku(category_id, get_db_path()))


@router.get("/suppliers/options")
def supplier_options(user=Depends(get_current_user)):
    return get_all_suppliers(db_path=get_db_path())
