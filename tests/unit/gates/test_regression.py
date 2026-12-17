"""The regression gate: a paired bootstrap against an approved baseline, with the refusals and warnings the plan asks for (§6)."""

from pathlib import Path

import pytest

from evalry.audit.chain import AuditLog
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import Environment, GateDecision, verify
from evalry.gates.regression import RegressionGateRule, Underpowered, decide_regression, grader_task_means
from evalry.schemas import DatasetRef, RunRecord
from tests.helpers.regression_runs import NOW, make_run, tasks

KEY = b"test-key"
RULE = RegressionGateRule(
    name="nightly", suite_version="s1", baseline_id="b1", grader_version="2", threshold=0.05
)
BASE = make_run("base", tasks())


def baseline(env: Environment = "production", run: RunRecord = BASE) -> Baseline:
    return Baseline(
        baseline_id="b1", run_id=run.run_id, suite_version=run.suite_version, dataset=run.dataset, environment=env,
        approved_by="boss", approved_at=NOW,
    )  # fmt: skip


def gate(
    tmp_path: Path,
    candidate: RunRecord,
    *,
    base: RunRecord = BASE,
    rule: RegressionGateRule = RULE,
    env: Environment = "production",
    key: bytes | None = KEY,
    slices: dict[str, list[str]] | None = None,
    calibrated: frozenset[str] = frozenset(),
) -> GateDecision:
    return decide_regression(
        candidate, base, baseline(env, base), rule, actor="ci", environment=env, project_id="p", tenant_id="acme", key=key,
        audit=AuditLog(tmp_path / "a.jsonl"), now=NOW, slices=slices, calibrated_judges=calibrated,
    )  # fmt: skip


def test_a_run_no_worse_than_the_baseline_passes_with_its_interval_recorded(tmp_path: Path) -> None:
    d = gate(tmp_path, make_run("c", tasks()))
    assert (d.outcome, d.reasons, d.baseline_id) == ("pass", [], "b1")
    assert d.delta and (d.delta.mean, d.delta.lo, d.delta.hi) == (0, 0, 0)
    assert (d.delta.n_tasks, d.delta.min_samples, d.delta.alpha) == (100, 5, 0.05)
    assert verify(d, KEY) and d.pass_rate is None


def test_a_real_drop_blocks_and_says_how_big_and_how_sure(tmp_path: Path) -> None:
    d = gate(tmp_path, make_run("c", tasks(value=0.8)))
    assert d.outcome == "block" and d.delta and d.delta.hi < -0.05
    assert "dropped by -0.200" in d.reasons[0] and "95% interval" in d.reasons[0]


def test_a_drop_inside_the_threshold_is_noise_and_passes(tmp_path: Path) -> None:
    candidate = make_run(
        "c", {t: (0.97 if i < 50 else 1.0) for i, t in enumerate(tasks())}
    )  # mean change -0.015
    assert gate(tmp_path, candidate).outcome == "pass"


def test_the_gate_fires_only_when_the_whole_interval_is_below_minus_the_threshold(tmp_path: Path) -> None:
    # 20 of 100 tasks fail outright: the mean is -0.2 and the whole interval is below -0.05, so it blocks.
    candidate = make_run("c", {t: (0.0 if i < 20 else 1.0) for i, t in enumerate(tasks())})
    assert gate(tmp_path, candidate).outcome == "block"
    # 5 tasks fail: mean -0.05, interval spans the threshold, so the gate does not fire.
    barely = make_run("c", {t: (0.0 if i < 5 else 1.0) for i, t in enumerate(tasks())})
    d = gate(tmp_path, barely)
    assert (
        d.outcome == "pass" and d.delta and d.delta.lo < -0.05 <= d.delta.hi
    )  # the interval spans the threshold


def test_the_same_two_runs_always_give_the_same_decision(tmp_path: Path) -> None:
    candidate = make_run("c", {t: (0.0 if i < 12 else 1.0) for i, t in enumerate(tasks())})
    a, b = gate(tmp_path, candidate), gate(tmp_path, candidate)
    assert a.delta == b.delta and a.outcome == b.outcome


