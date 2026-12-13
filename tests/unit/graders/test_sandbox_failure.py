"""A Docker failure is not a failing solution: it is never scored, never cached, and the job that hit it is retried."""

from pathlib import Path
from typing import Any

import pytest

from evalry.graders.cache import GradeCache
from evalry.graders.python_tests import python_tests
from evalry.runner.sandbox import SandboxFailure, SandboxResult
from evalry.scheduler.engine import grade
from evalry.scheduler.jobs import Job, JobQueue, State
from evalry.scheduler.worker import work
from evalry.schemas import SampleResult, Task

TASK = Task(id="t", language="python", prompt="Write f().", tests="assert f() == 1")


def sandbox_says(monkeypatch: pytest.MonkeyPatch, result: SandboxResult) -> None:
    monkeypatch.setattr("evalry.graders.python_tests.run_python_tests_rpc", lambda *a, **k: result)


@pytest.mark.parametrize("exit_code", [125, 126, 127])
def test_dockers_own_exit_codes_raise_instead_of_scoring(
    monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    sandbox_says(
        monkeypatch, SandboxResult(exit_code, "", "docker: Error response from daemon: no such image", False)
    )
    with pytest.raises(SandboxFailure, match=rf"exit {exit_code}.*no such image"):
        python_tests(TASK, "def f(): return 1")


@pytest.mark.parametrize(
    ("result", "score", "hard_fail"),
    [
        (SandboxResult(0, "", "", False), 1.0, False),
        (SandboxResult(1, "", "AssertionError", False), 0.0, False),  # the tests failed: a real 0
        (SandboxResult(3, "", "import failed", False), 0.0, False),
        (SandboxResult(137, "", "", False), 0.0, False),  # killed for memory: the solution's doing, a real 0
        (SandboxResult(-1, "", "", True), 0.0, True),  # the solution ran too long: a real 0, and a hard fail
        (SandboxResult(-2, "", "relay violation", False), 0.0, False),
    ],
)
def test_everything_the_solution_can_cause_is_still_scored(
    monkeypatch: pytest.MonkeyPatch, result: SandboxResult, score: float, hard_fail: bool
) -> None:
    sandbox_says(monkeypatch, result)
    s, hf = python_tests(TASK, "def f(): return 1")
    assert (s.score, hf) == (score, hard_fail)


def test_a_failure_is_not_cached_so_the_next_attempt_really_grades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = GradeCache(tmp_path / "cache")
    sandbox_says(monkeypatch, SandboxResult(125, "", "docker down", False))
    with pytest.raises(SandboxFailure):
        grade(TASK, "def f(): return 1", cache=cache)
    assert list((tmp_path / "cache").iterdir()) == []  # nothing was remembered
    sandbox_says(monkeypatch, SandboxResult(0, "", "", False))
    assert grade(TASK, "def f(): return 1", cache=cache).composite == 1.0  # and the retry got a real answer


def test_a_job_that_hits_a_sandbox_failure_is_retried_and_ends_up_graded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = JobQueue()
    job = queue.submit(Job(key="k" * 64, project_id="p", task_id="t", sample=0))
    calls: list[int] = []

    def execute(j: Job, task: Task) -> SampleResult:
        calls.append(1)
        if len(calls) == 1:
            raise SandboxFailure("Docker could not run the grading containers (exit 125): daemon busy")
        return SampleResult(
            task_id="t", task_hash="h", sample=0, generator_model="m", code="c", scores=[], composite=1.0
        )

    work(queue, {"t": TASK}, execute)
    done = queue.get(job.key)
    assert done.state is State.DONE and done.attempts == 2 and done.result and done.result.composite == 1.0


def test_a_sandbox_that_keeps_failing_fails_the_job_visibly_never_with_a_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = JobQueue()
    job = queue.submit(Job(key="j" * 64, project_id="p", task_id="t", sample=0))

    def execute(j: Job, task: Task) -> Any:
        raise SandboxFailure("Docker could not run the grading containers (exit 125): daemon down")

    work(queue, {"t": TASK}, execute)
    failed = queue.get(job.key)
    assert failed.state is State.FAILED and failed.result is None and "SandboxFailure" in failed.error
