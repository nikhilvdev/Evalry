"""Eval health (plan §6, §11, §14): can this project's scores be trusted enough to block a release on?

Everything here is derived from records the platform already keeps (runs, suites, gate decisions, calibrations, disputes), so
the report is reproducible and needs no new instrumentation. It reports measured facts plus ``issues``: the open eval-health
problems, each with a severity. Thresholds are this module's choice and are named constants, to tune with the eval owner.
Not measured yet: time to result (runs do not record a finish time), drift on a stability set (no such set is defined yet),
and production-versus-offline comparison.
"""

import hashlib
import html
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from evalry.evalops.disputes import Dispute, Resolution
from evalry.evalops.monitoring import MonitorReport
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import GateDecision
from evalry.judge.calibration import AGREEMENT_TARGET, MAX_AGE, CalibrationRecord, passing_versions
from evalry.schemas import RunRecord, Task

SATURATED_MEAN = 0.95  # a task every sample solves tells you nothing about a change
SATURATED_SUITE_SHARE = 0.8  # a suite is saturated when this share of its tasks is
FLAKY_CRITICAL = 0.05
THIN_TAG = 3  # fewer tasks than this under a tag is a coverage gap
REGRESSION_GATE_TASKS = 100  # plan §6: regression gates need at least 100 tasks
AGREEMENT_DROP = 0.05
STALE_AFTER = MAX_AGE * 2 // 3  # warn well before a calibration stops counting
BASELINE_STALE_AFTER = timedelta(
    days=60
)  # a baseline this old no longer says what "no regression" means for today's code
VALIDATION_WAIT = timedelta(
    days=1
)  # a version waiting longer for its sandbox check means no worker is running it
RECENT_DECISIONS = 5
TREND_RUNS = 20  # the trend window: the latest suite's most recent runs
TREND_MIN_POINTS = 4  # fewer values than this and a metric has no trend, only points
TREND_WEEKS = 8
FLAKY_RISE = 0.02  # flakiness up by 2 points between the older and the newer half of the window
SATURATION_RISE = 0.10  # saturation up by 10 points
COST_RISE = 0.5  # cost per solved task up by half


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Issue(_Strict):
    severity: Literal["critical", "warning", "info"]
    area: str
    message: str


class RunCost(_Strict):
    run_id: str
    started_at: datetime
    samples: int
    cost_usd: float
    solved: int
    cost_per_solved_usd: float | None


class Flakiness(_Strict):
    solutions_regraded: int
    flaky: int
    rate: float | None


class Saturation(_Strict):
    suite_version: str | None
    tasks: int
    saturated_share: float | None
    never_solved: list[str]


class Coverage(_Strict):
    suite_version: str | None
    tasks: int
    by_language: dict[str, int]
    by_tier: dict[int, int]
    by_tag: dict[str, int]
    thin_tags: list[str]
    regression_gate_ready: bool


class JudgeHealth(_Strict):
    judge_version: str
    agreement_within_one: float
    passed: bool
    age_days: int
    current: bool
    agreement_change: float | None


class GateHealth(_Strict):
    decisions: int
    blocked: int
    disputes_open: int
    disputes_resolved: int
    overturned: int
    confirmed_real_rate: float | None  # share of blocks not overturned by a dispute (KPI target 80%+)


class BaselineHealth(_Strict):
    baseline_id: str
    run_id: str
    suite_version: str
    environment: str
    approved_by: str
    age_days: int
    for_latest_suite: bool
    retired: bool = False


class BaselinesHealth(_Strict):
    total: int = 0
    for_latest_suite: int = Field(default=0, description="In use (not retired) and for the latest suite.")
    retired: int = 0
    items: list[BaselineHealth] = []


class RegressionDecisionHealth(_Strict):
    decision_id: str
    run_id: str
    baseline_id: str
    outcome: Literal["pass", "block"]
    decided_at: datetime
    mean: float | None
    lo: float | None
    hi: float | None
    n_tasks: int | None
    warnings: int
    advisory: bool = False  # an advisory gate never blocks, so its "pass" is not a gated pass


class RegressionHealth(_Strict):
    decisions: int = 0
    blocked: int = 0
    advisory: int = 0  # decisions that could not block; they are in `decisions` but never in `blocked`
    recent: list[RegressionDecisionHealth] = []


class DatasetFacts(NamedTuple):
    """What the access layer reads for one dataset version; ``compute`` turns it into a health row and issues."""

    dataset_id: str
    version: str
    state: Literal["draft", "review", "approved", "deprecated"]
    since: datetime  # when it entered that state
    waiting_validation: bool  # the sandbox reference check has not run yet
    blockers: list[str]  # names of the checks that stop it being approved
    held_out_gradable: int


class DatasetVersionHealth(_Strict):
    dataset_id: str
    version: str
    state: str
    age_days: int
    waiting_validation: bool
    blockers: list[str]


class DatasetsHealth(_Strict):
    versions: int = 0
    approved: int = 0
    in_review: int = 0
    draft: int = 0
    deprecated: int = 0
    waiting_validation: int = 0
    items: list[DatasetVersionHealth] = []


