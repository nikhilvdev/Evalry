"""The seed suite in the real sandbox: every reference passes its tests under ``rpc`` isolation, and a do-nothing stub fails.

``rpc`` carries values between two containers as JSON, so a task whose arguments or results cannot cross (a class, a generator,
an unsupported type) fails here and nowhere else. By default one task per category runs, to keep the suite fast; set
EVALRY_SEED_FULL=1 to run all of them (several minutes). Needs Docker; skipped without it.
"""

import ast
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from evalry.datasets.validation import sandbox_runner
from evalry.schemas import Task, load_task

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0,
    reason="Docker is not available",
)

SUITE = Path(__file__).resolve().parents[2] / "suites" / "seed-python"
TASKS = [load_task(p) for p in sorted(SUITE.glob("*.yaml"))]


def category(t: Task) -> str:
    return next(x for x in t.tags if x.startswith("category:"))


def chosen() -> list[Task]:
    if os.environ.get("EVALRY_SEED_FULL") == "1":
        return TASKS
    first: dict[str, Task] = {}
    for t in TASKS:
        first.setdefault(category(t), t)
    return list(first.values())


def stub_source(reference: str) -> str:
    names = [n.name for n in ast.parse(reference).body if isinstance(n, ast.FunctionDef)]
    return "\n".join(f"def {n}(*args, **kwargs):\n    return None" for n in names)


@pytest.mark.parametrize("task", chosen(), ids=lambda t: t.id)
def test_the_reference_passes_in_the_sandbox_and_a_stub_does_not(task: Task) -> None:
    run = sandbox_runner(timeout_s=20)
    assert task.reference
    assert run(task.reference, task.tests) is True, (
        f"{task.id}: the reference fails its tests under rpc isolation"
    )
    assert run(stub_source(task.reference), task.tests) is False, f"{task.id}: a do-nothing stub passes"
