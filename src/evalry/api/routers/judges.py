"""Calibration records that decide whether an LLM judge may gate."""

from fastapi import APIRouter

from evalry.api.core.deps import Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import ProjectId
from evalry.api.schemas.judges import CalibrationPage
from evalry.api.services import judges as service
from evalry.judge.calibration import CalibrationRecord, CalibrationReport

router = APIRouter(prefix="/v1/projects/{project_id}/judge-calibrations")


@router.post("", status_code=201)
def record_calibration(project_id: ProjectId, body: CalibrationReport, scope: Scope) -> CalibrationRecord:
    """Record the result of ``evalry judge-calibrate`` (approver or higher). ``passed`` is recomputed here from the numbers
    against the plan's targets, never taken from the caller. shortcut: the numbers themselves are the approver's word."""
    return service.record_calibration(scope, project_id, body)


@router.get("")
def list_calibrations(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> CalibrationPage:
    items, nxt = page_by_offset(scope.list_calibrations(project_id), limit, cursor)
    return CalibrationPage(items=items, next_cursor=nxt)
