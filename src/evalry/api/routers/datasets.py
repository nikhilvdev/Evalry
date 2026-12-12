"""Versioned datasets with provenance, splits, a review lifecycle and automatic quality checks.

Held-out items are accepted here and never returned by any route: only the runner side can read them back.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from evalry import datasets
from evalry.api.core.deps import Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_key, page_by_offset
from evalry.api.core.params import DatasetName, ProjectId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.common import IdPage
from evalry.api.schemas.datasets import (
    DatasetBody,
    DatasetCreated,
    DatasetItemPage,
    DatasetSummary,
    EventPage,
    MoveDataset,
)
from evalry.api.services import datasets as service
from evalry.datasets import checks as dataset_checks

router = APIRouter(prefix="/v1/projects/{project_id}/datasets")


@router.get("")
def list_datasets(
    project_id: ProjectId, scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> IdPage:
    items, nxt = page_by_key(scope.list_datasets(project_id), str, limit, cursor)
    return IdPage(items=items, next_cursor=nxt)


@router.get("/{dataset_id}/versions")
def list_dataset_versions(
    project_id: ProjectId,
    dataset_id: DatasetName,
    scope: Scope,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> IdPage:
    items, nxt = page_by_key(scope.list_dataset_versions(project_id, dataset_id), str, limit, cursor)
    return IdPage(items=items, next_cursor=nxt)


@router.put("/{dataset_id}/versions/{version}", status_code=201, responses=IDEMPOTENT)
def create_dataset_version(
    project_id: ProjectId,
    dataset_id: DatasetName,
    version: DatasetName,
    body: DatasetBody,
    scope: Scope,
    response: Response,
) -> DatasetCreated:
    """Create an immutable dataset version in draft (author or higher) and run the quality checks on it. The creator
    comes from the token. Versions are never edited: a problem found by the checks is fixed in a new version."""
    try:
        outcome, is_new = service.create_version(scope, project_id, dataset_id, version, body.items)
    except (
        ValidationError
    ) as e:  # a rule across items (duplicate ids...): same 422 shape as any invalid request
        raise RequestValidationError(
            [{**err, "loc": ("body", *err["loc"])} for err in e.errors(include_input=False)]
        ) from e
    created(response, is_new, f"/v1/projects/{project_id}/datasets/{dataset_id}/versions/{version}")
    return outcome


@router.get("/{dataset_id}/versions/{version}")
def get_dataset(
    project_id: ProjectId, dataset_id: DatasetName, version: DatasetName, scope: Scope
) -> DatasetSummary:
    return DatasetSummary.of(scope.get_dataset(project_id, dataset_id, version))


@router.get("/{dataset_id}/versions/{version}/items")
def list_dataset_items(
    project_id: ProjectId,
    dataset_id: DatasetName,
    version: DatasetName,
    scope: Scope,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    split: Annotated[
        Literal["dev", "validation"] | None, Query(description="Only items in this split.")
    ] = None,
    tag: Annotated[
        str | None, Query(pattern=datasets.TAG_PATTERN, description="Only items carrying this tag.")
    ] = None,
) -> DatasetItemPage:
    """The items of a version in id order, a page at a time. Held-out items are never returned, so `split` cannot name them."""
    return service.list_items(
        scope, project_id, dataset_id, version, split=split, tag=tag, limit=limit, cursor=cursor
    )


@router.get("/{dataset_id}/versions/{version}/checks")
def get_dataset_checks(
    project_id: ProjectId, dataset_id: DatasetName, version: DatasetName, scope: Scope
) -> dataset_checks.CheckReport:
    return scope.get_dataset_checks(project_id, dataset_id, version)


@router.get("/{dataset_id}/versions/{version}/history")
def get_dataset_history(
    project_id: ProjectId,
    dataset_id: DatasetName,
    version: DatasetName,
    scope: Scope,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> EventPage:
    items, nxt = page_by_offset(scope.dataset_history(project_id, dataset_id, version), limit, cursor)
    return EventPage(items=items, next_cursor=nxt)


@router.get("/{dataset_id}/versions/{version}/coverage")
def get_dataset_coverage(
    project_id: ProjectId, dataset_id: DatasetName, version: DatasetName, scope: Scope
) -> datasets.DatasetCoverage:
    return scope.dataset_coverage(project_id, dataset_id, version)


@router.post("/{dataset_id}/versions/{version}/state")
def move_dataset(
    project_id: ProjectId, dataset_id: DatasetName, version: DatasetName, body: MoveDataset, scope: Scope
) -> DatasetSummary:
    """Move a version through draft, review, approved, deprecated. Review needs an author, approving or deprecating an
    approver; approval is refused while a quality check failed or a required one did not run."""
    scope.move_dataset(project_id, dataset_id, version, body.to, body.note)
    return DatasetSummary.of(scope.get_dataset(project_id, dataset_id, version))


@router.get("/{dataset_id}/diff")
def get_dataset_diff(
    project_id: ProjectId,
    dataset_id: DatasetName,
    scope: Scope,
    old: Annotated[str, Query(pattern=datasets.ID_PATTERN)],
    new: Annotated[str, Query(pattern=datasets.ID_PATTERN)],
) -> datasets.Diff:
    return scope.dataset_diff(project_id, dataset_id, old, new)
