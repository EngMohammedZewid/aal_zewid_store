from fastapi import APIRouter, Depends

from api.deps import get_db_path, require_manager, unwrap
from api.schemas import ConfigurationDraftIn, ConfigurationNameIn, SellingPricesIn
from core.phase8_configuration import (
    approve_configuration,
    get_configuration_product,
    list_configuration_products,
    mark_configuration_reviewed,
    mark_cutover_revalidation_required,
    reopen_configuration_draft,
    revise_configuration,
    save_configuration_draft,
    update_unit_selling_prices,
)

router = APIRouter(prefix="/api/inventory-configuration", tags=["inventory-configuration"])


@router.get("/products")
def products(user=Depends(require_manager)):
    return unwrap(list_configuration_products(get_db_path()))


@router.get("/products/{product_id}")
def product_detail(product_id: int, user=Depends(require_manager)):
    return unwrap(get_configuration_product(product_id, get_db_path()))


@router.put("/products/{product_id}")
def save_draft(product_id: int, body: ConfigurationDraftIn, user=Depends(require_manager)):
    return unwrap(
        save_configuration_draft(
            product_id,
            user["username"],
            get_db_path(),
            base_unit_id=body.base_unit_id,
            physical_count_quantity=body.physical_count_quantity,
            physical_count_unit_id=body.physical_count_unit_id,
            opening_cost=body.opening_cost,
            zero_count_authorized=body.zero_count_authorized,
            zero_cost_authorized=body.zero_cost_authorized,
            notes=body.notes,
            prepared_by=body.prepared_by,
            lines=[line.model_dump() for line in body.lines],
        )
    )


@router.put("/products/{product_id}/selling-prices")
def save_prices(product_id: int, body: SellingPricesIn, user=Depends(require_manager)):
    return unwrap(
        update_unit_selling_prices(
            product_id,
            [line.model_dump() for line in body.prices],
            user["username"],
            get_db_path(),
        )
    )


@router.post("/products/{product_id}/review")
def review(product_id: int, body: ConfigurationNameIn, user=Depends(require_manager)):
    return unwrap(mark_configuration_reviewed(product_id, body.name, user["username"], get_db_path()))


@router.post("/products/{product_id}/approve")
def approve(product_id: int, body: ConfigurationNameIn, user=Depends(require_manager)):
    return unwrap(approve_configuration(product_id, body.name, user["username"], get_db_path()))


@router.post("/products/{product_id}/revalidation")
def revalidation(product_id: int, user=Depends(require_manager)):
    return unwrap(mark_cutover_revalidation_required(product_id, user["username"], get_db_path()))


@router.post("/products/{product_id}/reopen")
def reopen(product_id: int, user=Depends(require_manager)):
    return unwrap(reopen_configuration_draft(product_id, user["username"], get_db_path()))


@router.post("/products/{product_id}/revise")
def revise(product_id: int, user=Depends(require_manager)):
    return unwrap(revise_configuration(product_id, user["username"], get_db_path()))
