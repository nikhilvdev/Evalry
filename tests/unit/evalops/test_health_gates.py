"""Eval health for baselines, regression gates, datasets and held-out coverage: what it reports and which issues it raises."""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from evalry.evalops import health
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import GateDecision, RegressionDelta
from evalry.schemas import DatasetRef, RunRecord, SampleResult, Task

NOW = datetime(2026, 12, 12, tzinfo=UTC)
REF = DatasetRef(dataset_id="ds", version="v1", content_hash="a" * 64)


def run(
    run_id: str = "r1",
    *,
    tasks: int = 1,
    held_out: list[str] | None = None,
    dataset: DatasetRef | None = None,
) -> RunRecord:
    results = [
        SampleResult(task_id=f"t{i}", task_hash="h", sample=0, generator_model="m", code="c", scores=[], composite=0.5)
        for i in range(tasks)
    ]  # fmt: skip
    return RunRecord(
        run_id=run_id, suite_version="s1", started_at=NOW, results=results, held_out=held_out or [], dataset=dataset
    )  # fmt: skip


def compute(**kw: Any) -> health.EvalHealth:
    args: dict[str, Any] = {
        "runs": [],
        "suites": {},
        "calibrations": [],
        "decisions": [],
        "disputes": [],
        "now": NOW,
    }
    return health.compute(**{**args, **kw})


def suite(n: int) -> dict[str, list[Task]]:
    return {"s1": [Task(id=f"t{i}", language="python", prompt="p", tests="t") for i in range(n)]}


def baseline(bid: str = "b1", *, age: int = 1, suite_version: str = "s1") -> Baseline:
    return Baseline(
        baseline_id=bid, run_id="base", suite_version=suite_version, environment="production", approved_by="boss",
        approved_at=NOW - timedelta(days=age),
    )  # fmt: skip


def regression(
    did: str,
    outcome: Literal["pass", "block"],
    *,
    age: int = 0,
    warnings: list[str] | None = None,
    reasons: list[str] | None = None,
    advisory: bool = False,
) -> GateDecision:
    return GateDecision(
        advisory=advisory, decision_id=did, gate="nightly", rule_hash="h", run_id=f"run-{did}", suite_version="s1", environment="production",
        outcome=outcome, reasons=reasons or [], waived=[], pass_rate=None, samples=500, actor="ci",
        decided_at=NOW - timedelta(days=age), baseline_id="b1", warnings=warnings or [],
        delta=RegressionDelta(mean=-0.1, lo=-0.12, hi=-0.08, alpha=0.05, n_tasks=100, min_samples=5),
    )  # fmt: skip


def hard(did: str) -> GateDecision:
    return GateDecision(
        decision_id=did, gate="smoke", rule_hash="h", run_id="r1", suite_version="s1", environment="production",
        outcome="block", reasons=[], waived=[], pass_rate=0.5, samples=1, actor="ci", decided_at=NOW,
    )  # fmt: skip


def facts(
    version: str = "v1",
    state: Literal["draft", "review", "approved", "deprecated"] = "approved",
    *,
    age: int = 0,
    waiting: bool = False,
    blockers: list[str] | None = None,
    gradable: int = 0,
) -> health.DatasetFacts:
    return health.DatasetFacts(
        dataset_id="ds", version=version, state=state, since=NOW - timedelta(days=age), waiting_validation=waiting,
        blockers=blockers or [], held_out_gradable=gradable,
    )  # fmt: skip


def messages(h: health.EvalHealth, area: str) -> list[tuple[str, str]]:
    return [(i.severity, i.message) for i in h.issues if i.area == area]


# --- baselines ----------------------------------------------------------------------------------------------------------


