"""Held-out tasks as a worker reads them: only gradable code tasks, only for the version the run declared, hash-checked."""

import pytest

from evalry import datasets as ds
from evalry.datasets.heldout import HeldOutTasks
from evalry.schemas import DatasetRef
from tests.helpers.dataset_versions import with_tests


class Source:
    """What a worker's backend returns for one version; ``held`` can be altered to stand for a tampered store."""

    def __init__(self) -> None:
        self.record, self.held = ds.split_version(with_tests())
        self.reads = 0

    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> ds.DatasetRecord | None:
        self.reads += 1
        return self.record

    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[ds.DatasetItem] | None:
        return self.held


def ref(source: Source) -> DatasetRef:
    return DatasetRef(dataset_id="dv", version="t1", content_hash=source.record.content_hash)


def test_the_record_lists_only_the_held_out_code_tasks_a_worker_can_grade() -> None:
    src = Source()
    assert src.record.held_out_gradable == ["h"] and src.record.held_out_count == 1
    assert src.record.held_out_tags == {"h": []}  # labels per gradable id, never content
    assert "h" not in {i.id for i in src.record.items}  # the item itself is not on the record


def test_a_worker_gets_the_task_with_its_tests_and_caches_the_verified_version() -> None:
    src = Source()
    tasks = HeldOutTasks(src)
    t = tasks.get("acme", "app", ref(src), "h")
    assert (t.id, t.tests, t.reference) == ("h", "assert True", "return 2")
    tasks.get("acme", "app", ref(src), "h")
    assert src.reads == 1  # immutable, so read and verified once


def test_an_unknown_or_visible_item_is_refused() -> None:
    src = Source()
    for bad in ("nope", "a"):  # "a" is a dev item: this resolver is for held-out items only
        with pytest.raises(ValueError, match="not a gradable code task"):
            HeldOutTasks(src).get("acme", "app", ref(src), bad)


def test_a_version_whose_stored_items_were_changed_is_never_graded_against() -> None:
    src = Source()
    changed = src.held[0].model_copy(update={"tags": ["tampered"]})
    src.held = [changed]
    with pytest.raises(ValueError, match="does not match its recorded hash"):
        HeldOutTasks(src).get("acme", "app", ref(src), "h")
    src = Source()
    src.held = []  # incomplete
    with pytest.raises(ValueError, match="does not match its recorded hash"):
        HeldOutTasks(src).get("acme", "app", ref(src), "h")


def test_a_run_that_declared_other_content_is_refused() -> None:
    src = Source()
    stale = ref(src).model_copy(update={"content_hash": "0" * 64})
    with pytest.raises(ValueError, match="no longer has the content hash the run declared"):
        HeldOutTasks(src).get("acme", "app", stale, "h")
