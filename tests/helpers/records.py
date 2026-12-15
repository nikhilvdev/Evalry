"""Small valid records shared by the storage backend tests."""

from datetime import UTC, datetime

from evalry.gates.hard import GateDecision
from evalry.schemas import GraderScore, RunRecord, SampleResult

NOW = datetime(2026, 11, 10, 12, 30, 45, 123456, tzinfo=UTC)


def run(run_id: str = "r1", composite: float = 0.30000000000000004) -> RunRecord:
    return RunRecord(
        run_id=run_id, suite_version="s1", started_at=NOW,
        results=[SampleResult(
            task_id="tâche-ü", task_hash="h", sample=0, generator_model="m", code="print('héllo')\n", composite=composite,
            scores=[GraderScore(grader="tests", grader_version="2", score=1 / 3, evidence="é")], cost_usd=1e-7, seed=0,
        )],
    )  # fmt: skip


def decision(decision_id: str = "d1", run_id: str = "r1") -> GateDecision:
    return GateDecision(
        decision_id=decision_id, gate="g", rule_hash="h", run_id=run_id, suite_version="s1", environment="production",
        outcome="pass", reasons=[], waived=[], pass_rate=1.0, samples=1, actor="ci", decided_at=NOW, signature="sig",
    )  # fmt: skip
