from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from api.deps import get_db_path, require_manager, unwrap
from core.product_import import MAX_BYTES, apply_import, build_workbook, preview_import

router = APIRouter(prefix="/api/product-import", tags=["product-import"])
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def read_upload(request: Request):
    """Read the raw file body, stopping as soon as it is over the limit."""
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > MAX_BYTES:
            raise HTTPException(status_code=413, detail="الملف أكبر من 5 ميجا.")
    return bytes(content)


@router.get("/template")
def template(products: bool = False, user=Depends(require_manager)):
    name = "store-products.xlsx" if products else "products-template.xlsx"
    return Response(
        build_workbook(get_db_path(), include_products=products),
        media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"},
    )


@router.post("/preview")
async def preview(request: Request, user=Depends(require_manager)):
    content = await read_upload(request)
    return unwrap(await run_in_threadpool(preview_import, content, get_db_path()))


@router.post("/apply")
async def apply(request: Request, digest: str, user=Depends(require_manager)):
    content = await read_upload(request)
    return unwrap(await run_in_threadpool(apply_import, content, digest, get_db_path()))
