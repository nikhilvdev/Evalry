"""Turn the items of an approved dataset version into the tasks of a suite or a run (plan §5, §8)."""

from typing import NamedTuple

from evalry.datasets.model import DatasetItem
from evalry.schemas import Task


class Skipped(NamedTuple):
    item_id: str
    why: str


def _why_not(item: DatasetItem) -> str | None:
    """Why an item cannot be graded, or None when it is a code task with tests."""
    c = item.content
    if c.kind != "code_task":
        return f"{c.kind} items are not code tasks"
    return None if c.tests is not None else "the item has no tests to grade with"


def task_from_item(item: DatasetItem) -> Task:
    """The task a gradable item describes. Raises ValueError for one that cannot be graded, naming why."""
    why = _why_not(item)
    c = item.content
    if why or c.kind != "code_task" or c.tests is None:  # the last two only narrow the type for the checker
        raise ValueError(f"Item {item.id!r} cannot be a task: {why}.")
    return Task(
        id=item.id, language=c.language, prompt=c.prompt, tests=c.tests, reference=c.reference, tags=item.tags,
        sensitivity=item.provenance.sensitivity,
    )  # fmt: skip


def to_tasks(items: list[DatasetItem], splits: list[str]) -> tuple[list[Task], list[Skipped]]:
    """The gradable code tasks among ``items`` in the chosen splits, and the items left out with the reason.

    Held-out items are refused outright: a suite stores its hidden tests where authors can read them back, so a held-out item
    must never pass through here (a worker reads those itself, at run time). Items that are not code tasks, or have no tests,
    cannot be graded and are reported, not dropped silently, so the suite's content says exactly what was built.
    """
    if "held_out" in splits:
        raise ValueError(
            "Held-out items cannot go into a suite: its tests are readable by authors. Use dev or validation."
        )
    tasks: list[Task] = []
    skipped: list[Skipped] = []
    for item in items:
        if item.split not in splits:
            continue
        why = _why_not(item)
        if why:
            skipped.append(Skipped(item.id, why))
        else:
            tasks.append(task_from_item(item))
    return tasks, skipped
