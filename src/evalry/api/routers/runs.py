"""Evaluation runs: queue them, import them, read their immutable results."""

from fastapi import APIRouter

from evalry.api.core.deps import Ctx, Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_key
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.schemas.common import IdPage
from evalry.api.schemas.runs import RunRequest, RunStatus
from evalry.api.services import runs as service
from evalry.schemas import RunRecord

router = APIRouter(prefix="/v1/projects/{project_id}")


@router.post("/runs", status_code=201)
def import_run(project_id: ProjectId, record: RunRecord, scope: Scope) -> dict[str, str]:
    """Store a run record produced elsewhere (for example a local run). Imported runs are history, not baselines."""
    service.import_run(scope, project_id, record)
    return {"run_id": record.run_id}


@router.get("/runs")
def list_runs(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> IdPage:
    items, nxt = page_by_key(scope.list_runs(project_id), str, limit, cursor)
    return IdPage(items=items, next_cursor=nxt)


@router.get("/runs/{run_id}")
def get_run(project_id: ProjectId, run_id: SubjectId, scope: Scope) -> RunRecord:
    return scope.get_run(project_id, run_id)


@router.post("/run-requests", status_code=202)
def request_run(project_id: ProjectId, body: RunRequest, scope: Scope, ctx: Ctx) -> dict[str, str | int]:
    """Queue a run of a stored suite version for a worker. Same suite and generator name: same run id, nothing duplicated."""
    return service.request_run(scope, ctx, project_id, body)


@router.get("/run-requests/{run_id}")
def run_status(project_id: ProjectId, run_id: SubjectId, scope: Scope, ctx: Ctx) -> RunStatus:
    """Progress of a queued run. Once every job is done this records the immutable run (author or higher, as workers
    cannot write runs); polling again is harmless. shortcut: ``started_at`` is the time of recording, not of submission."""
    return service.run_status(scope, ctx, project_id, run_id)
