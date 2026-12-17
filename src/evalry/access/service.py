"""Request-level operations: what an API handler (or any caller acting for a user) is allowed to do.

Each function checks the caller's role before doing any work, runs the engine under the caller's tenant and project, and
stores results through ``ScopedStore`` so isolation and audit apply. The local CLI stays unscoped on purpose (plan §18: local
mode needs no platform); it does not go through here.
"""

from collections.abc import Callable
from datetime import datetime

from evalry.access import Action, Conflict, NotFound, PermissionDenied, Role, ScopedStore
from evalry.audit.chain import AuditLog
from evalry.gates.hard import Environment, GateDecision, GateException, HardGateRule, decide
from evalry.gates.regression import RegressionGateRule, Underpowered, decide_regression
from evalry.generation.base import Generator
from evalry.scheduler.suite import run_suite
from evalry.schemas import RunRecord, Task


def submit_suite(
    scope: ScopedStore,
    project_id: str,
    tasks: list[Task],
    make_generator: Callable[[Task, int], Generator],
    *,
    samples: int,
    suite_version: str,
    audit: AuditLog,
    budget_usd: float = float("inf"),
    workers: int = 1,
) -> RunRecord:
    """Run a suite for an author and store the immutable record. Refused before any container starts if the role is too low."""
    scope.require(project_id, Action.SUBMIT)
    record = run_suite(
        tasks, make_generator, samples=samples, suite_version=suite_version, budget_usd=budget_usd, workers=workers,
        project_id=project_id, tenant_id=scope.tenant_id, audit=audit, actor=scope.subject,
    )  # fmt: skip
    scope.put_run(project_id, record)
    return record


def _calibrated(
    scope: ScopedStore, project_id: str, grader: str, version: str, now: datetime | None
) -> frozenset[str]:
    """The judge versions that may gate. A rule on the judge needs its version among them, whatever kind of gate it is."""
    calibrated = scope.calibrated_judges(project_id, now)
    if grader == "judge" and version not in calibrated:
        raise PermissionDenied(
            f"Judge version {version!r} has no current passing calibration in project {project_id!r}, so it "
            "cannot gate. Record a passing calibration (POST /v1/projects/{project}/judge-calibrations) or gate on a "
            "deterministic grader."
        )
    return calibrated


def gate_run(
    scope: ScopedStore,
    project_id: str,
    run_id: str,
    rule: HardGateRule,
    *,
    environment: Environment,
    key: bytes | None,
    audit: AuditLog,
    exceptions: list[GateException] | None = None,
    now: datetime | None = None,
) -> GateDecision:
    """Gate a stored run. Needs the approver role, and every exception's named approver must hold it too.

    Once the tenant has registered any worker key, a held-out task counts as graded only if every one of its results carries a
    valid signature from a registered, unrevoked worker (checked now, so a revoked worker stops counting). A tenant with no
    keys has the record's own held-out list trusted, which production refuses for a gate that requires held-out tasks.
    """
    scope.require(project_id, Action.APPROVE)
    record = scope.get_run(project_id, run_id)
    unattested: frozenset[str] = frozenset()
    if rule.require_held_out:
        registry = scope.worker_registry()
        if registry.enforced:
            attested = registry.attested_held_out(record)
            unattested = frozenset(record.held_out) - frozenset(attested)
            record = record.model_copy(update={"held_out": attested})
        elif environment == "production":
            raise Conflict(
                "A production gate that requires held-out tasks needs worker attestation, and your tenant has no worker "
                "keys. A tenant admin registers each worker's public key (evalry worker-key-add, or PUT /v1/worker-keys/{worker_id})."
            )
    for e in exceptions or []:
        if not scope.holds_at_least(project_id, e.approver, Role.APPROVER):
            audit.append(
                scope.subject, "gate.exception.rejected", f"{project_id}/{rule.name}/{e.task_id}", source="service",
                tenant_id=scope.tenant_id, project_id=project_id, details={"named_approver": e.approver},
            )  # fmt: skip
            raise PermissionDenied(
                f"{e.approver!r} does not hold the approver role on project {project_id!r}, so they cannot approve "
                f"an exception for task {e.task_id!r}. Name an approver or ask a project admin to grant the role."
            )
    calibrated = _calibrated(scope, project_id, rule.grader, rule.grader_version, now)
    approved_hash = None
    if rule.dataset:
        approved_hash = scope.require_approved_dataset(
            project_id, rule.dataset.dataset_id, rule.dataset.version
        )
        if approved_hash != rule.dataset.content_hash:
            raise Conflict(
                f"Dataset {rule.dataset.dataset_id!r} version {rule.dataset.version!r} is approved with a different content "
                "hash than the rule pins. Check the pinned hash (GET .../datasets/{dataset}/versions/{version})."
            )
    expected_held_out = None
    if rule.require_held_out and rule.dataset:
        expected_held_out = scope.held_out_task_ids(
            project_id, rule.dataset.dataset_id, rule.dataset.version, rule.held_out_tags
        )
        if not expected_held_out:
            tagged = f" tagged {rule.held_out_tags}" if rule.held_out_tags else ""
            raise Conflict(
                f"Dataset {rule.dataset.dataset_id!r} version {rule.dataset.version!r} lists no gradable held-out task"
                f"{tagged}, so there is nothing to require. Use a version that has them, fix the tags, or drop "
                "require_held_out."
            )
        unknown = sorted(set(rule.held_out_samples_by_task) - set(expected_held_out))
        if unknown:
            raise Conflict(
                f"held_out_samples_by_task names {unknown}, which are not among the held-out tasks "
                f"this rule requires in dataset {rule.dataset.dataset_id!r} version {rule.dataset.version!r}. Fix the task ids."
            )
    decision = decide(
        record, rule, actor=scope.subject, environment=environment, project_id=project_id, tenant_id=scope.tenant_id,
        key=key, audit=audit, exceptions=exceptions, now=now, calibrated_judges=calibrated,
        approved_dataset_hash=approved_hash, expected_held_out=expected_held_out, unattested=unattested,
    )  # fmt: skip
    scope.put_decision(project_id, decision)
    return decision


