from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_current_user, get_db_path, require_manager, unwrap
from core.phase5_operations import cutover_readiness, operational_status

router = APIRouter(prefix="/api/operations", tags=["operations"])


@router.get("/mode")
def mode(user=Depends(get_current_user)):
    return operational_status(get_db_path())


@router.get("/readiness")
def readiness(user=Depends(require_manager)):
    return unwrap(cutover_readiness(get_db_path()))
