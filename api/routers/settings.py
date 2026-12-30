from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_current_user, get_db_path, require_manager, unwrap
from api.schemas import SettingsIn
from core.backup import backup_status, run_backup
from core.settings import get_settings, save_settings

router = APIRouter(prefix="/api", tags=["settings"])


@router.get("/settings")
def read(user=Depends(get_current_user)):
    return get_settings(get_db_path())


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
