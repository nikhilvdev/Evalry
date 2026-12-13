"""Dataset versions that need the sandbox: shared by the tests of the worker path."""

from datetime import UTC, datetime

from evalry import datasets as ds

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def with_tests(name: str = "t1") -> ds.DatasetVersion:
    """A version that needs the sandbox: a task with tests, plus a held-out one the API role can never read back."""

    def code_task(id: str, split: str, ref: str) -> ds.DatasetItem:
        return ds.DatasetItem.model_validate({
            "id": id, "split": split,
            "content": {"kind": "code_task", "prompt": f"task {id}", "tests": "assert True", "reference": ref, "stub": "BUG"},
            "provenance": {"source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01", "synthetic": True},
        })  # fmt: skip

    return ds.DatasetVersion(
        dataset_id="dv", version=name, created_by="alice", created_at=NOW,
        items=[code_task("a", "dev", "return 1"), code_task("h", "held_out", "return 2")],
    )  # fmt: skip