class HeldOutHealth(_Strict):
    dataset: str | None = Field(
        default=None, description="The dataset the latest run declared, as id@version."
    )
    gradable: int = 0
    graded_in_latest_run: int = 0
    gates_requiring: int = Field(
        default=0, description="Decisions made by a gate that required held-out coverage."
    )


class RunTrendPoint(_Strict):
    """One run in the trend window. Each value is about this run alone (flakiness compares it with the runs before it)."""

    run_id: str
    started_at: datetime
    samples: int
    solved_share: float
    saturated_share: float | None
    never_solved: int
    flaky_rate: float | None = Field(
        description="Of this run's solutions graded in an earlier run, the share that has scored differently in any run so far."
    )
    regraded: int
    cost_per_solved_usd: float | None


class WeekPoint(_Strict):
    week_start: date
    decisions: int
    blocked: int


class TrendSignal(_Strict):
    """Whether a metric is moving: the mean of the newer half of the window against the older half."""

    metric: Literal["flaky_rate", "saturated_share", "solved_share", "cost_per_solved_usd"]
    earlier: float | None
    recent: float | None
    change: float | None = Field(description="recent minus earlier (a fraction of earlier for cost).")
    direction: Literal["rising", "falling", "steady", "unknown"]


class TrendsHealth(_Strict):
    suite_version: str | None = None
    points: list[RunTrendPoint] = []
    signals: list[TrendSignal] = []
    weeks: list[WeekPoint] = []


class EvalHealth(_Strict):
    generated_at: datetime
    runs: int
    flakiness: Flakiness
    saturation: Saturation
    coverage: Coverage
    judges: list[JudgeHealth]
    gates: GateHealth
    cost: list[RunCost]
    total_cost_usd: float
    issues: list[Issue]
    baselines: BaselinesHealth = Field(default_factory=BaselinesHealth)
    regression: RegressionHealth = Field(default_factory=RegressionHealth)
    datasets: DatasetsHealth = Field(default_factory=DatasetsHealth)
    held_out: HeldOutHealth = Field(default_factory=HeldOutHealth)
    trends: TrendsHealth = Field(default_factory=TrendsHealth)


def _flakiness(runs: list[RunRecord]) -> Flakiness:
    """Same task, same code, different score across runs: the grader (or its environment) is not deterministic."""
    seen: dict[tuple[str, str], list[float]] = defaultdict(list)
    for r in runs:
        for s in r.results:
            ident = s.code_digest or hashlib.sha256(s.code.encode()).hexdigest()
            seen[(s.task_hash, ident)].append(s.composite)
    regraded = [v for v in seen.values() if len(v) > 1]
    flaky = sum(len(set(v)) > 1 for v in regraded)
    return Flakiness(
        solutions_regraded=len(regraded), flaky=flaky, rate=flaky / len(regraded) if regraded else None
    )


def _saturation(run: RunRecord | None) -> Saturation:
    if run is None:
        return Saturation(suite_version=None, tasks=0, saturated_share=None, never_solved=[])
    by_task: dict[str, list[float]] = defaultdict(list)
    for s in run.results:
        by_task[s.task_id].append(s.composite)
    means = {t: fmean(v) for t, v in by_task.items()}
    return Saturation(
        suite_version=run.suite_version, tasks=len(means),
        saturated_share=sum(m >= SATURATED_MEAN for m in means.values()) / len(means) if means else None,
        never_solved=sorted(t for t, v in by_task.items() if max(v) == 0),
    )  # fmt: skip


def _coverage(version: str | None, tasks: list[Task] | None) -> Coverage:
    tasks = tasks or []
    tags: dict[str, int] = defaultdict(int)
    for t in tasks:
        for tag in t.tags:
            tags[tag] += 1
    return Coverage(
        suite_version=version, tasks=len(tasks),
        by_language=dict(sorted(_count(t.language for t in tasks).items())),
        by_tier=dict(sorted(_count(t.tier for t in tasks).items())),
        by_tag=dict(sorted(tags.items())), thin_tags=sorted(g for g, n in tags.items() if n < THIN_TAG),
        regression_gate_ready=len(tasks) >= REGRESSION_GATE_TASKS,
    )  # fmt: skip


def _count[K](values: Iterable[K]) -> dict[K, int]:
    out: dict[K, int] = defaultdict(int)
    for v in values:
        out[v] += 1
    return out