def gate_regression(
    scope: ScopedStore,
    project_id: str,
    run_id: str,
    rule: RegressionGateRule,
    *,
    environment: Environment,
    key: bytes | None,
    audit: AuditLog,
    now: datetime | None = None,
) -> GateDecision:
    """Gate a stored run against the approved baseline the rule names. Needs the approver role.

    Refuses (nothing is recorded) when the runs are too small for a regression gate to decide, or when the baseline was
    approved in another environment: both are "cannot decide", not "decided". Slice warnings use the suite's tags and languages.
    """
    scope.require(project_id, Action.APPROVE)
    record = scope.get_run(project_id, run_id)
    baseline = scope.get_baseline(project_id, rule.baseline_id)
    if baseline.environment != environment:
        raise Conflict(
            f"Baseline {baseline.baseline_id!r} was approved in {baseline.environment}, so it cannot gate in {environment}. "
            f"Approve a baseline from a run in {environment}."
        )
    retired = scope.get_retirement(project_id, baseline.baseline_id)
    if retired:
        raise Conflict(
            f"Baseline {baseline.baseline_id!r} was retired on {retired.retired_at:%Y-%m-%d} by {retired.retired_by}: "
            f"{retired.reason} A retired baseline no longer gates. Approve a new baseline from a recent run and name it in the rule."
        )
    base_run = scope.get_run(project_id, baseline.run_id)
    calibrated = _calibrated(scope, project_id, rule.grader, rule.grader_version, now)
    try:  # slice warnings are a bonus: a suite that is not stored (an imported run) just means no slices
        suite = scope.get_suite(project_id, rule.suite_version)
    except NotFound:
        suite = []
    slices = {t.id: [f"language:{t.language}", *[f"tag:{x}" for x in t.tags]] for t in suite}
    try:
        decision = decide_regression(
            record, base_run, baseline, rule, actor=scope.subject, environment=environment, project_id=project_id,
            tenant_id=scope.tenant_id, key=key, audit=audit, now=now, slices=slices, calibrated_judges=calibrated,
        )  # fmt: skip
    except Underpowered as e:
        raise Conflict(
            f"{e} The run is not decided: nothing was recorded. Run the full tier, or do not gate on a regression."
        ) from e
    scope.put_decision(project_id, decision)
    return decision