def test_runs_too_small_to_decide_are_refused_not_passed_or_blocked(tmp_path: Path) -> None:
    with pytest.raises(Underpowered, match="100 tasks"):
        gate(tmp_path, make_run("c", tasks(50)), base=make_run("base", tasks(50)))
    with pytest.raises(Underpowered, match="samples/task"):
        gate(
            tmp_path, make_run("c", tasks(), samples=3)
        )  # the baseline has 5, the candidate 3: the fewer counts
    assert (
        not (tmp_path / "a.jsonl").exists() or AuditLog(tmp_path / "a.jsonl").events() == []
    )  # nothing was recorded


@pytest.mark.parametrize(
    ("candidate", "base", "needle"),
    [
        (make_run("c", tasks(), suite="s2"), BASE, "run is for suite 's2'"),
        (make_run("c", tasks()), make_run("base", tasks(), suite="s2"), "baseline 'b1' is for suite 's2'"),
        (make_run("base", tasks()), BASE, "the run is the baseline itself"),
        (
            make_run("c", tasks(), dataset=DatasetRef(dataset_id="d", version="v", content_hash="a" * 64)),
            BASE,
            "different datasets",
        ),
        (make_run("c", tasks(), isolation="inprocess"), BASE, "isolation 'rpc'; the run has ['inprocess']"),
        (make_run("c", tasks(), isolation=None), BASE, "the run has ['unrecorded']"),
        (make_run("c", tasks(), version="9"), BASE, "no results from grader 'tests' version '2'"),
        (make_run("c", tasks(99)), BASE, "cover different tasks"),
    ],
)
def test_runs_that_are_not_comparable_block_without_computing_an_interval(
    tmp_path: Path, candidate: RunRecord, base: RunRecord, needle: str
) -> None:
    d = (
        gate(tmp_path, candidate, base=base, rule=RULE)
        if base is BASE
        else gate(tmp_path, candidate, base=base)
    )
    assert d.outcome == "block" and d.delta is None and any(needle in r for r in d.reasons), d.reasons


def test_a_grader_that_did_not_run_is_zero_not_a_pass() -> None:
    run = make_run("c", {"a": 1.0})
    assert grader_task_means(run, "tests", "2") == {"a": 1.0}
    assert grader_task_means(run, "tests", "other") == {
        "a": 0.0
    }  # a sample without that grader's score counts as 0


def test_a_slice_that_regresses_warns_but_never_blocks(tmp_path: Path) -> None:
    # 10 of 100 tasks tagged security lose 0.6: the primary metric moves by -0.06 with an interval that still reaches above -0.05.
    candidate = make_run("c", {t: (0.4 if i < 10 else 1.0) for i, t in enumerate(tasks())})
    slices = {t: (["tag:security"] if i < 10 else ["tag:other"]) for i, t in enumerate(tasks())}
    d = gate(tmp_path, candidate, slices=slices)
    assert d.outcome == "pass" and len(d.warnings) == 1
    assert d.warnings[0].startswith("slice tag:security (10 tasks) regressed by -0.600")
    assert gate(tmp_path, candidate).warnings == []  # no slice information, no warnings
    few = {
        t: ["tag:tiny"] for t in list(tasks())[:9]
    }  # nine tasks: too few for an interval that means anything
    assert (
        gate(
            tmp_path, make_run("c", {t: (0.0 if i < 9 else 1.0) for i, t in enumerate(tasks())}), slices=few
        ).warnings
        == []
    )


def test_the_wrong_baseline_the_wrong_environment_or_an_unsigned_production_decision_is_refused(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="not the one the rule names"):
        decide_regression(
            make_run("c", tasks()), BASE, baseline().model_copy(update={"baseline_id": "other"}), RULE, actor="ci",
            environment="production", project_id="p", tenant_id=None, key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        )  # fmt: skip
    with pytest.raises(ValueError, match="approved in staging, so it cannot gate in production"):
        decide_regression(
            make_run("c", tasks()), BASE, baseline("staging"), RULE, actor="ci", environment="production",
            project_id="p", tenant_id=None, key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        )  # fmt: skip
    with pytest.raises(ValueError, match="must be signed"):
        gate(tmp_path, make_run("c", tasks()), key=None)
    assert (
        gate(tmp_path, make_run("c", tasks()), env="staging", key=None).signature == ""
    )  # a rehearsal needs no key


