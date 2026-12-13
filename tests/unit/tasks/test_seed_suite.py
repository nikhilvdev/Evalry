"""The bundled seed suite (suites/seed-python): enough valid tasks to let a regression gate run, and tests that really test.

The references and tests are this repository's own trusted code, so they run in-process here. The sandbox version of this check
(real containers, ``rpc`` isolation) is in tests/sandbox/test_seed_rpc.py.
"""

import ast
import signal
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from evalry.schemas import Task, load_task
from evalry.scoring.compare import MIN_TASKS

SUITE = Path(__file__).resolve().parents[3] / "suites" / "seed-python"
FILES = sorted(SUITE.glob("*.yaml"))
TASKS: dict[str, Task] = {t.id: t for t in (load_task(p) for p in FILES)}


def tag(task: Task, prefix: str) -> str:
    [value] = [t.split(":", 1)[1] for t in task.tags if t.startswith(prefix + ":")]
    return value


def defined_functions(source: str) -> list[str]:
    return [n.name for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)]


class Timeout(Exception):
    pass


def alarm(_signum: int, _frame: Any) -> None:
    raise Timeout("took more than 5 seconds")


def run_tests(tests: str, namespace: dict[str, Any]) -> None:
    signal.signal(signal.SIGALRM, alarm)
    signal.alarm(5)
    try:
        exec(compile(tests, "<tests>", "exec"), namespace)  # noqa: S102 (this repository's own trusted tests)
    finally:
        signal.alarm(0)


@pytest.fixture(params=sorted(TASKS), ids=sorted(TASKS))
def task(request: pytest.FixtureRequest) -> Iterator[Task]:
    yield TASKS[request.param]


def test_the_suite_is_big_enough_for_a_regression_gate_and_every_file_is_a_valid_task() -> None:
    assert len(FILES) >= MIN_TASKS, f"{len(FILES)} tasks; regression gates need {MIN_TASKS}"
    assert len(TASKS) == len(FILES), "two files share a task id"
    for p in FILES:
        t = TASKS[load_task(p).id]
        assert p.stem == t.id, f"{p.name}: the file name must be the task id"
        assert (t.language, t.tier, t.sensitivity) == ("python", 1, "public")


def test_the_suite_covers_many_areas_and_difficulties_without_one_dominating() -> None:
    categories = Counter(tag(t, "category") for t in TASKS.values())
    difficulties = Counter(tag(t, "difficulty") for t in TASKS.values())
    assert len(categories) >= 10 and max(categories.values()) / len(TASKS) <= 0.15, categories
    assert set(difficulties) == {"easy", "medium", "hard"} and min(difficulties.values()) >= 10, difficulties
    assert all("seed" in t.tags and len(t.tags) == 3 for t in TASKS.values())


def test_a_task_has_a_reference_that_passes_its_own_tests(task: Task) -> None:
    assert task.reference, "a seed task needs a reference solution"
    ns: dict[str, Any] = {}
    exec(compile(task.reference, "<reference>", "exec"), ns)  # noqa: S102 (this repository's own trusted reference)
    run_tests(task.tests, ns)


def test_a_solution_that_does_nothing_fails_the_tests(task: Task) -> None:
    """A test that a stub passes tests nothing: every function the reference defines is replaced by one that returns None."""
    assert task.reference
    stub: dict[str, Any] = {name: (lambda *a, **k: None) for name in defined_functions(task.reference)}
    with pytest.raises(Exception):  # noqa: B017 (any failure counts: an assertion, or a call the stub cannot satisfy)
        run_tests(task.tests, stub)


def test_the_prompt_names_every_function_the_tests_call(task: Task) -> None:
    assert task.reference
    for name in defined_functions(task.reference):
        assert f"{name}(" in task.prompt, f"the prompt never says the function is called {name}"


def test_a_task_has_enough_checks_to_mean_something(task: Task) -> None:
    checks = sum(1 for n in ast.walk(ast.parse(task.tests)) if isinstance(n, ast.Assert))
    assert checks >= 4, f"only {checks} assertions"
    assert len(task.prompt) >= 40 and task.prompt.startswith("Write ")


def test_no_prompt_gives_away_a_test_value_verbatim(task: Task) -> None:
    """A prompt may show a tiny example, but not paste an assertion, which would hand a generator the hidden tests."""
    first = task.tests.splitlines()[0].strip()
    assert first not in task.prompt
