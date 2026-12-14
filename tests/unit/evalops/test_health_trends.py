"""Health trends: history derived from the runs and decisions already kept, and the warnings when a metric is moving the wrong way."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from evalry.access import Principal
from evalry.evalops import health
from evalry.gates.hard import GateDecision
from evalry.schemas import RunRecord, SampleResult
from tests.helpers.api import Env

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)


def sample(task: int, score: float, *, code: str | None = None, cost: float = 0.0) -> SampleResult:
    return SampleResult(
        task_id=f"t{task}", task_hash=f"h{task}", sample=0, generator_model="m", code=code or f"code{task}", scores=[],
        composite=score, cost_usd=cost,
    )  # fmt: skip


def run(n: int, results: list[SampleResult], suite: str = "s1") -> RunRecord:
    """Run number n: runs are one day apart, oldest first."""
    return RunRecord(
        run_id=f"run{n:03d}", suite_version=suite, started_at=NOW - timedelta(days=100 - n), results=results
    )


def compute(runs: list[RunRecord], decisions: list[GateDecision] | None = None) -> health.EvalHealth:
    return health.compute(
        runs=runs, suites={}, calibrations=[], decisions=decisions or [], disputes=[], now=NOW
    )


def areas(h: health.EvalHealth) -> list[str]:
    return [i.area for i in h.issues]


def signal(h: health.EvalHealth, metric: str) -> health.TrendSignal:
    return next(s for s in h.trends.signals if s.metric == metric)


def decision(n: int, outcome: str, when: datetime) -> GateDecision:
    return GateDecision(
        decision_id=f"d{n}", gate="g", rule_hash="h", run_id="r", suite_version="s1", environment="dev", outcome=outcome,  # type: ignore[arg-type]
        reasons=[], waived=[], pass_rate=0.0, samples=1, actor="a", decided_at=when,
    )  # fmt: skip


# --- per-run points ------------------------------------------------------------------------------------------------------------


def test_each_run_becomes_a_point_with_its_own_numbers() -> None:
    r = run(1, [sample(0, 1.0, cost=0.02), sample(1, 1.0, cost=0.02), sample(2, 0.0), sample(3, 0.5)])
    [p] = compute([r]).trends.points
    assert (p.run_id, p.samples, p.solved_share, p.never_solved) == ("run001", 4, 0.5, 1)
    assert (
        p.saturated_share == 0.5 and p.cost_per_solved_usd == 0.02 and (p.flaky_rate, p.regraded) == (None, 0)
    )


def test_flakiness_compares_a_run_with_the_runs_before_it_never_with_the_ones_after() -> None:
    same = [sample(i, 1.0) for i in range(4)]
    flip = [
        sample(0, 1.0),
        sample(1, 1.0),
        sample(2, 0.0),
        sample(3, 0.0),
    ]  # tasks 2 and 3 score differently with the same code
    points = compute([run(1, same), run(2, flip), run(3, same)]).trends.points
    assert [(p.regraded, p.flaky_rate) for p in points] == [
        (0, None),
        (4, 0.5),
        (4, 0.5),
    ]  # a flaky solution stays suspect


def test_a_run_outside_the_window_still_counts_as_history_for_flakiness() -> None:
    runs = (
        [run(1, [sample(0, 1.0)])]
        + [run(n, [sample(1, 1.0)]) for n in range(2, 26)]
        + [run(26, [sample(0, 0.0)])]
    )
    h = compute(runs)
    assert (
        len(h.trends.points) == health.TREND_RUNS and h.trends.points[0].run_id == "run007"
    )  # run 1 is long gone from the window
    assert (h.trends.points[-1].regraded, h.trends.points[-1].flaky_rate) == (
        1,
        1.0,
    )  # but it is what run 26 is compared with


def test_only_runs_of_the_latest_suite_are_in_the_trend() -> None:
    runs = [
        run(1, [sample(0, 1.0)], suite="old"),
        run(2, [sample(0, 0.0)], suite="old"),
        run(3, [sample(0, 1.0)], suite="new"),
    ]
    h = compute(runs)
    assert h.trends.suite_version == "new" and [p.run_id for p in h.trends.points] == ["run003"]
    assert h.trends.points[0].regraded == 0  # scores from a different suite are not a regrade


# --- direction and warnings ----------------------------------------------------------------------------------------------------


def test_rising_flakiness_is_a_warning_before_it_is_critical() -> None:
    stable = [sample(i, 1.0) for i in range(10)]
    runs = [run(n, stable) for n in range(1, 5)] + [
        run(5 + k, [sample(i, 0.0 if i < 2 * (k + 1) else 1.0) for i in range(10)]) for k in range(4)
    ]
    h = compute(runs)
    f = signal(h, "flaky_rate")
    assert f.direction == "rising" and f.earlier == 0.0 and f.recent is not None and f.recent > 0.3
    [issue] = [i for i in h.issues if i.area == "flakiness trend"]
    assert (
        issue.severity == "warning"
        and "Flakiness is rising" in issue.message
        and "up from 0%" in issue.message
    )


def test_a_steady_project_has_trends_but_no_trend_warnings() -> None:
    h = compute([run(n, [sample(i, 1.0 if i % 2 else 0.0) for i in range(6)]) for n in range(1, 9)])
    assert {s.direction for s in h.trends.signals if s.metric != "cost_per_solved_usd"} == {"steady"}
    assert not [a for a in areas(h) if a.endswith("trend")]


def test_too_few_runs_give_points_but_no_direction() -> None:
    h = compute([run(n, [sample(0, 1.0)]) for n in range(1, 4)])
    assert len(h.trends.points) == 3
    assert {s.direction for s in h.trends.signals} == {"unknown"} and all(
        s.change is None for s in h.trends.signals
    )
    assert not [a for a in areas(h) if a.endswith("trend")]


def test_rising_saturation_warns_while_the_suite_can_still_show_improvement() -> None:
    runs = [
        run(n, [sample(i, 1.0 if i < n else 0.0, code=f"c{i}-{n}") for i in range(10)]) for n in range(1, 9)
    ]  # more tasks solved by every sample each run
    h = compute(runs)
    s = signal(h, "saturated_share")
    assert (
        s.direction == "rising"
        and s.earlier is not None
        and s.recent is not None
        and s.recent > s.earlier + 0.3
    )
    [issue] = [i for i in h.issues if i.area == "saturation trend"]
    assert "Saturation is rising" in issue.message and "add harder tasks" in issue.message


def test_a_falling_score_is_shown_but_is_not_an_eval_health_issue() -> None:
    runs = [
        run(n, [sample(i, 1.0 if i < 10 - n else 0.0, code=f"c{i}-{n}") for i in range(10)])
        for n in range(1, 9)
    ]
    h = compute(runs)
    assert (
        signal(h, "solved_share").direction == "falling"
    )  # the model got worse, or was swapped: not the eval's fault
    assert not [a for a in areas(h) if a.endswith("trend") and a != "saturation trend"]


def test_cost_per_solved_task_rising_is_noted_relative_to_where_it_started() -> None:
    runs = [run(n, [sample(0, 1.0, cost=0.01 * (1 if n <= 4 else 3))]) for n in range(1, 9)]
    h = compute(runs)
    c = signal(h, "cost_per_solved_usd")
    assert c.direction == "rising" and c.change is not None and 1.9 < c.change < 2.1  # 200% up
    [issue] = [i for i in h.issues if i.area == "cost trend"]
    assert issue.severity == "info" and "up 200%" in issue.message


# --- gate decisions by week ---------------------------------------------------------------------------------------------------


def test_gate_decisions_are_bucketed_by_week_and_old_ones_are_dropped() -> None:
    this_week = NOW  # 2026-12-14 is a Monday
    ds = [
        decision(1, "block", this_week), decision(2, "pass", this_week - timedelta(days=2)),  # Saturday 12th: the week of the 7th
        decision(3, "pass", this_week - timedelta(days=3)), decision(4, "pass", this_week - timedelta(weeks=20)),
    ]  # fmt: skip
    weeks = compute([run(1, [sample(0, 1.0)])], ds).trends.weeks
    assert [(w.week_start, w.decisions, w.blocked) for w in weeks] == [
        (date(2026, 12, 7), 2, 0),
        (date(2026, 12, 14), 1, 1),
    ]


def test_a_project_with_no_runs_has_no_trend_points_but_still_shows_its_gate_weeks() -> None:
    h = compute([], [decision(1, "pass", NOW)])
    assert h.trends.points == [] and h.trends.signals == [] and len(h.trends.weeks) == 1


# --- rendering and compatibility -----------------------------------------------------------------------------------------------


def rising() -> health.EvalHealth:
    stable = [sample(i, 1.0) for i in range(10)]
    runs = [run(n, stable) for n in range(1, 5)] + [
        run(5 + k, [sample(i, 0.0 if i < 2 * (k + 1) else 1.0) for i in range(10)]) for k in range(4)
    ]
    return compute(runs, [decision(1, "block", NOW)])


def test_the_text_report_draws_a_sparkline_and_the_direction_per_metric() -> None:
    text = health.render_text(rising())
    assert "trends over the last 8 runs of s1:" in text
    line = next(ln for ln in text.splitlines() if "flaky solutions" in ln and "rising" in ln)
    assert any(c in line for c in "▁▂▃▄▅▆▇█") and "0.0% -> " in line
    assert "needs 4 runs" in health.render_text(compute([run(1, [sample(0, 1.0)])]))


def test_the_html_report_has_inline_charts_escapes_names_and_loads_nothing() -> None:
    page = health.render_html(rising())
    assert (
        "<svg" in page
        and "<polyline" in page
        and "Gate decisions by week" in page
        and "Trends (last 8 runs of s1)" in page
    )
    evil = compute([run(n, [sample(0, 1.0)], suite="<script>x</script>") for n in range(1, 6)])
    out = health.render_html(evil)
    assert "<script>x</script>" not in out and "&lt;script&gt;x&lt;/script&gt;" in out
    assert "http://" not in page and "https://" not in page and "<script" not in page


def test_a_report_from_a_server_without_trends_still_parses() -> None:
    payload = rising().model_dump(mode="json")
    del payload["trends"]
    old = health.EvalHealth.model_validate(payload)
    assert old.trends.points == [] and old.trends.signals == []
    assert "trends over" not in health.render_text(old)


# --- through the API -------------------------------------------------------------------------------------------------------------


def test_the_endpoint_returns_the_trends_of_the_stored_runs(env: Env) -> None:
    env.setup_project()
    author = env.store.view(Principal("acme-author", "acme"))
    for n in range(1, 7):
        author.put_run("app", run(n, [sample(i, 1.0 if i < n else 0.0, code=f"c{i}-{n}") for i in range(6)]))
    body: dict[str, Any] = env.client.get("/v1/projects/app/eval-health", headers=env.h("acme-viewer")).json()
    t = body["trends"]
    assert t["suite_version"] == "s1" and [p["run_id"] for p in t["points"]] == [
        f"run{n:03d}" for n in range(1, 7)
    ]
    assert [s["metric"] for s in t["signals"]] == [
        "flaky_rate",
        "saturated_share",
        "solved_share",
        "cost_per_solved_usd",
    ]
    assert next(s for s in t["signals"] if s["metric"] == "solved_share")["direction"] == "rising"


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_the_endpoint_copes_with_few_or_no_runs(env: Env, n: int) -> None:
    env.setup_project()
    author = env.store.view(Principal("acme-author", "acme"))
    for k in range(1, n + 1):
        author.put_run("app", run(k, [sample(0, 1.0)]))
    t = env.client.get("/v1/projects/app/eval-health", headers=env.h("acme-viewer")).json()["trends"]
    assert len(t["points"]) == n and all(s["direction"] == "unknown" for s in t["signals"])
