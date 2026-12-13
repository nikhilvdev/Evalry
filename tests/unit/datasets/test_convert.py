"""Turning task files into dataset items: stubs, splits that never move, and provenance on every item."""

from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from evalry.datasets import DatasetItem
from evalry.datasets.convert import assign_splits, stub_for, tasks_to_items
from evalry.datasets.model import CodeTaskContent
from evalry.scheduler.suite import load_suite
from evalry.schemas import Task

SEED = Path(__file__).resolve().parents[3] / "suites" / "seed-python"


def convert(tasks: list[Task]) -> list[DatasetItem]:
    return tasks_to_items(
        tasks, source="s", author="a", licence="MIT", created=date(2026, 12, 13), synthetic=True
    )


def task(id: str, reference: str | None = "def f():\n    return 1", **kw: object) -> Task:
    return Task.model_validate(
        {
            "id": id,
            "language": "python",
            "prompt": "Write f().",
            "tests": "assert f() == 1",
            "reference": reference,
            **kw,
        }
    )


def test_a_stub_defines_every_function_of_the_reference_and_returns_nothing() -> None:
    stub = stub_for("import re\n\ndef a(x):\n    return x\n\ndef b(x, y=1):\n    return y\n")
    assert stub == "def a(*args, **kwargs):\n    return None\ndef b(*args, **kwargs):\n    return None"
    ns: dict[str, object] = {}
    exec(stub, ns)  # noqa: S102 (a do-nothing function this module just generated)
    a = ns["a"]
    assert callable(a) and a(1) is None


@pytest.mark.parametrize("reference", ["x = 1", "def broken(:", ""])
def test_a_reference_with_no_function_or_not_python_gets_no_stub(reference: str) -> None:
    assert stub_for(reference) is None


def test_a_split_depends_only_on_the_id_so_adding_tasks_never_moves_one() -> None:
    ids = [f"t{i}" for i in range(300)]
    before = assign_splits(ids, 0.2, 0.1)
    after = assign_splits([*ids, *[f"new{i}" for i in range(50)]], 0.2, 0.1)
    assert all(after[i] == before[i] for i in ids), (
        "an existing item changed split"
    )  # a held-out item can never leak into dev
    assert assign_splits(list(reversed(ids)), 0.2, 0.1) == before  # and the order of the list does not matter
    counts = Counter(before.values())
    assert (
        40 <= counts["held_out"] <= 80 and 15 <= counts["validation"] <= 45 and counts["dev"] > 150
    )  # about 20%, 10%, 70%


def test_shares_that_leave_no_room_for_dev_are_refused() -> None:
    for held, val in ((-0.1, 0.1), (0.2, 1.0), (0.6, 0.4), (1.0, 0.0)):
        with pytest.raises(ValueError, match="Shares must be"):
            assign_splits(["a"], held, val)
    assert set(assign_splits(["a", "b"], 0.0, 0.0).values()) == {"dev"}


def test_every_item_carries_the_provenance_tags_and_stub_and_the_task_content() -> None:
    [item] = convert([task("a", tags=["category:x"], sensitivity="confidential")])
    assert (item.id, item.tags) == ("a", ["category:x", "language:python"])
    assert (item.provenance.source, item.provenance.licence, item.provenance.synthetic) == ("s", "MIT", True)
    assert (item.provenance.created, item.provenance.sensitivity) == (date(2026, 12, 13), "confidential")
    c = item.content
    assert c.kind == "code_task" and (c.prompt, c.tests, c.reference) == (
        "Write f().",
        "assert f() == 1",
        "def f():\n    return 1",
    )
    assert c.stub == "def f(*args, **kwargs):\n    return None"
    assert convert([task("b", tags=["language:python"])])[0].tags == ["language:python"]  # not added twice
    c2 = convert([task("c", reference=None)])[0].content
    assert isinstance(c2, CodeTaskContent) and c2.stub is None


def test_the_seed_suite_becomes_a_valid_dataset_with_all_three_splits_and_a_stub_for_every_task() -> None:
    tasks = load_suite(SEED)
    items = convert(tasks)
    assert len(items) == len(tasks) >= 100 and len({i.id for i in items}) == len(items)
    splits = Counter(i.split for i in items)
    assert set(splits) == {"dev", "validation", "held_out"} and splits["held_out"] >= 10
    assert all(i.content.kind == "code_task" and i.content.stub and i.content.reference for i in items)
    assert items == convert(tasks)