def test_a_suite_with_no_baseline_is_a_warning_once_it_is_big_enough_to_gate_and_info_before() -> None:
    small = compute(runs=[run()], suites=suite(10))
    assert [s for s, _ in messages(small, "baselines")] == ["info"] and "needs 100 tasks" in messages(
        small, "baselines"
    )[0][1]
    big = compute(runs=[run()], suites=suite(100))
    assert [s for s, _ in messages(big, "baselines")] == ["warning"] and "no approved baseline" in messages(
        big, "baselines"
    )[0][1]
    assert messages(compute(), "baselines") == []  # no run, nothing to say


def test_baselines_are_listed_newest_first_with_whether_they_match_the_latest_suite() -> None:
    h = compute(
        runs=[run()], suites=suite(100), baselines=[baseline("old", age=30), baseline("new", age=2), baseline("x", suite_version="s0")]
    )  # fmt: skip
    assert [(b.baseline_id, b.for_latest_suite, b.age_days) for b in h.baselines.items] == [
        ("x", False, 1), ("new", True, 2), ("old", True, 30),
    ]  # fmt: skip
    assert (h.baselines.total, h.baselines.for_latest_suite) == (3, 2) and messages(h, "baselines") == []


def test_only_baselines_for_other_suites_still_counts_as_having_none() -> None:
    h = compute(runs=[run()], suites=suite(100), baselines=[baseline(suite_version="s0")])
    assert h.baselines.for_latest_suite == 0 and len(messages(h, "baselines")) == 1


def test_a_stale_baseline_warns_and_a_fresh_one_does_not() -> None:
    stale = compute(runs=[run()], suites=suite(100), baselines=[baseline(age=61)])
    assert (
        messages(stale, "baselines")[0][0] == "warning"
        and "61 days old" in messages(stale, "baselines")[0][1]
    )
    assert messages(compute(runs=[run()], suites=suite(100), baselines=[baseline(age=59)]), "baselines") == []


# --- regression gates -----------------------------------------------------------------------------------------------------


def test_the_latest_blocking_regression_gate_is_an_issue_and_older_ones_are_not() -> None:
    h = compute(
        decisions=[regression("a", "block", age=3, reasons=["old"]), regression("b", "block", age=0, reasons=["tests 2 dropped by -0.100"])]
    )  # fmt: skip
    assert [(r.decision_id, r.outcome) for r in h.regression.recent] == [("b", "block"), ("a", "block")]
    assert (h.regression.decisions, h.regression.blocked) == (2, 2)
    [(severity, text)] = messages(h, "regression")
    assert severity == "warning" and "dropped by -0.100" in text and "run-b" in text
    assert (
        messages(
            compute(decisions=[regression("a", "block", age=3), regression("b", "pass", age=0)]), "regression"
        )
        == []
    )


def test_regression_decisions_carry_their_interval_and_slice_warnings_are_noted() -> None:
    h = compute(decisions=[regression("a", "pass", warnings=["slice tag:security regressed"])])
    r = h.regression.recent[0]
    assert (r.mean, r.lo, r.hi, r.n_tasks, r.warnings) == (-0.1, -0.12, -0.08, 100, 1)
    assert messages(h, "regression") == [
        ("info", "The latest regression gate decision carries 1 slice warnings: slice tag:security regressed")
    ]


def test_hard_gate_decisions_are_not_counted_as_regression_gates_and_only_five_are_shown() -> None:
    h = compute(decisions=[hard("h1"), *[regression(f"r{i}", "pass", age=i) for i in range(8)]])
    assert h.regression.decisions == 8 and len(h.regression.recent) == 5 and h.gates.decisions == 9


# --- datasets -----------------------------------------------------------------------------------------------------------------


def test_a_version_waiting_on_the_sandbox_check_for_over_a_day_means_no_validation_worker() -> None:
    h = compute(
        datasets=[facts("v1", "review", age=2, waiting=True), facts("v2", "draft", age=0, waiting=True)]
    )
    assert h.datasets.waiting_validation == 2
    [(severity, text)] = [m for m in messages(h, "datasets") if "waited" in m[1]]
    assert severity == "warning" and "1 dataset versions" in text and "ds@v1" in text and "ds@v2" not in text
    assert "evalry dataset-validate" in text


