"""Building suite tasks from dataset items, and storing which dataset a suite came from."""

import pytest

from evalry import datasets as ds
from evalry.datasets.suite import to_tasks
from evalry.schemas import SuiteSource
from evalry.storage.backend import MemoryBackend
from tests.conftest import PgDb
from tests.helpers.dataset_versions import with_tests


def item(id: str, split: str, content: dict[str, object]) -> ds.DatasetItem:
    return ds.DatasetItem.model_validate({
        "id": id, "split": split, "content": content, "tags": ["language:python"],
        "provenance": {
            "source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01", "synthetic": True,
            "sensitivity": "confidential",
        },
    })  # fmt: skip


def test_only_gradable_code_tasks_in_the_chosen_splits_become_tasks_and_the_rest_is_reported() -> None:
    items = [
        item(
            "a", "dev", {"kind": "code_task", "prompt": "p", "tests": "assert True", "reference": "return 1"}
        ),
        item(
            "b",
            "validation",
            {"kind": "code_task", "prompt": "q", "tests": "assert True", "language": "javascript"},
        ),
        item("c", "dev", {"kind": "code_task", "prompt": "no tests"}),
        item("d", "dev", {"kind": "custom", "data": {"x": 1}}),
    ]
    tasks, skipped = to_tasks(items, ["dev", "validation"])
    assert [(t.id, t.language, t.sensitivity, t.tags) for t in tasks] == [
        ("a", "python", "confidential", ["language:python"]),
        ("b", "javascript", "confidential", ["language:python"]),
    ]
    assert [(s.item_id, s.why) for s in skipped] == [
        ("c", "the item has no tests to grade with"), ("d", "custom items are not code tasks"),
    ]  # fmt: skip
    assert [t.id for t in to_tasks(items, ["validation"])[0]] == ["b"] and to_tasks([], ["dev"]) == ([], [])


def test_held_out_items_can_never_go_into_a_suite() -> None:
    with pytest.raises(ValueError, match="Held-out items cannot go into a suite"):
        to_tasks([], ["dev", "held_out"])
    held = item("h", "held_out", {"kind": "code_task", "prompt": "p", "tests": "assert True"})
    assert to_tasks([held], ["dev", "validation"]) == ([], [])  # and one that arrives anyway is ignored


def test_the_source_is_stored_with_the_suite_and_only_for_that_suite() -> None:
    b, ref = MemoryBackend(), SuiteSource(dataset_id="ds", version="v1", content_hash="a" * 64)
    tasks, _ = to_tasks(with_tests().items, ["dev"])
    assert b.put_suite("acme", "app", "s1", tasks, "alice", ref) and b.put_suite(
        "acme", "app", "s2", tasks, "alice"
    )
    assert b.get_suite_source("acme", "app", "s1") == ref
    assert (
        b.get_suite_source("acme", "app", "s2") is None and b.get_suite_source("globex", "app", "s1") is None
    )


def test_postgres_keeps_the_source_immutable_and_tenant_scoped(pg_db: PgDb) -> None:
    from evalry.storage.pgstore import PostgresBackend

    ref = SuiteSource(dataset_id="ds", version="v1", content_hash="a" * 64)
    tasks, _ = to_tasks(with_tests().items, ["dev"])
    pg = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        for t in ("acme", "globex"):
            pg.create_tenant(t, "admin")
            pg.create_project(t, "app")
        assert pg.put_suite("acme", "app", "s1", tasks, "alice", ref) is not None
        assert (
            pg.put_suite("acme", "app", "s1", tasks, "alice", None) is None
        )  # immutable: the source cannot be replaced
        assert pg.get_suite_source("acme", "app", "s1") == ref
        assert pg.put_suite("acme", "app", "plain", tasks, "alice") is not None
        assert pg.get_suite_source("acme", "app", "plain") is None
        assert pg.get_suite_source("globex", "app", "s1") is None  # another tenant sees nothing
    finally:
        pg.close()
