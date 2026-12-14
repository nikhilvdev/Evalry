"""Baselines: runs approved as the comparison point of regression gates."""

from fastapi import APIRouter, Response

from evalry.api.core.deps import Ctx, Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.baselines import BaselinePage, BaselineRequest, BaselineView, RetireRequest

router = APIRouter(prefix="/v1/projects/{project_id}/baselines")


@router.put("/{baseline_id}", status_code=201, responses=IDEMPOTENT)
def approve_baseline(
    project_id: ProjectId,
    baseline_id: SubjectId,
    body: BaselineRequest,
    scope: Scope,
    ctx: Ctx,
    response: Response,
) -> BaselineView:
    """Approve a run as a baseline (approver or higher). It is recorded with who approved it, when and in which environment,
    and never changes. Only a run the platform graded itself qualifies; the same request again is a safe retry."""
    baseline, is_new = scope.put_baseline(
        project_id, baseline_id, body.run_id, environment=ctx.environment, note=body.note
    )
    created(response, is_new, f"/v1/projects/{project_id}/baselines/{baseline_id}")
    return BaselineView.of(baseline, scope.get_retirement(project_id, baseline_id))


@router.put("/{baseline_id}/retirement", status_code=201, responses=IDEMPOTENT)
def retire_baseline(
    project_id: ProjectId, baseline_id: SubjectId, body: RetireRequest, scope: Scope, response: Response
) -> BaselineView:
    """Retire a baseline (approver or higher): a regression gate that names it is refused from now on. This cannot be undone,
    because a baseline always means the same run; approve a new baseline from a recent run instead. Decisions already made
    against it stay as signed. The same request again is a safe retry; a different reason is a conflict."""
    retirement, is_new = scope.retire_baseline(project_id, baseline_id, body.reason)
    created(response, is_new, f"/v1/projects/{project_id}/baselines/{baseline_id}")
    return BaselineView.of(scope.get_baseline(project_id, baseline_id), retirement)


@router.get("")
def list_baselines(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> BaselinePage:
    retired = scope.list_retirements(project_id)
    items, nxt = page_by_offset(scope.list_baselines(project_id), limit, cursor)
    return BaselinePage(
        items=[BaselineView.of(b, retired.get(b.baseline_id)) for b in items], next_cursor=nxt
    )


@router.get("/{baseline_id}")
def get_baseline(project_id: ProjectId, baseline_id: SubjectId, scope: Scope) -> BaselineView:
    return BaselineView.of(
        scope.get_baseline(project_id, baseline_id), scope.get_retirement(project_id, baseline_id)
    )
