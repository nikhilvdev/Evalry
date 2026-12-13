"""The worker side of reference validation (plan §5 B): run the sandbox checks the API cannot, and file the result.

The API creates a dataset version with the checks that need no sandbox and leaves reference validation as ``not_run``. A worker
finds such versions, reads the full version (held-out items included: only worker roles can), checks it still matches the hash
recorded at creation, runs each reference solution and stub against its tests in the sandbox, and appends a new report. The latest
report governs approval, so the new one carries every other check's result over unchanged.

Two rules keep this safe. The sandbox is proved good with a known-good check before a batch, and a runner that cannot run raises
``SandboxUnavailable``: dataset versions are immutable, so a verdict of "the reference fails" recorded because Docker hiccuped
would leave a version unapprovable for good. Nothing is recorded then; the version stays pending and is retried.
"""

from datetime import UTC, datetime

from evalry.datasets.checks import (
    CheckConfig,
    CheckFinding,
    CheckResult,
    CodeRunner,
    SandboxUnavailable,
    check_reference_validation,
)
from evalry.datasets.model import merge
from evalry.log import get_logger
from evalry.storage.backend import Backend, PendingValidation, awaits_reference_validation

log = get_logger("datasets")

# A check that must pass in any working sandbox. If it does not, the sandbox is broken, not the dataset.
CANARY = ("x = 1", "assert x == 1")
DOCKER_FAILURE = 125  # Docker's own exit codes (125 to 127); the sandbox drivers never use them


def sandbox_runner(timeout_s: float = 10.0) -> CodeRunner:
    """A runner that grades in the sandbox with ``rpc`` isolation, the same mode gates accept, so a task that validates here is
    one that can be graded there (a task that needs a class or a callback fails closed in both)."""
    from evalry.runner.sandbox import (
        run_python_tests_rpc,  # a worker concern: not imported when the API loads this package
    )

    def run(code: str, tests: str) -> bool:
        try:
            result = run_python_tests_rpc(code, tests, timeout_s=timeout_s)
        except OSError as e:  # Docker is not installed or cannot be started
            raise SandboxUnavailable(f"the sandbox could not start ({type(e).__name__})") from e
        if result.exit_code >= DOCKER_FAILURE:
            raise SandboxUnavailable(f"Docker could not run the container (exit {result.exit_code})")
        return result.exit_code == 0 and not result.timed_out

    return run


def ensure_sandbox(runner: CodeRunner) -> None:
    """Raise ``SandboxUnavailable`` unless a known-good check passes, so a broken sandbox is never mistaken for failing items."""
    if not runner(*CANARY):
        raise SandboxUnavailable(
            "a known-good check failed in the sandbox: it is not working, so no item was judged"
        )


def _tampered() -> CheckResult:
    return CheckResult(
        check="reference_validation",
        status="failed",
        findings=[
            CheckFinding(
                check="reference_validation",
                severity="error",
                message=(
                    "the stored items do not match the hash recorded when the version was created: do not use it, "
                    "restore it from backup and report this"
                ),
            )
        ],
    )


def validate_one(
    backend: Backend, runner: CodeRunner, p: PendingValidation, *, ran_by: str, now: datetime | None = None
) -> bool:
    """Validate one pending version and file the report. False when it is no longer waiting (another worker was first)."""
    record = backend.get_dataset_record(*p)
    reports = backend.list_check_reports(*p)
    if record is None or not reports or not awaits_reference_validation(reports[-1]):
        return False
    held_out = backend.get_held_out_items(*p) or []
    try:
        result = check_reference_validation(merge(record, held_out), CheckConfig(runner=runner))
    except ValueError:  # merge(): the stored items changed or are incomplete
        result = _tampered()
    latest = reports[-1]
    report = latest.model_copy(
        update={
            "results": [result if r.check == "reference_validation" else r for r in latest.results],
            "ran_at": now or datetime.now(UTC),
            "ran_by": ran_by,
        }
    )
    filed: bool = backend.complete_validation(p.tenant_id, p.project_id, report)
    log.info(
        "dataset reference validation", tenant_id=p.tenant_id, project_id=p.project_id, dataset=p.dataset_id,
        version=p.version, status=result.status, errors=sum(f.severity == "error" for f in result.findings),
        filed=filed,
    )  # fmt: skip
    return filed


def validate_pending(backend: Backend, runner: CodeRunner, *, ran_by: str, limit: int = 20) -> int:
    """Validate up to ``limit`` waiting versions, oldest first; returns how many reports were filed.

    ``SandboxUnavailable`` propagates and ends the batch: the remaining versions would fail the same way, and none is recorded.
    """
    pending = backend.list_pending_validations(limit)
    if not pending:
        return 0
    ensure_sandbox(runner)
    return sum(validate_one(backend, runner, p, ran_by=ran_by) for p in pending)
