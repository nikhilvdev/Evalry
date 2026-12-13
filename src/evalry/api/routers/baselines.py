"""Baselines: runs approved as the comparison point of regression gates."""

from fastapi import APIRouter, Response

from evalry.api.core.deps import Ctx, Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.baselines import BaselinePage, BaselineRequest
from evalry.gates.baseline import Baseline

router = APIRouter(prefix="/v1/projects/{project_id}/baselines")


@router.put("/{baseline_id}", status_code=201, responses=IDEMPOTENT)
def approve_baseline(
    project_id: ProjectId,
    baseline_id: SubjectId,
    body: BaselineRequest,
    scope: Scope,
    ctx: Ctx,
    response: Response,
) -> Baseline:
    """Approve a run as a baseline (approver or higher). It is recorded with who approved it, when and in which environment,
    and never changes. Only a run the platform graded itself qualifies; the same request again is a safe retry."""
    baseline, is_new = scope.put_baseline(
        project_id, baseline_id, body.run_id, environment=ctx.environment, note=body.note
    )
    created(response, is_new, f"/v1/projects/{project_id}/baselines/{baseline_id}")
    return baseline


@router.get("")
def list_baselines(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> BaselinePage:
    items, nxt = page_by_offset(scope.list_baselines(project_id), limit, cursor)
    return BaselinePage(items=items, next_cursor=nxt)


@router.get("/{baseline_id}")
def get_baseline(project_id: ProjectId, baseline_id: SubjectId, scope: Scope) -> Baseline:
    return scope.get_baseline(project_id, baseline_id)