def _baselines(
    baselines: list[Baseline],
    latest: RunRecord | None,
    cov: Coverage,
    now: datetime,
    retirements: dict[str, Retirement],
) -> tuple[BaselinesHealth, list[Issue]]:
    suite = latest.suite_version if latest else None
    rows = [
        BaselineHealth(
            baseline_id=b.baseline_id, run_id=b.run_id, suite_version=b.suite_version, environment=b.environment,
            approved_by=b.approved_by, age_days=(now - b.approved_at).days, for_latest_suite=b.suite_version == suite,
            retired=b.baseline_id in retirements,
        )
        for b in sorted(baselines, key=lambda b: b.approved_at, reverse=True)
    ]  # fmt: skip
    mine = [r for r in rows if r.for_latest_suite and not r.retired]  # only a baseline in use can back a gate
    gone = [r for r in rows if r.for_latest_suite and r.retired]
    issues: list[Issue] = []
    if latest and not mine and gone:
        issues.append(Issue(
            severity="warning" if cov.regression_gate_ready else "info", area="baselines",
            message=f"Every baseline for suite {suite!r} is retired ({len(gone)}), so a regression gate cannot run against it. "
            "Approve a new baseline (PUT /baselines/{id}) from a recent full-tier run.",
        ))  # fmt: skip
    elif latest and not mine:
        issues.append(Issue(
            severity="warning" if cov.regression_gate_ready else "info", area="baselines",
            message=f"Suite {suite!r} has no approved baseline, so a regression gate cannot run against it. Approve a run of it "
            "as a baseline (PUT /baselines/{id}) from a full-tier run in the environment that gates."
            + ("" if cov.regression_gate_ready else f" (It also needs {REGRESSION_GATE_TASKS} tasks.)"),
        ))  # fmt: skip
    elif mine and timedelta(days=mine[0].age_days) > BASELINE_STALE_AFTER:
        issues.append(Issue(
            severity="warning", area="baselines",
            message=f"The newest baseline for {suite!r} ({mine[0].baseline_id}) is {mine[0].age_days} days old. A regression "
            "gate compares with it, so re-approve a recent run if the product has changed since.",
        ))  # fmt: skip
    return BaselinesHealth(
        total=len(rows), for_latest_suite=len(mine), retired=sum(r.retired for r in rows), items=rows
    ), issues


def _regression(decisions: list[GateDecision]) -> tuple[RegressionHealth, list[Issue]]:
    regs = sorted(
        (d for d in decisions if d.baseline_id is not None), key=lambda d: d.decided_at, reverse=True
    )
    recent = [
        RegressionDecisionHealth(
            decision_id=d.decision_id, run_id=d.run_id, baseline_id=d.baseline_id or "", outcome=d.outcome,
            decided_at=d.decided_at, mean=d.delta.mean if d.delta else None, lo=d.delta.lo if d.delta else None,
            hi=d.delta.hi if d.delta else None, n_tasks=d.delta.n_tasks if d.delta else None, warnings=len(d.warnings),
            advisory=d.advisory,
        )
        for d in regs[:RECENT_DECISIONS]
    ]  # fmt: skip
    issues: list[Issue] = []
    if regs and regs[0].outcome == "block":
        issues.append(Issue(
            severity="warning", area="regression",
            message=f"The latest regression gate blocked run {regs[0].run_id[:12]} against baseline {regs[0].baseline_id}: "
            f"{regs[0].reasons[0] if regs[0].reasons else 'no reason recorded'}",
        ))  # fmt: skip
    if regs and regs[0].warnings:
        latest = regs[0]
        would_block = latest.advisory and latest.warnings[0].startswith("advisory, would block")
        issues.append(Issue(
            severity="warning" if would_block else "info", area="regression",
            message=(
                f"The latest regression gate decision is advisory (it never blocks) and carries {len(latest.warnings)} "
                f"warnings: {latest.warnings[0]}"
                if latest.advisory
                else f"The latest regression gate decision carries {len(latest.warnings)} slice warnings: {latest.warnings[0]}"
            ),
        ))  # fmt: skip
    return RegressionHealth(
        decisions=len(regs), blocked=sum(d.outcome == "block" for d in regs),
        advisory=sum(d.advisory for d in regs), recent=recent,
    ), issues  # fmt: skip


def _datasets(facts: list[DatasetFacts], now: datetime) -> tuple[DatasetsHealth, list[Issue]]:
    counts = _count(f.state for f in facts)
    rows = [
        DatasetVersionHealth(
            dataset_id=f.dataset_id, version=f.version, state=f.state, age_days=(now - f.since).days,
            waiting_validation=f.waiting_validation, blockers=f.blockers,
        )
        for f in sorted(facts, key=lambda f: f.since, reverse=True)
    ]  # fmt: skip
    issues: list[Issue] = []
    stuck = [f for f in facts if f.waiting_validation and now - f.since > VALIDATION_WAIT]
    if stuck:
        names = ", ".join(f"{f.dataset_id}@{f.version}" for f in stuck[:5])
        issues.append(Issue(
            severity="warning", area="datasets",
            message=f"{len(stuck)} dataset versions have waited over a day for reference validation ({names}). Is "
            "`evalry dataset-validate` running on a node with Docker?",
        ))  # fmt: skip
    blocked = [f for f in facts if f.state in ("draft", "review") and f.blockers and not f.waiting_validation]
    if blocked:
        names = ", ".join(f"{f.dataset_id}@{f.version} ({', '.join(f.blockers[:2])})" for f in blocked[:4])
        issues.append(Issue(
            severity="info", area="datasets",
            message=f"{len(blocked)} dataset versions cannot be approved yet: {names}.",
        ))  # fmt: skip
    if facts and not counts["approved"]:
        issues.append(Issue(
            severity="info", area="datasets",
            message="No dataset version is approved, so no gate can pin a dataset yet. Review and approve one.",
        ))  # fmt: skip
    return DatasetsHealth(
        versions=len(facts), approved=counts["approved"], in_review=counts["review"], draft=counts["draft"],
        deprecated=counts["deprecated"], waiting_validation=sum(f.waiting_validation for f in facts), items=rows,
    ), issues  # fmt: skip


