"""Immutable suite versions: the tasks, including hidden tests, that a run executes."""

from fastapi import APIRouter, Response

from evalry.api.core.deps import Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_key
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.common import IdPage
from evalry.api.schemas.suites import SuiteBody, SuiteCreated, SuiteFromDataset, SuiteFromDatasetCreated
from evalry.api.services import suites as service

router = APIRouter(prefix="/v1/projects/{project_id}/suites")


@router.put("/{version}", status_code=201, responses=IDEMPOTENT)
def create_suite(
    project_id: ProjectId, version: SubjectId, body: SuiteBody, scope: Scope, response: Response
) -> SuiteCreated:
    """Create an immutable suite version. Hidden tests are in the body, so this and reads need author or higher."""
    made = scope.put_suite(project_id, version, body.tasks)
    created(response, made.created, f"/v1/projects/{project_id}/suites/{version}")
    return SuiteCreated(suite_version=version, content_hash=made.content_hash)


@router.put("/{version}/from-dataset", status_code=201, responses=IDEMPOTENT)
def create_suite_from_dataset(
    project_id: ProjectId, version: SubjectId, body: SuiteFromDataset, scope: Scope, response: Response
) -> SuiteFromDatasetCreated:
    """Create an immutable suite version from the tasks of an approved dataset version (dev and validation items). The suite
    records which dataset version it came from, so a run of it declares that dataset and a gate can require it."""
    out, made = service.suite_from_dataset(scope, project_id, version, body)
    created(response, made.created, f"/v1/projects/{project_id}/suites/{version}")
    return out


@router.get("")
def list_suites(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> IdPage:
    items, nxt = page_by_key(scope.list_suites(project_id), str, limit, cursor)
    return IdPage(items=items, next_cursor=nxt)


@router.get("/{version}")
def get_suite(project_id: ProjectId, version: SubjectId, scope: Scope) -> SuiteBody:
    return SuiteBody(tasks=scope.get_suite(project_id, version))
