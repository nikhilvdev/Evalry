"""Signed gate decisions, and disputes of a blocking decision."""

from fastapi import APIRouter

from evalry.access import AccessError
from evalry.api.core.deps import Ctx, Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.schemas.gates import DisputePage, DisputeRequest, GateRequest, RegressionGateRequest
from evalry.api.services import gates as service
from evalry.evalops import disputes
from evalry.gates.hard import GateDecision

router = APIRouter(prefix="/v1/projects/{project_id}")


@router.post("/runs/{run_id}/gate")
def record_gate_decision(
    project_id: ProjectId, run_id: SubjectId, body: GateRequest, scope: Scope, ctx: Ctx
) -> GateDecision:
    return service.record_gate_decision(scope, ctx, project_id, run_id, body)


@router.post("/runs/{run_id}/regression-gate")
def record_regression_decision(
    project_id: ProjectId, run_id: SubjectId, body: RegressionGateRequest, scope: Scope, ctx: Ctx
) -> GateDecision:
    """Gate a run against an approved baseline: block when the whole interval of the change in the primary metric lies below
    minus the threshold. Needs at least 100 tasks and 5 samples per task in both runs, else `409` and nothing is recorded."""
    return service.record_regression_decision(scope, ctx, project_id, run_id, body)


@router.get("/decisions/{decision_id}")
def get_decision(project_id: ProjectId, decision_id: SubjectId, scope: Scope) -> GateDecision:
    return scope.get_decision(project_id, decision_id)


@router.post("/decisions/{decision_id}/dispute", status_code=201)
def open_dispute(
    project_id: ProjectId, decision_id: SubjectId, body: DisputeRequest, scope: Scope
) -> disputes.Dispute:
    """Contest a blocking decision (author or higher). The decision stays as signed; the outcome is a separate record."""
    try:
        return scope.open_dispute(project_id, decision_id, body.reason, body.task_ids)
    except ValueError as e:
        raise AccessError(str(e)) from e


@router.get("/decisions/{decision_id}/dispute")
def get_dispute(project_id: ProjectId, decision_id: SubjectId, scope: Scope) -> disputes.DisputeView:
    return scope.get_dispute(project_id, decision_id)


@router.get("/disputes")
def list_disputes(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> DisputePage:
    items, nxt = page_by_offset(scope.list_disputes(project_id), limit, cursor)
    return DisputePage(items=items, next_cursor=nxt)


@router.post("/decisions/{decision_id}/dispute/resolution", status_code=201)
def resolve_dispute(
    project_id: ProjectId, decision_id: SubjectId, body: disputes.ResolutionIn, scope: Scope
) -> disputes.Resolution:
    """Settle a dispute (approver or higher, not its opener): reject, approve an expiring exception, or point at a correction."""
    try:
        return scope.resolve_dispute(project_id, decision_id, body)
    except ValueError as e:
        raise AccessError(str(e)) from e