def test_a_judge_that_is_not_calibrated_cannot_gate(tmp_path: Path) -> None:
    rule = RULE.model_copy(update={"grader": "judge", "grader_version": "j1"})
    with pytest.raises(ValueError, match="no current passing calibration"):
        gate(tmp_path, make_run("c", tasks(), grader="judge", version="j1"), rule=rule)
    ok = gate(
        tmp_path, make_run("c", tasks(), grader="judge", version="j1"), base=make_run("base", tasks(), grader="judge", version="j1"),
        rule=rule, calibrated=frozenset({"j1"}),
    )  # fmt: skip
    assert ok.outcome == "pass"


def test_the_decision_is_audited_as_official_only_in_production(tmp_path: Path) -> None:
    gate(tmp_path, make_run("c", tasks()))
    gate(tmp_path, make_run("c2", tasks()), env="staging")
    assert [e.action for e in AuditLog(tmp_path / "a.jsonl").events()] == ["gate.decided", "gate.rehearsed"]


def test_new_fields_are_left_out_of_old_records_so_their_hashes_and_signatures_hold() -> None:
    assert "platform_graded" not in make_run("c", tasks(1), platform_graded=False).model_dump(mode="json")
    assert make_run("c", tasks(1)).model_dump(mode="json")["platform_graded"] is True


def test_a_retired_baseline_is_refused_by_the_decision_itself(tmp_path: Path) -> None:
    gone = Retirement(baseline_id="b1", retired_by="boss", retired_at=NOW, reason="the model changed")
    with pytest.raises(ValueError, match="was retired on 2026-12-12, so it can no longer gate"):
        decide_regression(
            make_run("c", tasks()), BASE, baseline(), RULE, actor="ci", environment="production", project_id="p",
            tenant_id=None, key=KEY, audit=AuditLog(tmp_path / "a.jsonl"), retirement=gone,
        )  # fmt: skip
    assert (
        not (tmp_path / "a.jsonl").exists() or AuditLog(tmp_path / "a.jsonl").events() == []
    )  # and nothing was recorded


ADVISORY = RegressionGateRule(
    name="smoke", suite_version="s1", baseline_id="b1", grader_version="2", threshold=0.05, advisory=True
)


def test_an_advisory_gate_reports_a_real_drop_as_a_warning_and_passes(tmp_path: Path) -> None:
    d = gate(tmp_path, make_run("c", tasks(value=0.8)), rule=ADVISORY)
    assert (d.outcome, d.reasons, d.advisory) == ("pass", [], True)
    assert (
        d.warnings
        and d.warnings[0].startswith("advisory, would block: ")
        and "dropped by -0.200" in d.warnings[0]
    )
    assert verify(d, KEY)


def test_an_advisory_gate_decides_on_runs_too_small_for_a_real_gate_and_says_so(tmp_path: Path) -> None:
    small = tasks(50)
    d = gate(tmp_path, make_run("c", tasks(50, value=0.8)), base=make_run("base", small), rule=ADVISORY)
    assert d.outcome == "pass" and d.delta and d.delta.n_tasks == 50
    assert any("underpowered, so only a signal" in w for w in d.warnings)
    assert any("would block" in w for w in d.warnings)  # the drop is still reported


def test_an_advisory_gate_reports_runs_it_cannot_compare_instead_of_blocking(tmp_path: Path) -> None:
    d = gate(tmp_path, make_run("c", tasks(), suite="s2"), rule=ADVISORY)
    assert (d.outcome, d.delta) == ("pass", None) and "run is for suite 's2'" in d.warnings[0]


def test_advisory_is_off_by_default_and_leaves_old_rule_hashes_and_decisions_unchanged(
    tmp_path: Path,
) -> None:
    assert "advisory" not in RULE.model_dump(mode="json")
    d = gate(tmp_path, make_run("c", tasks()))
    assert d.advisory is False and "advisory" not in d.model_dump(mode="json")
