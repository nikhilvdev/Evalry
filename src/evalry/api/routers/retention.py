"""Retention: how long a project keeps raw run code, and the legal hold that freezes it."""

from fastapi import APIRouter, Response

from evalry.api.core.deps import Scope
from evalry.api.core.params import DatasetName, ProjectId, SubjectId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.retention import (
    DeletionRequest,
    ProjectDeletionView,
    PurgeView,
    RetentionRequest,
    RetentionView,
)
from evalry.retention import ContentDeletion, DatasetErasure, RetentionSetting

router = APIRouter(prefix="/v1/projects/{project_id}")


@router.get("/retention")
def get_retention(project_id: ProjectId, scope: Scope) -> RetentionView:
    """The retention policy in force for the project (viewer or higher)."""
    return RetentionView(policy=scope.get_retention(project_id))


@router.put("/retention")
def set_retention(project_id: ProjectId, body: RetentionRequest, scope: Scope) -> RetentionSetting:
    """Set the retention window and legal hold (tenant admin). Each change is a new immutable version, audited. Sending the
    policy already in force is a safe retry. Only stored run code is ever purged: run records, scores, decisions and the audit
    log stay."""
    return scope.set_retention(project_id, code_days=body.code_days, hold=body.hold, reason=body.reason)


@router.post("/retention/purge")
def purge_retention(project_id: ProjectId, scope: Scope) -> PurgeView:
    """Delete the stored code of runs past the window (tenant admin). Does nothing under a legal hold or without a window.
    Safe to repeat; schedule it (for example daily) from your own scheduler."""
    return PurgeView(removed=scope.purge_expired_code(project_id))


@router.put("/runs/{run_id}/content-deletion", status_code=201, responses=IDEMPOTENT)
def delete_run_content(
    project_id: ProjectId, run_id: SubjectId, body: DeletionRequest, scope: Scope, response: Response
) -> ContentDeletion:
    """Delete one run's stored code on request (tenant admin). The run's scores, gate decisions and the audit log stay, and
    the deletion is recorded permanently. Refused with 409 while the project is under a legal hold. The same request again
    returns the first record."""
    deletion, is_new = scope.delete_run_content(project_id, run_id, body.reason)
    created(response, is_new, f"/v1/projects/{project_id}/runs/{run_id}/content-deletion")
    return deletion


@router.get("/runs/{run_id}/content-deletion")
def get_content_deletion(project_id: ProjectId, run_id: SubjectId, scope: Scope) -> ContentDeletion:
    """The record that a run's code was deleted on request (viewer or higher); 404 if it was not."""
    return scope.content_deletion(project_id, run_id)


@router.put("/content-deletion")
def delete_project_content(project_id: ProjectId, body: DeletionRequest, scope: Scope) -> ProjectDeletionView:
    """Delete the stored code of every run in the project on request (tenant admin). Refused with 409 under a legal hold.
    Safe to repeat: runs already deleted are skipped, so a half-finished request is finished by asking again."""
    runs, objects = scope.delete_project_content(project_id, body.reason)
    return ProjectDeletionView(runs=runs, objects=objects)


@router.put("/datasets/{dataset_id}/versions/{version}/erasure", status_code=201, responses=IDEMPOTENT)
def erase_dataset(
    project_id: ProjectId,
    dataset_id: DatasetName,
    version: DatasetName,
    body: DeletionRequest,
    scope: Scope,
    response: Response,
) -> DatasetErasure:
    """Erase a dataset version's content on request (tenant admin): its items, its held-out items and the task content of every
    suite built from it. The version is deprecated, and its id and content hash stay, so past runs and gate decisions still say what
    they measured. Run records, scores and the audit log are kept. Refused with 409 under a legal hold. It cannot be undone; the
    same request again returns the first record."""
    erasure, is_new = scope.erase_dataset(project_id, dataset_id, version, body.reason)
    created(response, is_new, f"/v1/projects/{project_id}/datasets/{dataset_id}/versions/{version}/erasure")
    return erasure


@router.get("/datasets/{dataset_id}/versions/{version}/erasure")
def get_dataset_erasure(
    project_id: ProjectId, dataset_id: DatasetName, version: DatasetName, scope: Scope
) -> DatasetErasure:
    """The record that a version's content was erased on request (viewer or higher); 404 if it was not."""
    return scope.dataset_erasure(project_id, dataset_id, version)
