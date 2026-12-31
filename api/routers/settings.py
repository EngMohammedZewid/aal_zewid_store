from fastapi import APIRouter, Depends, HTTPException, Request

from api.deps import get_current_user, get_db_path, require_manager, unwrap
from api.routers.product_import import read_upload
from api.schemas import SettingsIn
from core.backup import backup_status, run_backup
from core.settings import get_branding, get_settings, save_logo, save_settings

router = APIRouter(prefix="/api", tags=["settings"])


@router.get("/settings")
def read(user=Depends(get_current_user)):
    return get_settings(get_db_path())


@router.get("/branding")
def branding():
    """The sign-in page shows these, so no login is needed."""
    return get_branding(get_db_path())


@router.put("/branding/logo")
async def write_logo(request: Request, kind: str = "screen", user=Depends(require_manager)):
    return unwrap(save_logo(await read_upload(request), get_db_path(), kind))


@router.delete("/branding/logo")
def remove_logo(kind: str = "screen", user=Depends(require_manager)):
    return unwrap(save_logo(None, get_db_path(), kind))


@router.put("/settings")
def write(body: SettingsIn, user=Depends(require_manager)):
    return unwrap(save_settings(body.model_dump(exclude_none=True), get_db_path()))


@router.get("/backups")
def backups(user=Depends(require_manager)):
    return backup_status(get_db_path())


@router.post("/backups")
def back_up_now(user=Depends(require_manager)):
    ok, status = run_backup(get_db_path())
    if not status["enabled"]:
        raise HTTPException(status_code=400, detail="النسخ الاحتياطي التلقائي غير مفعّل على هذا الجهاز.")
    if not ok:
        raise HTTPException(status_code=500, detail=status["error"])
    return status
