"""Deterministic graders (plan §4). Each returns a GraderScore with the version needed to reproduce it."""

import hashlib
from typing import Literal

from evalry.log import get_logger
from evalry.runner.sandbox import DOCKER_FAILURE, SandboxFailure, run_python_tests, run_python_tests_rpc
from evalry.schemas import GraderScore, Task

log = get_logger("grader")

# "2": hidden tests run out of process by default; a test that cannot be proxied fails closed (score 0).
PYTHON_TESTS_VERSION = "2"

Isolation = Literal["rpc", "inprocess"]
DEFAULT_ISOLATION: Isolation = "rpc"


def python_tests(
    task: Task, code: str, *, timeout_s: float = 10, isolation: Isolation = DEFAULT_ISOLATION
) -> tuple[GraderScore, bool]:
    """Score 1 if the hidden tests exit 0, else 0. The bool is the hard-fail flag (timeout) for ``composite``.

    Raises ``SandboxFailure`` when Docker could not run the job: that is not a failing solution, and it is never scored."""
    run = run_python_tests_rpc if isolation == "rpc" else run_python_tests
    r = run(code, task.tests, timeout_s=timeout_s)
    # What the sandbox answered, by size and hash only: stderr can quote a hidden test, so it is never logged as text.
    log.info(
        "sandbox verdict", task_id=task.id, isolation=isolation, exit_code=r.exit_code, timed_out=r.timed_out,
        stderr_bytes=len(r.stderr), stderr_sha256=hashlib.sha256(r.stderr.encode()).hexdigest()[:16],
        tests_sha256=hashlib.sha256(task.tests.encode()).hexdigest()[:16],
    )  # fmt: skip
    if (
        DOCKER_FAILURE <= r.exit_code <= DOCKER_FAILURE + 2
    ):  # Docker's own exit codes: nothing was graded, so there is no score
        raise SandboxFailure(
            f"Docker could not run the grading containers (exit {r.exit_code}): {r.stderr.strip()[:200] or 'no detail'}"
        )
    evidence = "timeout" if r.timed_out else r.stderr[-500:]
    score = GraderScore(
        grader="tests", grader_version=PYTHON_TESTS_VERSION, score=float(r.exit_code == 0), evidence=evidence
    )
    return score, r.timed_out
