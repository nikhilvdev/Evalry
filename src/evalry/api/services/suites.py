"""Suites built from approved datasets."""

from evalry.access import Action, Conflict, ScopedStore
from evalry.access.model import Created
from evalry.api.schemas.suites import SkippedItem, SuiteFromDataset, SuiteFromDatasetCreated
from evalry.datasets.suite import to_tasks
from evalry.schemas import SuiteSource


def suite_from_dataset(
    scope: ScopedStore, project_id: str, version: str, body: SuiteFromDataset
) -> tuple[SuiteFromDatasetCreated, Created]:
    """Create a suite version from an approved dataset version, recording which one. The same request again is a no-op; a
    different dataset or splits under the same suite version is a conflict, since suite versions are immutable."""
    scope.require(project_id, Action.SUBMIT)
    digest = scope.require_approved_dataset(
        project_id, body.dataset_id, body.version
    )  # refuses anything not approved
    view = scope.get_dataset(project_id, body.dataset_id, body.version)
    visible: list[str] = [x for x in body.splits if x != "held_out"]
    wants_held_out = "held_out" in body.splits
    tasks, skipped = to_tasks(view.items, visible)
    held_ids = scope.held_out_task_ids(project_id, body.dataset_id, body.version) if wants_held_out else []
    if not tasks and not held_ids:
        raise Conflict(
            f"Dataset {body.dataset_id!r} version {body.version!r} has no gradable code task in {list(body.splits)} "
            f"({len(skipped)} skipped). Add items with tests, or choose other splits."
        )
    source = SuiteSource(
        dataset_id=body.dataset_id, version=body.version, content_hash=digest, held_out=wants_held_out
    )
    made = scope.put_suite(project_id, version, tasks, source)
    out = SuiteFromDatasetCreated(
        suite_version=version, content_hash=made.content_hash, source=source, tasks=len(tasks),
        held_out_tasks=len(held_ids), held_out_skipped=view.held_out_count - len(held_ids) if wants_held_out else 0,
        skipped=[SkippedItem(item_id=s.item_id, why=s.why) for s in skipped],
    )  # fmt: skip
    return out, made