def _held_out(
    latest: RunRecord | None, facts: list[DatasetFacts], decisions: list[GateDecision]
) -> tuple[HeldOutHealth, list[Issue]]:
    requiring = sum(d.held_out_graded is not None for d in decisions)
    ref = latest.dataset if latest else None
    if latest is None or ref is None:
        return HeldOutHealth(gates_requiring=requiring), []
    mine = next((f for f in facts if (f.dataset_id, f.version) == (ref.dataset_id, ref.version)), None)
    gradable, graded = (mine.held_out_gradable if mine else 0), len(latest.held_out)
    issues: list[Issue] = []
    if gradable and graded < gradable:
        issues.append(Issue(
            severity="warning", area="held-out",
            message=f"The latest run graded {graded} of the {gradable} gradable held-out tasks of "
            f"{ref.dataset_id}@{ref.version}. Build the suite with the held_out split so a gate can require them.",
        ))  # fmt: skip
    return HeldOutHealth(
        dataset=f"{ref.dataset_id}@{ref.version}",
        gradable=gradable,
        graded_in_latest_run=graded,
        gates_requiring=requiring,
    ), issues


def _run_point(run: RunRecord, history: dict[tuple[str, str], set[float]]) -> RunTrendPoint:
    """The point for one run. ``history`` holds the scores earlier runs gave each (task, code); it is extended with this run's."""
    mine: dict[tuple[str, str], set[float]] = defaultdict(set)
    for s in run.results:
        mine[(s.task_hash, s.code_digest or hashlib.sha256(s.code.encode()).hexdigest())].add(s.composite)
    regraded = [k for k in mine if k in history]
    flaky = sum(len(history[k] | mine[k]) > 1 for k in regraded)
    for k, v in mine.items():
        history.setdefault(k, set()).update(v)
    sat = _saturation(run)
    solved = sum(s.composite == 1.0 for s in run.results)
    cost = sum(s.cost_usd for s in run.results)
    return RunTrendPoint(
        run_id=run.run_id, started_at=run.started_at, samples=len(run.results),
        solved_share=solved / len(run.results) if run.results else 0.0, saturated_share=sat.saturated_share,
        never_solved=len(sat.never_solved), flaky_rate=flaky / len(regraded) if regraded else None, regraded=len(regraded),
        cost_per_solved_usd=cost / solved if solved else None,
    )  # fmt: skip


def _signal(
    metric: Literal["flaky_rate", "saturated_share", "solved_share", "cost_per_solved_usd"],
    values: list[float | None],
    threshold: float,
    *,
    relative: bool = False,
) -> TrendSignal:
    known = [v for v in values if v is not None]
    if len(known) < TREND_MIN_POINTS:
        return TrendSignal(metric=metric, earlier=None, recent=None, change=None, direction="unknown")
    half = len(known) // 2
    earlier, recent = fmean(known[:half]), fmean(known[-half:])
    change = (recent - earlier) / earlier if relative and earlier else recent - earlier
    direction: Literal["rising", "falling", "steady"] = (
        "rising" if change >= threshold else "falling" if change <= -threshold else "steady"
    )
    return TrendSignal(metric=metric, earlier=earlier, recent=recent, change=change, direction=direction)


def _trends(
    runs: list[RunRecord], decisions: list[GateDecision], now: datetime
) -> tuple[TrendsHealth, list[Issue]]:
    """History from the records the platform already keeps, so it needs no new instrumentation and always matches them.

    Runs of the latest suite only (scores of different suites are not comparable); the runs before the window still count as
    history for flakiness. A trend is the newer half of the window against the older half: it needs ``TREND_MIN_POINTS`` values.
    """
    weeks: dict[date, list[GateDecision]] = defaultdict(list)
    for d in decisions:
        if now - d.decided_at <= timedelta(weeks=TREND_WEEKS):
            weeks[d.decided_at.date() - timedelta(days=d.decided_at.weekday())].append(d)
    week_points = [
        WeekPoint(week_start=w, decisions=len(ds), blocked=sum(d.outcome == "block" for d in ds))
        for w, ds in sorted(weeks.items())
    ]
    if not runs:
        return TrendsHealth(weeks=week_points), []
    suite = runs[-1].suite_version
    history: dict[tuple[str, str], set[float]] = {}
    points = [_run_point(r, history) for r in runs if r.suite_version == suite][-TREND_RUNS:]
    signals = [
        _signal("flaky_rate", [p.flaky_rate for p in points], FLAKY_RISE),
        _signal("saturated_share", [p.saturated_share for p in points], SATURATION_RISE),
        _signal("solved_share", [p.solved_share for p in points], 0.1),
        _signal("cost_per_solved_usd", [p.cost_per_solved_usd for p in points], COST_RISE, relative=True),
    ]
    by = {s.metric: s for s in signals}
    issues: list[Issue] = []
    f, sat, c = by["flaky_rate"], by["saturated_share"], by["cost_per_solved_usd"]
    if f.direction == "rising" and f.recent is not None and f.earlier is not None and f.recent >= 0.01:
        issues.append(Issue(
            severity="warning", area="flakiness trend",
            message=f"Flakiness is rising: {_pct(f.recent)} of re-graded solutions scored differently in the newer half of the last "
            f"{len(points)} runs of {suite!r}, up from {_pct(f.earlier)}. Find the nondeterministic task or environment now, before "
            "it blocks a release.",
        ))  # fmt: skip
    if sat.direction == "rising" and sat.recent is not None and sat.earlier is not None:
        issues.append(Issue(
            severity="warning", area="saturation trend",
            message=f"Saturation is rising: {_pct(sat.recent)} of tasks are solved by nearly every sample, up from {_pct(sat.earlier)} "
            f"over the last {len(points)} runs of {suite!r}. At {_pct(SATURATED_SUITE_SHARE)} the suite can no longer show an "
            "improvement: add harder tasks.",
        ))  # fmt: skip
    if c.direction == "rising" and c.change is not None:
        issues.append(Issue(
            severity="info", area="cost trend",
            message=f"Cost per solved task is up {c.change:.0%} between the older and newer half of the last {len(points)} runs.",
        ))  # fmt: skip
    return TrendsHealth(suite_version=suite, points=points, signals=signals, weeks=week_points), issues