def test_versions_that_fail_a_check_are_listed_and_a_project_with_none_approved_says_so() -> None:
    h = compute(datasets=[facts("v1", "review", blockers=["secrets_pii"]), facts("v2", "draft")])
    texts = [t for _, t in messages(h, "datasets")]
    assert any("ds@v1 (secrets_pii)" in t for t in texts) and any(
        "No dataset version is approved" in t for t in texts
    )
    assert (h.datasets.versions, h.datasets.approved, h.datasets.in_review, h.datasets.draft) == (2, 0, 1, 1)
    ok = compute(datasets=[facts("v1", "approved"), facts("v2", "deprecated")])
    assert messages(ok, "datasets") == [] and (ok.datasets.approved, ok.datasets.deprecated) == (1, 1)
    assert compute().datasets.versions == 0 and messages(compute(), "datasets") == []


def test_an_approved_version_is_never_reported_as_waiting_or_blocked() -> None:
    h = compute(datasets=[facts("v1", "approved", age=40, waiting=False, blockers=[])])
    assert h.datasets.items[0].age_days == 40 and not h.datasets.items[0].waiting_validation


# --- held-out coverage --------------------------------------------------------------------------------------------------------


def test_a_run_that_left_held_out_tasks_ungraded_is_flagged_and_a_complete_one_is_not() -> None:
    partial = compute(runs=[run(held_out=["h1"], dataset=REF)], datasets=[facts(gradable=3)])
    assert (partial.held_out.dataset, partial.held_out.gradable, partial.held_out.graded_in_latest_run) == (
        "ds@v1",
        3,
        1,
    )
    assert "graded 1 of the 3 gradable held-out tasks of ds@v1" in messages(partial, "held-out")[0][1]
    full = compute(runs=[run(held_out=["h1", "h2", "h3"], dataset=REF)], datasets=[facts(gradable=3)])
    assert messages(full, "held-out") == []


def test_held_out_health_is_quiet_without_a_declared_dataset_or_held_out_tasks() -> None:
    assert compute(runs=[run()], datasets=[facts(gradable=3)]).held_out.dataset is None
    none = compute(runs=[run(dataset=REF)], datasets=[facts(gradable=0)])
    assert messages(none, "held-out") == [] and none.held_out.gradable == 0


def test_decisions_by_gates_that_required_held_out_coverage_are_counted() -> None:
    required = hard("x").model_copy(update={"held_out_graded": 4})
    assert (
        compute(
            runs=[run(dataset=REF)], datasets=[facts()], decisions=[required, hard("y")]
        ).held_out.gates_requiring
        == 1
    )


# --- rendering ------------------------------------------------------------------------------------------------------------------


def test_the_text_and_html_reports_show_the_new_sections_and_escape_content() -> None:
    evil = Baseline(
        baseline_id="<script>x</script>", run_id="base", suite_version="s1", environment="production", approved_by="a&b",
        approved_at=NOW,
    )  # fmt: skip
    h = compute(
        runs=[run(held_out=["h1"], dataset=REF)], suites=suite(100), baselines=[evil],
        decisions=[regression("a", "block", reasons=["<b>bad</b>"])], datasets=[facts(gradable=2, waiting=True, state="review")],
    )  # fmt: skip
    text = health.render_text(h)
    for line in (
        "baselines           1 approved",
        "regression gates    1 decisions (1 blocked, 0 advisory)",
        "1 waiting on validation",
        "1 of 2 graded in the latest run",
    ):
        assert line in text
    page = health.render_html(h)
    assert "<script>x</script>" not in page and "&lt;script&gt;x&lt;/script&gt;" in page and "a&amp;b" in page
    assert "<b>bad</b>" not in page and "Recent regression gates" in page and "Dataset versions" in page
    assert "http://" not in page and "https://" not in page  # still no external loads


