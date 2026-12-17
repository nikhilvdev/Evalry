"""Hard gate (plan §6, §17): block a release when deterministic correctness falls below a floor.

Only deterministic graders gate in phase 2. A decision is immutable, signed, and written to the audit log; only the
production environment records it as official, every other environment records a rehearsal. shortcut: HMAC with a shared
key stands in for asymmetric signatures; key custody and an asymmetric scheme are a security-team decision.
"""

import hashlib
import hmac
import json
import os
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from evalry.audit.chain import AuditLog
from evalry.gates.keys import first_match
from evalry.schemas import DatasetRef, OmitsWhenEmpty, RunRecord

Environment = Literal["dev", "staging", "production"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class HardGateRule(_Frozen, OmitsWhenEmpty):
    """What a run must satisfy. Names an approved suite version, never "latest"."""

    name: str = Field(min_length=1)
    suite_version: str = Field(
        min_length=1, description="The approved, immutable suite version this gate applies to."
    )
    grader: str = "tests"
    grader_version: str = Field(
        min_length=1, description="Results from any other grader version do not count."
    )
    floor: float = Field(
        default=1.0, ge=0, le=1, description="A sample passes when its grader score is at least this."
    )
    min_pass_rate: float = Field(default=1.0, ge=0, le=1)
    required_tasks: list[str] = []
    dataset: DatasetRef | None = Field(
        default=None,
        description="Pins an approved dataset version and its hash. The run must have declared exactly this dataset, and the "
        "registry must still hold it approved with this hash; otherwise the gate blocks or refuses.",
    )
    require_held_out: bool = Field(
        default=False,
        description="The run must have graded every gradable held-out task of the pinned dataset version (needs `dataset`). "
        "Their results count in the pass rate like any other.",
    )
    min_held_out_samples: int | None = Field(
        default=None,
        ge=1,
        description="Each required held-out task needs at least this many distinct samples in the run (needs "
        "`require_held_out`). Unset means one result is enough.",
    )
    held_out_samples_by_task: dict[str, Annotated[int, Field(ge=1)]] = Field(
        default={},
        description="Per-task minimums that replace `min_held_out_samples` for the held-out task ids named here (needs "
        "`require_held_out`). Every id must be a held-out task of the pinned version; the gate refuses a rule naming another.",
    )
    held_out_tags: list[str] = Field(
        default=[],
        description="Require only the held-out tasks carrying at least one of these tags (needs `require_held_out`); empty "
        "requires them all. Other held-out tasks may still be in the run and count in the pass rate. A tag no task carries "
        "is refused, not treated as requiring nothing.",
    )
    OMIT_WHEN_EMPTY: ClassVar[tuple[str, ...]] = (
        "dataset", "require_held_out", "min_held_out_samples", "held_out_samples_by_task", "held_out_tags",
    )  # fmt: skip

    @model_validator(mode="after")
    def _held_out_needs_a_dataset(self) -> "HardGateRule":
        if self.require_held_out and self.dataset is None:
            raise ValueError(
                "require_held_out needs `dataset`: say which approved dataset version's held-out tasks to require."
            )
        narrows = self.min_held_out_samples is not None or self.held_out_samples_by_task or self.held_out_tags
        if narrows and not self.require_held_out:
            raise ValueError(
                "min_held_out_samples, held_out_samples_by_task and held_out_tags need require_held_out: they say which "
                "held-out tasks are required and how often each is graded."
            )
        return self


class GateException(_Frozen):
    """Waives one task's failures. Needs a named approver and an expiry, and is logged when applied."""

    task_id: str = Field(min_length=1)
    approver: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    expires_at: datetime


class RegressionDelta(_Frozen):
    """What a regression gate measured: the change in the primary metric versus the baseline, with its interval (plan §6)."""

    mean: float
    lo: float
    hi: float
    alpha: float = Field(description="The interval is the (1 - alpha) bootstrap interval over tasks.")
    n_tasks: int
    min_samples: int = Field(description="The fewest samples any task had in either run.")


class GateDecision(_Frozen, OmitsWhenEmpty):
    decision_id: str
    gate: str
    rule_hash: str
    run_id: str
    suite_version: str
    environment: Environment
    outcome: Literal["pass", "block"]
    reasons: list[str]
    waived: list[GateException]
    pass_rate: float | None
    samples: int
    actor: str
    decided_at: datetime
    dataset: DatasetRef | None = None
    held_out_graded: int | None = Field(
        default=None,
        description="How many held-out tasks the run was required to cover, and did. Set only by a rule that requires it.",
    )
    baseline_id: str | None = Field(
        default=None, description="The approved baseline a regression gate compared with."
    )
    delta: RegressionDelta | None = None
    warnings: list[str] = Field(
        default=[],
        description="Findings that do not change the outcome, such as a regression within one slice.",
    )
    advisory: bool = Field(
        default=False,
        description="Set by an advisory regression gate: it reports a drop as a warning and never blocks, so a pass is not a gated pass.",
    )
    signature: str = ""
    OMIT_WHEN_EMPTY: ClassVar[tuple[str, ...]] = (
        "dataset",
        "held_out_graded",
        "baseline_id",
        "delta",
        "warnings",
        "advisory",
    )


def _canonical(decision: GateDecision) -> bytes:
    body = decision.model_dump(mode="json", exclude={"signature"})
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(decision: GateDecision, key: bytes) -> GateDecision:
    return decision.model_copy(
        update={"signature": hmac.new(key, _canonical(decision), hashlib.sha256).hexdigest()}
    )


def verify(decision: GateDecision, key: bytes) -> bool:
    expected = hmac.new(key, _canonical(decision), hashlib.sha256).hexdigest()
    return hmac.compare_digest(decision.signature, expected)


def signed_by(decision: GateDecision, keys: Sequence[bytes]) -> int | None:
    """Which of ``keys`` (current first, then retired) signed the decision, or None if none did or it is unsigned."""
    return first_match(keys, lambda k: bool(decision.signature) and verify(decision, k))


def finalize(
    decision: GateDecision,
    *,
    key: bytes | None,
    audit: AuditLog,
    environment: Environment,
    project_id: str,
    tenant_id: str | None,
) -> GateDecision:
    """Sign a decision (when there is a key) and write it to the audit log. Every kind of gate decision ends here, so they
    are signed and audited the same way: only production records an official decision, anything else a rehearsal."""
    if key:
        decision = sign(decision, key)
    audit.append(
        decision.actor,
        "gate.decided" if environment == "production" else "gate.rehearsed",
        f"{project_id}/{decision.gate}",
        source="gate",
        tenant_id=tenant_id,
        project_id=project_id,
        details={
            "decision_id": decision.decision_id,
            "run_id": decision.run_id,
            "outcome": decision.outcome,
            "environment": environment,
            "signed": str(bool(key)).lower(),
        },
    )
    return decision


def decide(
    record: RunRecord,
    rule: HardGateRule,
    *,
    actor: str,
    environment: Environment,
    project_id: str,
    key: bytes | None,
    tenant_id: str | None = None,
    audit: AuditLog,
    exceptions: list[GateException] | None = None,
    now: datetime | None = None,
    calibrated_judges: frozenset[str] = frozenset(),
    approved_dataset_hash: str | None = None,
    expected_held_out: list[str] | None = None,
    unattested: frozenset[str] = frozenset(),
) -> GateDecision:
    """Evaluate the run against the rule, sign the decision, and record it in the audit log.

    ``unattested`` names held-out tasks the run has results for but no valid worker signature, so the message can say that
    instead of "not graded". The caller has already left them out of ``record.held_out``.

    A rule on the judge needs that judge version in ``calibrated_judges`` (a current, passing calibration record; plan §6):
    an uncalibrated judge can never gate, whoever calls this. A rule that pins a dataset needs ``approved_dataset_hash``, the
    hash the registry holds for that version while it is approved, and it must equal the pin: the caller looks it up, this
    function cannot, so a missing or different value is refused rather than assumed. A rule that requires held-out coverage
    likewise needs ``expected_held_out``, the held-out task ids the registry lists for that version, and blocks a run that did
    not grade every one of them.
    """
    if rule.grader == "judge" and rule.grader_version not in calibrated_judges:
        raise ValueError(
            f"Judge version {rule.grader_version!r} has no current passing calibration, so it cannot gate. "
            "Calibrate it (evalry judge-calibrate) and record the result, or gate on a deterministic grader."
        )
    if rule.dataset and approved_dataset_hash != rule.dataset.content_hash:
        raise ValueError(
            f"Dataset {rule.dataset.dataset_id!r} version {rule.dataset.version!r} is not approved with the hash this rule "
            "pins (it is not approved, was never looked up, or changed). Approve it and pin its current content hash."
        )
    if rule.require_held_out and not expected_held_out:
        raise ValueError(
            "This rule requires held-out coverage, but the dataset version lists no gradable held-out task to require. "
            "Use a version that has them, or drop require_held_out."
        )
    unknown = sorted(set(rule.held_out_samples_by_task) - set(expected_held_out or []))
    if unknown:
        raise ValueError(
            f"held_out_samples_by_task names {unknown}, which are not among the held-out tasks this rule requires. "
            "Fix the task ids: a minimum on a task that is not required would silently do nothing."
        )
    if exceptions and os.environ.get("EVALRY_ALLOW_GATE_EXCEPTIONS") != "1":
        raise ValueError(
            "Gate exceptions are disabled: the bypass policy is 'no bypass'. Fix the failing task or change the suite through "
            "review. A deliberate, recorded policy change is needed to set EVALRY_ALLOW_GATE_EXCEPTIONS=1."
        )
    if environment == "production" and not key:
        raise ValueError("Production gate decisions must be signed. Set a signing key (EVALRY_GATE_KEY).")
    now = now or datetime.now(UTC)
    reasons: list[str] = []
    waived: list[GateException] = []
    pass_rate: float | None = None

    if rule.dataset and record.dataset != rule.dataset:
        got = f"{record.dataset.dataset_id}@{record.dataset.version}" if record.dataset else "no dataset"
        reasons.append(
            f"run declared {got}, the gate requires approved dataset "
            f"{rule.dataset.dataset_id}@{rule.dataset.version} with the pinned hash"
        )
    if rule.require_held_out and expected_held_out:
        graded = set(record.held_out) & {r.task_id for r in record.results}
        missing = sorted(set(expected_held_out) - graded)
        unsigned = [t for t in missing if t in unattested]
        absent = [t for t in missing if t not in unattested]
        if absent:
            reasons.append(f"held-out tasks required by the gate were not graded in this run: {absent}")
        if unsigned:
            reasons.append(
                f"held-out tasks required by the gate have results without a valid worker signature, so they do not count: "
                f"{unsigned}. The worker had no key, its signature does not match, or its key is not registered or was "
                "revoked. Check EVALRY_WORKER_ID and EVALRY_WORKER_KEY_FILE on the worker, and that a tenant admin registered "
                "its public key (GET /v1/worker-keys)."
            )
        # Distinct sample numbers, so one result repeated in a record cannot stand in for several samples.
        seen = {(r.task_id, r.sample) for r in record.results}
        thin = {}
        for t in sorted(graded):
            needed = rule.held_out_samples_by_task.get(t, rule.min_held_out_samples or 1)
            graded_n = sum(1 for x, _ in seen if x == t)
            if t in expected_held_out and graded_n < needed:
                thin[t] = f"{graded_n}/{needed}"
        if thin:
            reasons.append(
                f"held-out tasks graded fewer times than the gate requires (graded/required): {thin}"
            )
    if record.suite_version != rule.suite_version:
        reasons.append(
            f"run is for suite {record.suite_version!r}, the gate requires approved suite {rule.suite_version!r}"
        )
    elif not record.results:
        reasons.append("run has no results")
    else:
        weak = sorted({r.isolation or "unrecorded" for r in record.results} - {"rpc"})
        if weak:
            reasons.append(f"hard gates require isolation 'rpc'; found {weak}")
        missing = sorted(set(rule.required_tasks) - {r.task_id for r in record.results})
        if missing:
            reasons.append(f"required tasks missing from the run: {missing}")

        valid = {e.task_id: e for e in (exceptions or []) if e.expires_at > now}
        passed = counted = 0
        failing_tasks: set[str] = set()
        for r in record.results:
            score = next(
                (s for s in r.scores if s.grader == rule.grader and s.grader_version == rule.grader_version),
                None,
            )
            ok = score is not None and score.score >= rule.floor
            if not ok and r.task_id in valid:
                if valid[r.task_id] not in waived:
                    waived.append(valid[r.task_id])
                continue
            counted += 1
            passed += ok
            if not ok:
                failing_tasks.add(r.task_id)
        pass_rate = passed / counted if counted else None
        if pass_rate is None:
            reasons.append("every sample was waived by exceptions; nothing was actually gated")
        elif pass_rate < rule.min_pass_rate:
            reasons.append(
                f"pass rate {pass_rate:.3f} is below {rule.min_pass_rate:.3f}; failing tasks: {sorted(failing_tasks)}"
            )

    decision = GateDecision(
        decision_id=uuid.uuid4().hex,
        gate=rule.name,
        rule_hash=hashlib.sha256(rule.model_dump_json().encode()).hexdigest(),
        run_id=record.run_id,
        suite_version=record.suite_version,
        environment=environment,
        outcome="block" if reasons else "pass",
        reasons=reasons,
        waived=waived,
        pass_rate=pass_rate,
        samples=len(record.results),
        actor=actor,
        decided_at=now,
        dataset=rule.dataset,
        held_out_graded=len(expected_held_out or []) if rule.require_held_out else None,
    )
    decision = finalize(
        decision, key=key, audit=audit, environment=environment, project_id=project_id, tenant_id=tenant_id
    )
    for e in waived:
        audit.append(
            e.approver,
            "gate.exception.applied",
            f"{project_id}/{rule.name}/{e.task_id}",
            source="gate",
            tenant_id=tenant_id,
            project_id=project_id,
            details={
                "decision_id": decision.decision_id,
                "expires_at": e.expires_at.isoformat(),
                "reason": e.reason[:200],
            },
        )
    return decision