def compute(
    runs: list[RunRecord],
    suites: dict[str, list[Task]],
    calibrations: list[CalibrationRecord],
    decisions: list[GateDecision],
    disputes: list[tuple[Dispute, Resolution | None]],
    now: datetime,
    monitor: MonitorReport | None = None,
    open_incidents: int = 0,
    baselines: list[Baseline] | None = None,
    datasets: list[DatasetFacts] | None = None,
    retirements: dict[str, Retirement] | None = None,
) -> EvalHealth:
    runs = sorted(runs, key=lambda r: r.started_at)
    latest = runs[-1] if runs else None
    cost = [
        RunCost(
            run_id=r.run_id, started_at=r.started_at, samples=len(r.results),
            cost_usd=sum(s.cost_usd for s in r.results), solved=(solved := sum(s.composite == 1.0 for s in r.results)),
            cost_per_solved_usd=sum(s.cost_usd for s in r.results) / solved if solved else None,
        )
        for r in runs
    ]  # fmt: skip
    flaky, sat = _flakiness(runs), _saturation(latest)
    cov = _coverage(sat.suite_version, suites.get(sat.suite_version or ""))
    current = passing_versions(calibrations, now)
    by_judge: dict[str, list[CalibrationRecord]] = defaultdict(list)
    for c in sorted(calibrations, key=lambda c: c.created_at):
        by_judge[c.judge_version].append(c)
    judges = [
        JudgeHealth(
            judge_version=v, agreement_within_one=recs[-1].agreement_within_one, passed=recs[-1].passed,
            age_days=(now - recs[-1].created_at).days, current=v in current,
            agreement_change=recs[-1].agreement_within_one - recs[-2].agreement_within_one if len(recs) > 1 else None,
        )
        for v, recs in sorted(by_judge.items())
    ]  # fmt: skip
    blocked = [d for d in decisions if d.outcome == "block"]
    resolved = {d.decision_id: r for d, r in disputes if r is not None}
    overturned = sum(1 for r in resolved.values() if r.outcome != "rejected")
    gates = GateHealth(
        decisions=len(decisions), blocked=len(blocked), disputes_open=sum(r is None for _, r in disputes),
        disputes_resolved=len(resolved), overturned=overturned,
        confirmed_real_rate=1 - overturned / len(blocked) if blocked else None,
    )  # fmt: skip

    issues: list[Issue] = []
    if flaky.rate is not None and flaky.flaky:
        issues.append(Issue(
            severity="critical" if flaky.rate > FLAKY_CRITICAL else "warning", area="flakiness",
            message=f"{flaky.flaky} of {flaky.solutions_regraded} re-graded solutions scored differently across runs "
            f"({flaky.rate:.0%}). Find the nondeterministic task or environment before gating on it.",
        ))  # fmt: skip
    if sat.saturated_share is not None and sat.saturated_share >= SATURATED_SUITE_SHARE:
        issues.append(Issue(
            severity="warning", area="saturation",
            message=f"{sat.saturated_share:.0%} of tasks in {sat.suite_version!r} are solved by nearly every sample, so the "
            "suite can no longer show an improvement. Add harder tasks or retire saturated ones.",
        ))  # fmt: skip
    if sat.never_solved:
        issues.append(Issue(
            severity="warning", area="task quality",
            message=f"{len(sat.never_solved)} tasks were never solved by any sample ({', '.join(sat.never_solved[:5])}). "
            "Check the reference solution and tests before trusting a failure.",
        ))  # fmt: skip
    if latest and not cov.regression_gate_ready:
        issues.append(Issue(
            severity="info", area="coverage",
            message=f"{cov.tasks} tasks; regression gates need at least {REGRESSION_GATE_TASKS}. Hard gates on deterministic graders are unaffected.",
        ))  # fmt: skip
    if cov.thin_tags:
        issues.append(
            Issue(
                severity="info",
                area="coverage",
                message=f"Tags with under {THIN_TAG} tasks: {', '.join(cov.thin_tags[:8])}.",
            )
        )
    for j in judges:
        if not j.passed or j.agreement_within_one < AGREEMENT_TARGET:
            issues.append(
                Issue(
                    severity="critical",
                    area="judge",
                    message=f"Judge {j.judge_version} fails calibration (agreement {j.agreement_within_one:.2f}); it cannot gate.",
                )
            )
        elif not j.current:
            issues.append(
                Issue(
                    severity="critical",
                    area="judge",
                    message=f"Judge {j.judge_version}'s calibration is older than {MAX_AGE.days} days; it can no longer gate. Recalibrate.",
                )
            )
        elif timedelta(days=j.age_days) > STALE_AFTER:
            issues.append(
                Issue(
                    severity="warning",
                    area="judge",
                    message=f"Judge {j.judge_version}'s calibration is {j.age_days} days old; recalibrate before it expires.",
                )
            )
        if j.agreement_change is not None and j.agreement_change < -AGREEMENT_DROP:
            issues.append(
                Issue(
                    severity="warning",
                    area="judge",
                    message=f"Judge {j.judge_version}'s agreement with humans dropped by {-j.agreement_change:.2f} since the previous calibration.",
                )
            )
    used = {s.judge_version for r in runs for s in r.results if s.judge_version}
    if uncal := sorted(used - current):
        issues.append(
            Issue(
                severity="info",
                area="judge",
                message=f"Judge versions {', '.join(uncal)} scored samples without a current passing calibration: advisory only.",
            )
        )
    if gates.confirmed_real_rate is not None and gates.confirmed_real_rate < 0.8:
        issues.append(
            Issue(
                severity="warning",
                area="gates",
                message=f"Only {gates.confirmed_real_rate:.0%} of blocking decisions stood after dispute (target 80%). Check task and grader quality.",
            )
        )
    if gates.disputes_open:
        issues.append(
            Issue(
                severity="info",
                area="gates",
                message=f"{gates.disputes_open} gate disputes are waiting for an approver.",
            )
        )
    if monitor is not None:
        missed = [f for f in monitor.findings if f.kind == "offline_pass_production_fail"]
        if missed:
            issues.append(Issue(
                severity="critical" if any(not f.incident_open for f in missed) else "warning", area="production",
                message=f"{len(missed)} tasks pass offline but fail in production ({', '.join(f.task_id for f in missed[:5])}): "
                "the eval is missing something. Open an incident and add tasks that reproduce it.",
            ))  # fmt: skip
        if monitor.rank_correlation is not None and monitor.rank_correlation < 0.3:
            issues.append(Issue(
                severity="warning", area="production",
                message=f"Offline scores barely predict production outcomes (rank correlation {monitor.rank_correlation:+.2f}).",
            ))  # fmt: skip
    if open_incidents:
        issues.append(
            Issue(severity="info", area="production", message=f"{open_incidents} eval incidents are open.")
        )
    base_h, base_issues = _baselines(baselines or [], latest, cov, now, retirements or {})
    reg_h, reg_issues = _regression(decisions)
    ds_h, ds_issues = _datasets(datasets or [], now)
    held_h, held_issues = _held_out(latest, datasets or [], decisions)
    trend_h, trend_issues = _trends(runs, decisions, now)
    issues += base_issues + reg_issues + ds_issues + held_issues + trend_issues
    order = {"critical": 0, "warning": 1, "info": 2}
    return EvalHealth(
        generated_at=now, runs=len(runs), flakiness=flaky, saturation=sat, coverage=cov, judges=judges, gates=gates,
        cost=cost, total_cost_usd=sum(c.cost_usd for c in cost), issues=sorted(issues, key=lambda i: order[i.severity]),
        baselines=base_h, regression=reg_h, datasets=ds_h, held_out=held_h, trends=trend_h,
    )  # fmt: skip