# --- retired baselines ----------------------------------------------------------------------------------------------------------


def retired(bid: str) -> dict[str, Retirement]:
    return {bid: Retirement(baseline_id=bid, retired_by="boss", retired_at=NOW, reason="the model changed")}


def test_a_retired_baseline_is_listed_but_does_not_count_as_one_in_use() -> None:
    h = compute(
        runs=[run()],
        suites=suite(100),
        baselines=[baseline("old", age=30), baseline("new", age=2)],
        retirements=retired("old"),
    )
    assert (h.baselines.total, h.baselines.retired, h.baselines.for_latest_suite) == (2, 1, 1)
    assert [(b.baseline_id, b.retired) for b in h.baselines.items] == [("new", False), ("old", True)]
    assert messages(h, "baselines") == []  # the newest one is still in use and fresh


def test_when_every_baseline_of_the_suite_is_retired_the_gate_is_unusable_and_health_says_so() -> None:
    h = compute(
        runs=[run()],
        suites=suite(100),
        baselines=[baseline("a"), baseline("b")],
        retirements={**retired("a"), **retired("b")},
    )
    assert h.baselines.for_latest_suite == 0
    [(severity, text)] = messages(h, "baselines")
    assert (
        severity == "warning"
        and "Every baseline for suite 's1' is retired (2)" in text
        and "Approve a new baseline" in text
    )
    small = compute(runs=[run()], suites=suite(10), baselines=[baseline("a")], retirements=retired("a"))
    assert (
        messages(small, "baselines")[0][0] == "info"
    )  # not yet a warning while the suite is too small to gate anyway


def test_a_retired_baseline_never_triggers_the_stale_warning_but_the_one_in_use_can() -> None:
    old_in_use = compute(
        runs=[run()],
        suites=suite(100),
        baselines=[baseline("a", age=90), baseline("b", age=200)],
        retirements=retired("a"),
    )
    assert (
        "(b)" in messages(old_in_use, "baselines")[0][1]
        and "200 days old" in messages(old_in_use, "baselines")[0][1]
    )
    old_retired = compute(
        runs=[run()],
        suites=suite(100),
        baselines=[baseline("a", age=90), baseline("b", age=3)],
        retirements=retired("a"),
    )
    assert messages(old_retired, "baselines") == []


def test_the_text_and_html_reports_show_retirement() -> None:
    h = compute(
        runs=[run()], suites=suite(100), baselines=[baseline("a"), baseline("b")], retirements=retired("a")
    )
    assert "2 approved (1 retired), 1 in use for the latest suite" in health.render_text(h)
    page = health.render_html(h)
    assert ">retired<" in page and ">in use<" in page and "1 in use for the latest suite, 1 retired" in page


def test_an_advisory_pass_is_labelled_everywhere_so_it_is_not_read_as_a_gated_pass() -> None:
    h = compute(decisions=[regression("a", "pass", advisory=True), regression("b", "pass", age=1)])
    assert [(r.decision_id, r.advisory) for r in h.regression.recent] == [("a", True), ("b", False)]
    assert (h.regression.decisions, h.regression.blocked, h.regression.advisory) == (2, 0, 1)
    assert "(0 blocked, 1 advisory)" in health.render_text(h)
    page = health.render_html(h)
    assert page.count("(advisory, cannot block)") == 1  # only the advisory row


def test_an_advisory_decision_that_would_have_blocked_is_a_warning_not_an_info() -> None:
    would = ["advisory, would block: tests 2 dropped by -0.200"]
    [(severity, text)] = messages(
        compute(decisions=[regression("a", "pass", advisory=True, warnings=would)]), "regression"
    )
    assert severity == "warning" and "advisory (it never blocks)" in text and "would block" in text
    [(severity, text)] = messages(
        compute(decisions=[regression("a", "pass", advisory=True, warnings=["slice x regressed"])]),
        "regression",
    )
    assert severity == "info" and "advisory (it never blocks)" in text
