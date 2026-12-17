"""Regression gate (plan §6): block when the primary metric drops against an approved baseline, judged by a paired bootstrap.

The metric is the per-task mean of one grader's score, chosen by the rule (a judge only if it is calibrated). The gate fires
only when the whole confidence interval of the change lies below minus the threshold. It never decides on runs too small to
support that: it refuses (``Underpowered``) so a smoke run can neither pass nor fail a release silently. Slice regressions are
warnings; only the declared primary metric gates.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from typing import ClassVar

from pydantic import Field

from evalry.audit.chain import AuditLog
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import (
    Environment,
    GateDecision,
    RegressionDelta,
    _Frozen,
    finalize,
)
from evalry.schemas import OmitsWhenEmpty, RunRecord
from evalry.scoring.compare import min_samples, paired_bootstrap, regression_gate

MIN_SLICE_TASKS = 10  # a slice smaller than this gives an interval too wide to mean anything
SLICE_BOOTSTRAPS = 2_000


class Underpowered(ValueError):
    """The runs are too small for a regression gate to decide (fewer than 100 tasks or 5 samples per task)."""


class RegressionGateRule(_Frozen, OmitsWhenEmpty):
    """What a candidate run must not do relative to an approved baseline. Names the baseline, never "latest"."""

    name: str = Field(min_length=1)
    suite_version: str = Field(
        min_length=1, description="The approved, immutable suite version both runs are of."
    )
    baseline_id: str = Field(
        min_length=1, description="The approved baseline to compare with; never 'the latest run'."
    )
    grader: str = "tests"
    grader_version: str = Field(
        min_length=1, description="The primary metric is this grader version's score."
    )
    threshold: float = Field(
        gt=0, le=1, description="Block when the whole interval of the change is below minus this."
    )
    alpha: float = Field(
        default=0.05, gt=0, lt=0.5, description="The interval is the (1 - alpha) bootstrap interval."
    )
    seed: int = Field(
        default=0, description="Fixes the bootstrap, so the same two runs always give the same decision."
    )
    advisory: bool = Field(
        default=False,
        description="Report a regression, an underpowered run or an incomparable pair as warnings and never block. "
        "For runs too small to gate (smoke tier) or a metric not yet trusted to gate.",
    )
    OMIT_WHEN_EMPTY: ClassVar[tuple[str, ...]] = ("advisory",)  # keeps the rule_hash of existing rules


def grader_task_means(record: RunRecord, grader: str, version: str) -> dict[str, float]:
    """Mean of the grader's score per task over its samples. A sample without that grader's score counts as 0, as it does for
    a hard gate: a grader that did not run is not a pass."""
    by_task: dict[str, list[float]] = {}
    for r in record.results:
        score = next((s.score for s in r.scores if s.grader == grader and s.grader_version == version), 0.0)
        by_task.setdefault(r.task_id, []).append(score)
    return {t: sum(v) / len(v) for t, v in by_task.items()}


def _ran(record: RunRecord, grader: str, version: str) -> bool:
    return any(s.grader == grader and s.grader_version == version for r in record.results for s in r.scores)


def _structure(
    candidate: RunRecord, base: RunRecord, baseline: Baseline, rule: RegressionGateRule
) -> list[str]:
    """Reasons the two runs cannot be compared at all. Any of them blocks without computing an interval."""
    reasons: list[str] = []
    if candidate.suite_version != rule.suite_version:
        reasons.append(
            f"run is for suite {candidate.suite_version!r}, the gate requires approved suite {rule.suite_version!r}"
        )
    if baseline.suite_version != rule.suite_version:
        reasons.append(
            f"baseline {baseline.baseline_id!r} is for suite {baseline.suite_version!r}, not {rule.suite_version!r}"
        )
    if candidate.run_id == base.run_id:
        reasons.append("the run is the baseline itself, so it cannot be compared with it")
    if candidate.dataset != base.dataset:
        reasons.append("the run and the baseline declared different datasets, so they are not the same tasks")
    for label, rec in (("run", candidate), ("baseline", base)):
        weak = sorted({r.isolation or "unrecorded" for r in rec.results} - {"rpc"})
        if weak:
            reasons.append(f"regression gates require isolation 'rpc'; the {label} has {weak}")
        if not rec.results:
            reasons.append(f"the {label} has no results")
        elif not _ran(rec, rule.grader, rule.grader_version):
            reasons.append(
                f"the {label} has no results from grader {rule.grader!r} version {rule.grader_version!r}"
            )
    cand_ids = {r.task_id for r in candidate.results}
    base_ids = {r.task_id for r in base.results}
    if cand_ids != base_ids:
        only_run, only_base = sorted(cand_ids - base_ids), sorted(base_ids - cand_ids)
        reasons.append(
            f"the run and the baseline cover different tasks (only in the run: {only_run[:5]}, only in the baseline: "
            f"{only_base[:5]}); a regression compares the same tasks"
        )
    return reasons


def _slice_warnings(
    base: dict[str, float], cand: dict[str, float], slices: dict[str, list[str]], rule: RegressionGateRule
) -> list[str]:
    labels = sorted({label for ls in slices.values() for label in ls})
    warnings: list[str] = []
    for label in labels:
        ids = [t for t, ls in slices.items() if label in ls and t in base and t in cand]
        if len(ids) < MIN_SLICE_TASKS:
            continue
        d = paired_bootstrap(
            {t: base[t] for t in ids}, {t: cand[t] for t in ids},
            n_boot=SLICE_BOOTSTRAPS, alpha=rule.alpha, seed=rule.seed,
        )  # fmt: skip
        if d.hi < -rule.threshold:
            warnings.append(
                f"slice {label} ({len(ids)} tasks) regressed by {d.mean:+.3f} (interval {d.lo:+.3f} to {d.hi:+.3f}); "
                "a slice only warns, the gate is on the primary metric"
            )
    return warnings


def decide_regression(
    candidate: RunRecord,
    base_run: RunRecord,
    baseline: Baseline,
    rule: RegressionGateRule,
    *,
    actor: str,
    environment: Environment,
    project_id: str,
    tenant_id: str | None,
    key: bytes | None,
    audit: AuditLog,
    now: datetime | None = None,
    slices: dict[str, list[str]] | None = None,
    calibrated_judges: frozenset[str] = frozenset(),
    retirement: Retirement | None = None,
) -> GateDecision:
    """Evaluate the candidate against the baseline run, sign the decision and record it in the audit log.

    Raises ``Underpowered`` when the runs are too small to decide, and ``ValueError`` when the caller handed over the wrong
    baseline, an uncalibrated judge, an unsigned production decision, or a baseline approved in another environment.
    """
    if rule.grader == "judge" and rule.grader_version not in calibrated_judges:
        raise ValueError(
            f"Judge version {rule.grader_version!r} has no current passing calibration, so it cannot gate. "
            "Calibrate it (evalry judge-calibrate) and record the result, or gate on a deterministic grader."
        )
    if (baseline.baseline_id, baseline.run_id) != (rule.baseline_id, base_run.run_id):
        raise ValueError(
            "The baseline passed in is not the one the rule names, or its run is not the one it approved."
        )
    if retirement is not None:
        raise ValueError(
            f"Baseline {baseline.baseline_id!r} was retired on {retirement.retired_at:%Y-%m-%d}, so it can no longer gate. "
            "Approve a new baseline from a recent run."
        )
    if baseline.environment != environment:
        raise ValueError(
            f"Baseline {baseline.baseline_id!r} was approved in {baseline.environment}, so it cannot gate in {environment}. "
            f"Approve a baseline from a run in {environment}."
        )
    if environment == "production" and not key:
        raise ValueError("Production gate decisions must be signed. Set a signing key (EVALRY_GATE_KEY).")
    now = now or datetime.now(UTC)

    reasons = _structure(candidate, base_run, baseline, rule)
    delta: RegressionDelta | None = None
    warnings: list[str] = []
    if not reasons:
        base_means = grader_task_means(base_run, rule.grader, rule.grader_version)
        cand_means = grader_task_means(candidate, rule.grader, rule.grader_version)
        samples = min(min_samples(candidate), min_samples(base_run))
        stat = paired_bootstrap(base_means, cand_means, alpha=rule.alpha, seed=rule.seed)
        try:
            blocked = regression_gate(stat, rule.threshold, n_tasks=len(base_means), min_samples=samples)
        except ValueError as e:
            if not rule.advisory:
                raise Underpowered(str(e)) from e
            blocked = stat.hi < -rule.threshold  # advisory still reports it, just without the size floor
            warnings.append(f"underpowered, so only a signal: {e}")
        delta = RegressionDelta(
            mean=stat.mean,
            lo=stat.lo,
            hi=stat.hi,
            alpha=rule.alpha,
            n_tasks=len(base_means),
            min_samples=samples,
        )
        if blocked:
            reasons.append(
                f"{rule.grader} {rule.grader_version} dropped by {stat.mean:+.3f} against baseline {baseline.baseline_id!r}: the "
                f"{100 * (1 - rule.alpha):g}% interval {stat.lo:+.3f} to {stat.hi:+.3f} lies entirely below "
                f"-{rule.threshold:g}"
            )
        warnings += _slice_warnings(base_means, cand_means, slices or {}, rule)

    if rule.advisory:  # never blocks: what would have blocked is reported as a warning
        warnings = [f"advisory, would block: {r}" for r in reasons] + warnings
        reasons = []

    decision = GateDecision(
        decision_id=uuid.uuid4().hex,
        gate=rule.name,
        rule_hash=hashlib.sha256(rule.model_dump_json().encode()).hexdigest(),
        run_id=candidate.run_id,
        suite_version=candidate.suite_version,
        environment=environment,
        outcome="block" if reasons else "pass",
        reasons=reasons,
        waived=[],
        pass_rate=None,
        samples=len(candidate.results),
        actor=actor,
        decided_at=now,
        dataset=candidate.dataset,
        baseline_id=baseline.baseline_id,
        delta=delta,
        warnings=warnings,
        advisory=rule.advisory,
    )
    return finalize(
        decision, key=key, audit=audit, environment=environment, project_id=project_id, tenant_id=tenant_id
    )
