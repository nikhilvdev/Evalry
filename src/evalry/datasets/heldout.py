"""Held-out items at run time: only a worker reads them, and it checks them against the hash recorded at creation (plan §5)."""

import threading
from typing import Protocol

from evalry.datasets.model import DatasetItem, DatasetRecord, merge
from evalry.datasets.suite import task_from_item
from evalry.schemas import DatasetRef, Task


class _Source(Protocol):
    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetRecord | None: ...
    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetItem] | None: ...


class HeldOutTasks:
    """The held-out tasks of dataset versions, read through a worker's backend and cached for the worker's life (a version is
    immutable, and the cache holds the hash it was verified against). Raises ValueError if the stored items no longer match
    the version the run declared, so a tampered or incomplete held-out set is never graded against."""

    def __init__(self, source: _Source) -> None:
        self._source = source
        self._cache: dict[tuple[str, str, str, str, str], dict[str, Task]] = {}
        self._lock = threading.Lock()

    def get(self, tenant_id: str, project_id: str, ref: DatasetRef, task_id: str) -> Task:
        key = (tenant_id, project_id, ref.dataset_id, ref.version, ref.content_hash)
        with self._lock:
            if key not in self._cache:
                self._cache[key] = self._load(tenant_id, project_id, ref)
            tasks = self._cache[key]
        if task_id not in tasks:
            raise ValueError(
                f"Held-out item {task_id!r} is not a gradable code task of dataset {ref.dataset_id!r} version {ref.version!r}."
            )
        return tasks[task_id]

    def _load(self, tenant_id: str, project_id: str, ref: DatasetRef) -> dict[str, Task]:
        record = self._source.get_dataset_record(tenant_id, project_id, ref.dataset_id, ref.version)
        held = self._source.get_held_out_items(tenant_id, project_id, ref.dataset_id, ref.version)
        if record is None or held is None:
            raise ValueError(
                f"Dataset {ref.dataset_id!r} version {ref.version!r} was not found for this project."
            )
        full = merge(record, held)  # raises if the stored items do not match the recorded hash
        if full.content_hash != ref.content_hash:
            raise ValueError(
                f"Dataset {ref.dataset_id!r} version {ref.version!r} no longer has the content hash the run declared. "
                "Do not grade against it; request the run again from the current version."
            )
        gradable = set(record.held_out_gradable)
        return {i.id: task_from_item(i) for i in held if i.id in gradable}
