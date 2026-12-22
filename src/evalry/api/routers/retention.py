"""Retention: how long a project keeps raw run code, and the legal hold that freezes it."""

from fastapi import APIRouter

from evalry.api.core.deps import Scope
from evalry.api.core.params import ProjectId
from evalry.api.schemas.retention import PurgeView, RetentionRequest, RetentionView
from evalry.retention import RetentionSetting

router = APIRouter(prefix="/v1/projects/{project_id}/retention")


@router.get("")
def get_retention(project_id: ProjectId, scope: Scope) -> RetentionView:
    """The retention policy in force for the project (viewer or higher)."""
    return RetentionView(policy=scope.get_retention(project_id))


@router.put("")
def set_retention(project_id: ProjectId, body: RetentionRequest, scope: Scope) -> RetentionSetting:
    """Set the retention window and legal hold (tenant admin). Each change is a new immutable version, audited. Sending the
    policy already in force is a safe retry. Only stored run code is ever purged: run records, scores, decisions and the audit
    log stay."""
    return scope.set_retention(project_id, code_days=body.code_days, hold=body.hold, reason=body.reason)


@router.post("/purge")
def purge_retention(project_id: ProjectId, scope: Scope) -> PurgeView:
    """Delete the stored code of runs past the window (tenant admin). Does nothing under a legal hold or without a window.
    Safe to repeat; schedule it (for example daily) from your own scheduler."""
    return PurgeView(removed=scope.purge_expired_code(project_id))