_BARS = "▁▂▃▄▅▆▇█"
_LABEL = {
    "flaky_rate": "flaky solutions",
    "saturated_share": "saturated tasks",
    "solved_share": "solved samples",
    "cost_per_solved_usd": "cost per solved",
}


def _spark(values: list[float | None]) -> str:
    """One bar per run, scaled between the window's own lowest and highest value; a dot where there is no value."""
    known = [v for v in values if v is not None]
    if not known:
        return ""
    lo, hi = min(known), max(known)
    return "".join(
        "·" if v is None else _BARS[0] if hi == lo else _BARS[round((v - lo) / (hi - lo) * (len(_BARS) - 1))]
        for v in values
    )


def _series(t: TrendsHealth, metric: str) -> list[float | None]:
    return [getattr(p, metric) for p in t.points]


def _fmt(metric: str, v: float | None) -> str:
    return "n/a" if v is None else f"${v:.4f}" if metric == "cost_per_solved_usd" else f"{v:.1%}"


def _trend_text(t: TrendsHealth) -> list[str]:
    if not t.points:
        return []
    lines = [f"  trends over the last {len(t.points)} runs of {t.suite_version}:"]
    for s in t.signals:
        if s.direction == "unknown":
            note = f"needs {TREND_MIN_POINTS} runs with a value"
        else:
            note = f"{_fmt(s.metric, s.earlier)} -> {_fmt(s.metric, s.recent)}  {s.direction}"
        lines.append(f"    {_LABEL[s.metric]:<18} {_spark(_series(t, s.metric)):<{TREND_RUNS}}  {note}")
    return lines


