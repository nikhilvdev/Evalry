"""Eval health, production signals and eval incidents."""

from typing import Annotated

from fastapi import APIRouter, Query

from evalry.access import AccessError
from evalry.api.core.deps import Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.schemas.monitoring import IncidentPage, IncidentRequest, IncidentView, SignalBatch
from evalry.evalops import health, monitoring

router = APIRouter(prefix="/v1/projects/{project_id}")


@router.get("/eval-health")
def eval_health(project_id: ProjectId, scope: Scope) -> health.EvalHealth:
    """Can this project's scores block a release? Flakiness, saturation, coverage, judges, gates and cost, plus open issues."""
    return scope.eval_health(project_id)


@router.post("/production-signals", status_code=202)
def ingest_signals(project_id: ProjectId, body: SignalBatch, scope: Scope) -> dict[str, int]:
    """Masked production outcomes (never code or user content: the schema has no room for it). Resending is harmless."""
    return scope.ingest_signals(project_id, body.signals)


@router.get("/production-monitor")
def production_monitor(
    project_id: ProjectId, scope: Scope, days: Annotated[int, Query(ge=1, le=365)] = 30
) -> monitoring.MonitorReport:
    """Offline scores of the latest run against production outcomes, task by task, with findings where they disagree."""
    return scope.production_monitor(project_id, days)


@router.post("/eval-incidents", status_code=201)
def open_incident(project_id: ProjectId, body: IncidentRequest, scope: Scope) -> monitoring.Incident:
    return scope.open_incident(project_id, body.task_id, body.kind, body.note)


@router.get("/eval-incidents")
def list_incidents(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> IncidentPage:
    found, nxt = page_by_offset(scope.list_incidents(project_id), limit, cursor)
    views = [IncidentView(incident=i, closure=c, state="closed" if c else "open") for i, c in found]
    return IncidentPage(items=views, next_cursor=nxt)


@router.post("/eval-incidents/{incident_id}/closure", status_code=201)
def close_incident(
    project_id: ProjectId, incident_id: SubjectId, body: monitoring.ClosureIn, scope: Scope
) -> monitoring.Closure:
    try:
        return scope.close_incident(project_id, incident_id, body)
    except ValueError as e:
        raise AccessError(str(e)) from e
