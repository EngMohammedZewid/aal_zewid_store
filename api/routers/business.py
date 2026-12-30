from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_db_path, require_manager, unwrap
from api.schemas import CategorySectionIn, InvestorEntryIn, InvestorIn, SectionIn
from core import investors, sections

router = APIRouter(prefix="/api", tags=["business"])


@router.get("/sections")
def list_sections(user=Depends(require_manager)):
    return sections.list_sections(get_db_path())


@router.post("/sections")
def create_section(body: SectionIn, user=Depends(require_manager)):
    return unwrap(sections.save_section(body.name, get_db_path()))


@router.put("/sections/{section_id}")
def rename_section(section_id: int, body: SectionIn, user=Depends(require_manager)):
    return unwrap(sections.save_section(body.name, get_db_path(), section_id))


@router.delete("/sections/{section_id}")
def remove_section(section_id: int, user=Depends(require_manager)):
    return unwrap(sections.delete_section(section_id, get_db_path()))


@router.put("/categories/{category_id}/section")
def assign_section(category_id: int, body: CategorySectionIn, user=Depends(require_manager)):
    return unwrap(sections.set_category_section(category_id, body.section_id, get_db_path()))


@router.get("/analytics/sections")
def sections_report(date_from: Optional[str] = None, date_to: Optional[str] = None, user=Depends(require_manager)):
    try:
        return sections.sections_report(get_db_path(), date_from, date_to)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/investors")
def list_investors(user=Depends(require_manager)):
    return investors.list_investors(get_db_path())


@router.post("/investors")
def create_investor(body: InvestorIn, user=Depends(require_manager)):
    return unwrap(investors.save_investor(get_db_path(), body.name, body.phone, body.notes, body.profit_percent))


@router.put("/investors/{investor_id}")
def edit_investor(investor_id: int, body: InvestorIn, user=Depends(require_manager)):
    return unwrap(investors.save_investor(get_db_path(), body.name, body.phone, body.notes, body.profit_percent, investor_id))


@router.delete("/investors/{investor_id}")
def remove_investor(investor_id: int, user=Depends(require_manager)):
    return unwrap(investors.delete_investor(investor_id, get_db_path()))


@router.get("/investors/{investor_id}")
def investor_details(investor_id: int, date_from: Optional[str] = None, date_to: Optional[str] = None, user=Depends(require_manager)):
    return unwrap(investors.investor_details(investor_id, get_db_path(), date_from, date_to))


@router.post("/investors/{investor_id}/entries")
def create_entry(investor_id: int, body: InvestorEntryIn, user=Depends(require_manager)):
    return unwrap(investors.add_entry(investor_id, body.kind, body.amount, body.entry_date, body.notes, get_db_path(), user["id"]))


@router.delete("/investors/{investor_id}/entries/{entry_id}")
def remove_entry(investor_id: int, entry_id: int, user=Depends(require_manager)):
    return unwrap(investors.delete_entry(investor_id, entry_id, get_db_path()))