def render_text(h: EvalHealth) -> str:
    held = (
        [
            f"  held-out coverage   {h.held_out.graded_in_latest_run} of {h.held_out.gradable} graded in the latest run ({h.held_out.dataset})"
        ]
        if h.held_out.dataset
        else []
    )
    lines = [
        f"Eval health at {h.generated_at:%Y-%m-%d %H:%M} UTC over {h.runs} runs",
        f"  flaky solutions     {h.flakiness.flaky}/{h.flakiness.solutions_regraded} ({_pct(h.flakiness.rate)})",
        f"  saturated tasks     {_pct(h.saturation.saturated_share)} of {h.saturation.tasks} in {h.saturation.suite_version}",
        f"  suite coverage      {h.coverage.tasks} tasks; regression-gate ready: {h.coverage.regression_gate_ready}",
        f"  gate decisions      {h.gates.decisions} ({h.gates.blocked} blocked; {_pct(h.gates.confirmed_real_rate)} stood after dispute)",
        f"  baselines           {h.baselines.total} approved ({h.baselines.retired} retired), {h.baselines.for_latest_suite} in use for the latest suite",
        f"  regression gates    {h.regression.decisions} decisions ({h.regression.blocked} blocked, {h.regression.advisory} advisory)",
        (
            f"  datasets            {h.datasets.approved} approved, {h.datasets.in_review} in review, {h.datasets.draft} draft; "
            f"{h.datasets.waiting_validation} waiting on validation"
        ),
        *held,
        *_trend_text(h.trends),
        f"  total spend         ${h.total_cost_usd:.2f}",
        "Issues:" if h.issues else "No open issues.",
    ]
    lines += [f"  [{i.severity.upper()}] {i.area}: {i.message}" for i in h.issues]
    return "\n".join(lines)


def _svg_spark(values: list[float | None], width: int = 120, height: int = 24) -> str:
    """A small line chart as inline SVG: numbers only, so there is nothing to escape and nothing to load."""
    known = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(known) < 2:
        return ""
    lo, hi = min(v for _, v in known), max(v for _, v in known)
    span = hi - lo or 1.0
    step = width / max(len(values) - 1, 1)
    pts = " ".join(f"{i * step:.1f},{height - 2 - (v - lo) / span * (height - 4):.1f}" for i, v in known)
    return f'<svg width={width} height={height} viewBox="0 0 {width} {height}" role=img aria-label=trend><polyline fill=none stroke=currentColor stroke-width=1.5 points="{pts}"/></svg>'


