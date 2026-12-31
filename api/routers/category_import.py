from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool

from api.deps import get_db_path, require_manager, unwrap
from api.routers.product_import import XLSX, read_upload
from core.category_import import apply_import, build_workbook, preview_import

router = APIRouter(prefix="/api/category-import", tags=["category-import"])


@router.get("/template")
def template(current: bool = False, user=Depends(require_manager)):
    name = "store-categories.xlsx" if current else "categories-template.xlsx"
    return Response(
        build_workbook(get_db_path(), include_categories=current),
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
