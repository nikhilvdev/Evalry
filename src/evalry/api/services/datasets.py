"""Dataset versions: create one with its quality-check outcome, and read its items a page at a time."""

from typing import Literal

from evalry import datasets
from evalry.access import ScopedStore
from evalry.api.core.paging import page_by_key
from evalry.api.schemas.datasets import DatasetCreated, DatasetItemPage


def create_version(
    scope: ScopedStore, project_id: str, dataset_id: str, version: str, items: list[datasets.DatasetItem]
) -> tuple[DatasetCreated, bool]:
    """Create the version and report its quality checks. Returns the outcome and whether it was new (False when the identical
    content was sent again). ``pydantic.ValidationError`` from a rule across items (duplicate ids) is left to the caller."""
    made = scope.create_dataset_version(project_id, dataset_id, version, items)
    report = scope.get_dataset_checks(project_id, dataset_id, version)
    state = scope.dataset_history(project_id, dataset_id, version)[
        -1
    ].state  # a repeated PUT may find it moved on
    outcome = DatasetCreated(
        dataset_id=dataset_id, version=version, content_hash=made.content_hash, state=state,
        errors=len(report.errors()), blockers=report.blockers(),
    )  # fmt: skip
    return outcome, made.created


def list_items(
    scope: ScopedStore,
    project_id: str,
    dataset_id: str,
    version: str,
    *,
    split: Literal["dev", "validation"] | None,
    tag: str | None,
    limit: int,
    cursor: str | None,
) -> DatasetItemPage:
    """The items of a version in id order. Held-out items are never part of what the store hands out, so no filter reaches them."""
    rows = [
        i
        for i in scope.get_dataset(project_id, dataset_id, version).items
        if (split is None or i.split == split) and (tag is None or tag in i.tags)
    ]
    page, nxt = page_by_key(rows, lambda i: i.id, limit, cursor)
    return DatasetItemPage(items=page, next_cursor=nxt)