def render_html(h: EvalHealth) -> str:
    """One self-contained file (no scripts, no network), safe to open from disk or attach to a ticket."""
    e = html.escape
    tiles = [
        ("Flaky solutions", _pct(h.flakiness.rate), f"{h.flakiness.flaky} of {h.flakiness.solutions_regraded} re-graded"),
        ("Saturated tasks", _pct(h.saturation.saturated_share), f"{h.saturation.tasks} tasks in {h.saturation.suite_version}"),
        ("Gate blocks that stood", _pct(h.gates.confirmed_real_rate), f"{h.gates.blocked} blocks, {h.gates.overturned} overturned"),
        ("Baselines", str(h.baselines.total), f"{h.baselines.for_latest_suite} in use for the latest suite, {h.baselines.retired} retired"),
        ("Regression gates", str(h.regression.decisions), f"{h.regression.blocked} blocked, {h.regression.advisory} advisory"),
        ("Approved datasets", str(h.datasets.approved), f"{h.datasets.waiting_validation} waiting on validation"),
        ("Total spend", f"${h.total_cost_usd:.2f}", f"{h.runs} runs"),
    ]  # fmt: skip
    tile_html = "".join(
        f"<div class=t><div class=l>{e(a)}</div><div class=v>{e(b)}</div><div class=s>{e(c)}</div></div>"
        for a, b, c in tiles
    )
    issues = (
        "".join(
            f"<li class={i.severity}><b>{e(i.severity)}</b> {e(i.area)}: {e(i.message)}</li>"
            for i in h.issues
        )
        or "<li>No open issues.</li>"
    )
    judges = "".join(
        f"<tr><td>{e(j.judge_version)}</td><td>{j.agreement_within_one:.2f}</td><td>{'yes' if j.current else 'no'}</td><td>{j.age_days}d</td></tr>"
        for j in h.judges
    )
    costs = "".join(
        f"<tr><td>{e(c.run_id[:12])}</td><td>{c.started_at:%Y-%m-%d}</td><td>{c.samples}</td><td>${c.cost_usd:.4f}</td><td>{'n/a' if c.cost_per_solved_usd is None else f'${c.cost_per_solved_usd:.4f}'}</td></tr>"
        for c in h.cost
    )
    cov = "".join(
        f"<tr><td>{e(k)}</td><td>{n}</td></tr>"
        for k, n in {
            **h.coverage.by_language,
            **{f"tag: {k}": n for k, n in h.coverage.by_tag.items()},
        }.items()
    )
    baselines = "".join(
        f"<tr><td>{e(b.baseline_id)}</td><td>{e(b.suite_version)}</td><td>{e(b.environment)}</td><td>{e(b.approved_by)}</td>"
        f"<td>{b.age_days}d</td><td>{'yes' if b.for_latest_suite else 'no'}</td><td>{'retired' if b.retired else 'in use'}</td></tr>"
        for b in h.baselines.items
    )
    regressions = "".join(
        f"<tr><td>{e(r.run_id[:12])}</td><td>{e(r.baseline_id)}</td><td>{e(r.outcome)}{' (advisory, cannot block)' if r.advisory else ''}</td>"
        f"<td>{'n/a' if r.mean is None else f'{r.mean:+.3f} ({r.lo:+.3f} to {r.hi:+.3f})'}</td><td>{r.warnings}</td></tr>"
        for r in h.regression.recent
    )
    versions = "".join(
        f"<tr><td>{e(d.dataset_id)}@{e(d.version)}</td><td>{e(d.state)}</td><td>{d.age_days}d</td>"
        f"<td>{'waiting' if d.waiting_validation else e(', '.join(d.blockers)) or '-'}</td></tr>"
        for d in h.datasets.items
    )
    held = (
        f"<p>{h.held_out.graded_in_latest_run} of {h.held_out.gradable} gradable held-out tasks of {e(h.held_out.dataset)} "
        f"were graded in the latest run; {h.held_out.gates_requiring} decisions required them.</p>"
        if h.held_out.dataset
        else ""
    )
    trend_rows = "".join(
        f"<tr><td>{e(_LABEL[s.metric])}</td><td>{_svg_spark(_series(h.trends, s.metric))}</td>"
        f"<td>{'needs more runs' if s.direction == 'unknown' else e(_fmt(s.metric, s.earlier) + ' to ' + _fmt(s.metric, s.recent))}</td>"
        f"<td class={'warn' if s.direction == 'rising' and s.metric in ('flaky_rate', 'saturated_share') else 'mut'}>{e(s.direction)}</td></tr>"
        for s in h.trends.signals
    )
    week_rows = "".join(
        f"<tr><td>{w.week_start}</td><td>{w.decisions}</td><td>{w.blocked}</td></tr>" for w in h.trends.weeks
    )
    trend_html = (
        f"<h2>Trends (last {len(h.trends.points)} runs of {e(h.trends.suite_version or '')})</h2>"
        f"<table><tr><th>Metric<th>History<th>Older half to newer half<th>Direction</tr>{trend_rows}</table>"
        if h.trends.points
        else ""
    ) + (
        f"<h2>Gate decisions by week</h2><table><tr><th>Week of<th>Decisions<th>Blocked</tr>{week_rows}</table>"
        if week_rows
        else ""
    )
    return f"""<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Eval health</title><style>
:root{{--bg:#fff;--fg:#1a1a1a;--mut:#666;--line:#ddd;--crit:#b00020;--warn:#9a6700;--info:#0b5cad}}
@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--mut:#999;--line:#333;--crit:#ff6b81;--warn:#e3b341;--info:#6cb6ff}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;margin:0 auto;max-width:960px;padding:16px}}
.g{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}}.t{{border:1px solid var(--line);border-radius:8px;padding:12px}}
.l,.s{{color:var(--mut);font-size:13px}}.v{{font-size:28px;font-weight:600}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid var(--line);padding:6px;text-align:left}}li.critical b{{color:var(--crit)}}li.warning b{{color:var(--warn)}}li.info b{{color:var(--info)}}
h2{{margin-top:28px}}td.warn{{color:var(--warn);font-weight:600}}td.mut{{color:var(--mut)}}</style>
<h1>Eval health</h1><p class=s>Generated {h.generated_at:%Y-%m-%d %H:%M} UTC</p>
<div class=g>{tile_html}</div><h2>Open issues</h2><ul>{issues}</ul>
<h2>Judges</h2><table><tr><th>Version<th>Agreement<th>Can gate<th>Age</tr>{judges}</table>
<h2>Cost per run</h2><table><tr><th>Run<th>Date<th>Samples<th>Cost<th>Per solved</tr>{costs}</table>
<h2>Coverage ({h.coverage.tasks} tasks)</h2><table>{cov}</table>
<h2>Baselines</h2><table><tr><th>Id<th>Suite<th>Environment<th>Approved by<th>Age<th>Latest suite<th>State</tr>{baselines}</table>
<h2>Recent regression gates</h2><table><tr><th>Run<th>Baseline<th>Outcome<th>Change (interval)<th>Slice warnings</tr>{regressions}</table>
<h2>Dataset versions</h2><table><tr><th>Version<th>State<th>Since<th>Waiting on / blocked by</tr>{versions}</table>{held}{trend_html}</html>"""
