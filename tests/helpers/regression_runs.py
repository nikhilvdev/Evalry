"""Synthetic runs for the regression gate: N tasks times S samples, each task scoring the same in every sample."""

from datetime import UTC, datetime
from typing import Literal

from evalry.schemas import DatasetRef, GraderScore, RunRecord, SampleResult

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def make_run(
    run_id: str,
    scores: dict[str, float],
    *,
    samples: int = 5,
    suite: str = "s1",
    isolation: Literal["rpc", "inprocess"] | None = "rpc",
    grader: str = "tests",
    version: str = "2",
    dataset: DatasetRef | None = None,
    platform_graded: bool = True,
) -> RunRecord:
    results = [
        SampleResult(
            task_id=t,
            task_hash="h",
            sample=i,
            generator_model="m",
            code="c",
            composite=s,
            isolation=isolation,
            scores=[GraderScore(grader=grader, grader_version=version, score=s)],
        )
        for t, s in scores.items()
        for i in range(samples)
    ]
    return RunRecord(
        run_id=run_id,
        suite_version=suite,
        started_at=NOW,
        results=results,
        dataset=dataset,
        platform_graded=platform_graded,
    )


def tasks(n: int = 100, value: float = 1.0) -> dict[str, float]:
    return {f"t{i:03d}": value for i in range(n)}
