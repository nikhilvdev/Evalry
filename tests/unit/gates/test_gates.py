import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from evalry.audit.chain import AuditLog
from evalry.cli import main
from evalry.gates.hard import Environment, GateDecision, GateException, HardGateRule, decide, verify
from evalry.schemas import DatasetRef, GraderScore, RunRecord, SampleResult

NOW = datetime(2026, 11, 10, tzinfo=UTC)
KEY = b"test-key"
RULE = HardGateRule(name="smoke", suite_version="s1", grader_version="2")


def result(
    task: str, score: float = 1.0, isolation: Literal["rpc", "inprocess"] | None = "rpc", version: str = "2"
) -> SampleResult:
    return SampleResult(
        task_id=task, task_hash="h", sample=0, generator_model="m", code="c", composite=score,
        scores=[GraderScore(grader="tests", grader_version=version, score=score)], isolation=isolation,
    )  # fmt: skip


def run(*results: SampleResult, suite: str = "s1") -> RunRecord:
    return RunRecord(run_id="r1", suite_version=suite, started_at=NOW, results=list(results))


def go(
    tmp_path: Path,
    record: RunRecord,
    rule: HardGateRule = RULE,
    *,
    key: bytes | None = KEY,
    environment: Environment = "production",
    exceptions: list[GateException] | None = None,
) -> tuple[GateDecision, AuditLog]:
    audit = AuditLog(tmp_path / "audit.jsonl")
    d = decide(
        record, rule, actor="ci", environment=environment, project_id="p", key=key, audit=audit,
        exceptions=exceptions, now=NOW,
    )  # fmt: skip
    return d, audit


def test_all_pass_is_signed_and_audited(tmp_path: Path) -> None:
    d, audit = go(tmp_path, run(result("a"), result("b")))
    assert (d.outcome, d.pass_rate, d.reasons) == ("pass", 1.0, [])
    assert verify(d, KEY) and not verify(d, b"other")
    assert verify(d.model_copy(update={"outcome": "pass"}), KEY)
    assert not verify(d.model_copy(update={"outcome": "block"}), KEY)
    ev = audit.events()
    assert (
        [e.action for e in ev] == ["gate.decided"]
        and ev[0].details["outcome"] == "pass"
        and audit.verify() == []
    )


def test_failing_sample_blocks_and_names_the_task(tmp_path: Path) -> None:
    d, _ = go(tmp_path, run(result("a"), result("b", 0.0)))
    assert d.outcome == "block" and "['b']" in d.reasons[0]


def test_pass_rate_threshold(tmp_path: Path) -> None:
    rule = RULE.model_copy(update={"min_pass_rate": 0.5})
    assert go(tmp_path, run(result("a"), result("b", 0.0)), rule)[0].outcome == "pass"


def test_wrong_suite_version_blocks(tmp_path: Path) -> None:
    d, _ = go(tmp_path, run(result("a"), suite="latest"))
    assert d.outcome == "block" and "approved suite 's1'" in d.reasons[0]


def test_inprocess_or_unrecorded_isolation_cannot_gate(tmp_path: Path) -> None:
    for iso in ("inprocess", None):
        d, _ = go(tmp_path, run(result("a", isolation=iso)))
        assert d.outcome == "block" and "require isolation 'rpc'" in d.reasons[0]


def test_other_grader_version_does_not_count(tmp_path: Path) -> None:
    assert go(tmp_path, run(result("a", version="1")))[0].outcome == "block"


def test_empty_run_and_missing_required_task_block(tmp_path: Path) -> None:
    assert go(tmp_path, run())[0].outcome == "block"
    rule = RULE.model_copy(update={"required_tasks": ["a", "z"]})
    d, _ = go(tmp_path, run(result("a")), rule)
    assert d.outcome == "block" and "['z']" in d.reasons[0]


def exception(task: str = "b", days: int = 7) -> GateException:
    return GateException(
        task_id=task,
        approver="dana",
        reason="flaky upstream, ticket 42",
        expires_at=NOW + timedelta(days=days),
    )


def test_exception_waives_one_task_and_is_logged(tmp_path: Path) -> None:
    d, audit = go(tmp_path, run(result("a"), result("b", 0.0)), exceptions=[exception()])
    assert d.outcome == "pass" and [w.approver for w in d.waived] == ["dana"]
    applied = [e for e in audit.events() if e.action == "gate.exception.applied"]
    assert (
        len(applied) == 1
        and applied[0].actor == "dana"
        and applied[0].details["decision_id"] == d.decision_id
    )


def test_expired_or_wrong_task_exception_does_not_help(tmp_path: Path) -> None:
    assert (
        go(tmp_path, run(result("a"), result("b", 0.0)), exceptions=[exception(days=-1)])[0].outcome
        == "block"
    )
    assert (
        go(tmp_path, run(result("a"), result("b", 0.0)), exceptions=[exception(task="a")])[0].outcome
        == "block"
    )


def test_everything_waived_is_not_a_pass(tmp_path: Path) -> None:
    d, _ = go(tmp_path, run(result("b", 0.0)), exceptions=[exception()])
    assert d.outcome == "block" and "nothing was actually gated" in d.reasons[0]


def test_exception_cannot_waive_isolation(tmp_path: Path) -> None:
    d, _ = go(tmp_path, run(result("b", 0.0, isolation="inprocess")), exceptions=[exception()])
    assert d.outcome == "block"


def test_production_requires_a_key_and_other_environments_are_rehearsals(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be signed"):
        go(tmp_path, run(result("a")), key=None)
    d, audit = go(tmp_path, run(result("a")), key=None, environment="staging")
    assert d.signature == "" and audit.events()[0].action == "gate.rehearsed"


def test_cli_gate_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_file = tmp_path / "run.json"
    run_file.write_text(run(result("a"), result("b", 0.0)).model_dump_json())
    rule = tmp_path / "rule.yaml"
    rule.write_text("name: smoke\nsuite_version: s1\ngrader_version: '2'\n")
    args = [
        "gate",
        str(run_file),
        "--rule",
        str(rule),
        "--audit-log",
        str(tmp_path / "a.jsonl"),
        "--environment",
        "production",
        "--out",
        str(tmp_path / "d.json"),
    ]
    monkeypatch.delenv("EVALRY_GATE_KEY", raising=False)
    assert main(args) == 2 and "must be signed" in capsys.readouterr().err
    monkeypatch.setitem(os.environ, "EVALRY_GATE_KEY", "k")
    assert main(args) == 1 and "BLOCK" in capsys.readouterr().out
    exc = tmp_path / "exc.yaml"
    exc.write_text(
        f"- task_id: b\n  approver: dana\n  reason: known flake\n  expires_at: '{(datetime.now(UTC) + timedelta(days=3)).isoformat()}'\n"
    )
    assert main([*args, "--exceptions", str(exc)]) == 0
    assert (tmp_path / "d.json").exists() and AuditLog(tmp_path / "a.jsonl").verify() == []


def test_exceptions_are_refused_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVALRY_ALLOW_GATE_EXCEPTIONS")
    with pytest.raises(ValueError, match="no bypass"):
        go(tmp_path, run(result("a"), result("b", 0.0)), exceptions=[exception("b")])
    d, _ = go(
        tmp_path, run(result("a"), result("b", 0.0))
    )  # without exceptions the gate still decides (and fails)
    assert d.outcome == "block"


# --- gates that pin a dataset -------------------------------------------------------------------------------------------

PIN = DatasetRef(dataset_id="ds", version="v1", content_hash="a" * 64)
PINNED = HardGateRule(name="smoke", suite_version="s1", grader_version="2", dataset=PIN)


def declared(dataset: DatasetRef | None) -> RunRecord:
    return run(result("a")).model_copy(update={"dataset": dataset})


def pinned(tmp_path: Path, record: RunRecord, approved: str | None) -> GateDecision:
    return decide(
        record, PINNED, actor="ci", environment="production", project_id="p", key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        now=NOW, approved_dataset_hash=approved,
    )  # fmt: skip


def test_a_pinned_dataset_passes_only_for_a_run_that_declared_it(tmp_path: Path) -> None:
    ok = pinned(tmp_path, declared(PIN), PIN.content_hash)
    assert (ok.outcome, ok.dataset) == ("pass", PIN) and verify(ok, KEY)
    for wrong in (
        None,
        PIN.model_copy(update={"version": "v2"}),
        PIN.model_copy(update={"content_hash": "b" * 64}),
    ):
        d = pinned(tmp_path, declared(wrong), PIN.content_hash)
        assert d.outcome == "block" and "run declared" in d.reasons[0], d.reasons


def test_a_pin_the_registry_does_not_confirm_is_refused_whoever_calls(tmp_path: Path) -> None:
    for approved in (None, "b" * 64):  # not looked up, or approved with different content
        with pytest.raises(ValueError, match="not approved with the hash this rule pins"):
            pinned(tmp_path, declared(PIN), approved)


def test_records_without_a_dataset_serialise_and_sign_exactly_as_before(tmp_path: Path) -> None:
    d, _ = go(tmp_path, run(result("a")))
    assert d.dataset is None and "dataset" not in d.model_dump(mode="json")
    assert "dataset" not in RULE.model_dump(mode="json") and "dataset" not in run(result("a")).model_dump(
        mode="json"
    )
    assert "dataset" in PINNED.model_dump(mode="json")
    # A decision stored before the field existed still verifies after a round trip through the current model.
    again = GateDecision.model_validate_json(d.model_dump_json())
    assert again == d and verify(again, KEY)
    assert d.rule_hash == hashlib.sha256(RULE.model_dump_json().encode()).hexdigest()
    assert (
        pinned(tmp_path, declared(PIN), PIN.content_hash).rule_hash != d.rule_hash
    )  # a pin changes the rule


def covering(
    tmp_path: Path, graded: list[str], expected: list[str] | None, *, required: bool = True
) -> GateDecision:
    rule = PINNED.model_copy(update={"require_held_out": required})
    record = declared(PIN).model_copy(
        update={"held_out": graded, "results": [result("a"), *[result(t) for t in graded]]}
    )
    return decide(
        record, rule, actor="ci", environment="production", project_id="p", key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        now=NOW, approved_dataset_hash=PIN.content_hash, expected_held_out=expected,
    )  # fmt: skip


def test_held_out_coverage_must_include_every_expected_task(tmp_path: Path) -> None:
    ok = covering(tmp_path, ["h1", "h2"], ["h1", "h2"])
    assert (ok.outcome, ok.held_out_graded) == ("pass", 2) and verify(ok, KEY)
    short = covering(tmp_path, ["h1"], ["h1", "h2"])
    assert short.outcome == "block" and short.reasons == [
        "held-out tasks required by the gate were not graded in this run: ['h2']"
    ]
    assert covering(tmp_path, [], ["h1"]).outcome == "block"
    assert covering(tmp_path, ["h1", "extra"], ["h1"]).outcome == "pass"  # more than required is fine


def test_a_run_must_have_results_for_the_tasks_it_says_it_graded(tmp_path: Path) -> None:
    rule = PINNED.model_copy(update={"require_held_out": True})
    lying = declared(PIN).model_copy(update={"held_out": ["h1"]})  # claims h1 but has no result for it
    d = decide(
        lying, rule, actor="ci", environment="production", project_id="p", key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        now=NOW, approved_dataset_hash=PIN.content_hash, expected_held_out=["h1"],
    )  # fmt: skip
    assert d.outcome == "block" and "['h1']" in d.reasons[0]


def test_nothing_expected_or_not_looked_up_is_refused_not_assumed(tmp_path: Path) -> None:
    expected: list[str] | None
    for expected in (None, []):
        with pytest.raises(ValueError, match="lists no gradable held-out task"):
            covering(tmp_path, ["h1"], expected)
    with pytest.raises(ValueError, match="needs `dataset`"):
        HardGateRule(name="g", suite_version="s1", grader_version="2", require_held_out=True)


def test_records_that_do_not_use_held_out_coverage_serialise_exactly_as_before(tmp_path: Path) -> None:
    assert "require_held_out" not in PINNED.model_dump(mode="json") and "held_out" not in declared(
        PIN
    ).model_dump(mode="json")
    d = pinned(tmp_path, declared(PIN), PIN.content_hash)
    assert d.held_out_graded is None and "held_out_graded" not in d.model_dump(mode="json") and verify(d, KEY)
    assert "require_held_out" in PINNED.model_copy(update={"require_held_out": True}).model_dump(mode="json")


def sampled(tmp_path: Path, samples: dict[str, list[int]], needed: int | None) -> GateDecision:
    rule = PINNED.model_copy(update={"require_held_out": True, "min_held_out_samples": needed})
    rows = [result(t).model_copy(update={"sample": n}) for t, ns in samples.items() for n in ns]
    record = declared(PIN).model_copy(update={"held_out": list(samples), "results": [result("a"), *rows]})
    return decide(
        record, rule, actor="ci", environment="production", project_id="p", key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        now=NOW, approved_dataset_hash=PIN.content_hash, expected_held_out=list(samples),
    )  # fmt: skip


def test_every_required_held_out_task_needs_the_minimum_number_of_distinct_samples(tmp_path: Path) -> None:
    assert sampled(tmp_path, {"h1": [0, 1, 2], "h2": [0, 1, 2]}, 3).outcome == "pass"
    thin = sampled(tmp_path, {"h1": [0, 1, 2], "h2": [0, 1]}, 3)
    assert thin.outcome == "block"
    assert thin.reasons == [
        "held-out tasks graded fewer times than the gate requires (graded/required): {'h2': '2/3'}"
    ]
    assert sampled(tmp_path, {"h1": [0]}, None).outcome == "pass"  # unset: one result is enough, as before


def test_a_result_repeated_in_a_record_does_not_count_as_more_samples(tmp_path: Path) -> None:
    d = sampled(tmp_path, {"h1": [0, 0, 0]}, 2)
    assert d.outcome == "block" and "{'h1': '1/2'}" in d.reasons[0]


def test_the_sample_minimum_needs_the_coverage_requirement_and_is_omitted_while_unset() -> None:
    with pytest.raises(ValueError, match="need require_held_out"):
        HardGateRule(name="g", suite_version="s1", grader_version="2", dataset=PIN, min_held_out_samples=2)
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        HardGateRule(
            name="g",
            suite_version="s1",
            grader_version="2",
            dataset=PIN,
            require_held_out=True,
            min_held_out_samples=0,
        )
    covered = PINNED.model_copy(update={"require_held_out": True})
    assert "min_held_out_samples" not in covered.model_dump(mode="json")
    assert (
        covered.model_copy(update={"min_held_out_samples": 3}).model_dump(mode="json")["min_held_out_samples"]
        == 3
    )


def per_task(
    tmp_path: Path, samples: dict[str, list[int]], by_task: dict[str, int], general: int | None = None
) -> GateDecision:
    rule = PINNED.model_copy(
        update={
            "require_held_out": True,
            "min_held_out_samples": general,
            "held_out_samples_by_task": by_task,
        }
    )
    rows = [result(t).model_copy(update={"sample": n}) for t, ns in samples.items() for n in ns]
    record = declared(PIN).model_copy(update={"held_out": list(samples), "results": [result("a"), *rows]})
    return decide(
        record, rule, actor="ci", environment="production", project_id="p", key=KEY, audit=AuditLog(tmp_path / "a.jsonl"),
        now=NOW, approved_dataset_hash=PIN.content_hash, expected_held_out=["h1", "h2"],
    )  # fmt: skip


def test_a_per_task_minimum_replaces_the_general_one_for_that_task_only(tmp_path: Path) -> None:
    both = {"h1": [0, 1, 2, 3, 4], "h2": [0]}
    assert per_task(tmp_path, both, {"h1": 5}).outcome == "pass"  # h2 falls back to one sample
    d = per_task(tmp_path, both, {"h1": 5}, general=2)  # the general minimum still applies to h2
    assert d.outcome == "block" and d.reasons == [
        "held-out tasks graded fewer times than the gate requires (graded/required): {'h2': '1/2'}"
    ]
    lower = per_task(
        tmp_path, {"h1": [0, 1, 2], "h2": [0, 1, 2]}, {"h2": 1}, general=3
    )  # a task can need fewer too
    assert lower.outcome == "pass"
    harder = per_task(tmp_path, {"h1": [0, 1, 2], "h2": [0, 1, 2]}, {"h2": 4}, general=3)
    assert harder.reasons[0].endswith("{'h2': '3/4'}")


def test_a_minimum_for_a_task_that_is_not_required_is_refused_not_ignored(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"names \['typo'\]"):
        per_task(tmp_path, {"h1": [0], "h2": [0]}, {"typo": 3})


def test_per_task_minimums_need_the_requirement_and_are_omitted_while_empty() -> None:
    with pytest.raises(ValueError, match="need require_held_out"):
        HardGateRule(
            name="g", suite_version="s1", grader_version="2", dataset=PIN, held_out_samples_by_task={"h": 2}
        )
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        HardGateRule(
            name="g", suite_version="s1", grader_version="2", dataset=PIN, require_held_out=True,
            held_out_samples_by_task={"h": 0},
        )  # fmt: skip
    covered = PINNED.model_copy(update={"require_held_out": True})
    assert "held_out_samples_by_task" not in covered.model_dump(mode="json")
    assert covered.model_copy(update={"held_out_samples_by_task": {"h": 2}}).model_dump(mode="json")[
        "held_out_samples_by_task"
    ] == {"h": 2}


def test_the_gate_checks_the_selected_tasks_not_every_held_out_task(tmp_path: Path) -> None:
    # The service narrows ``expected_held_out`` to the tagged tasks; the run graded h2 only, which is not what was required.
    d = covering(tmp_path, ["h2"], ["h1"])
    assert d.outcome == "block" and d.reasons == [
        "held-out tasks required by the gate were not graded in this run: ['h1']"
    ]
    assert (
        covering(tmp_path, ["h1", "h2"], ["h1"]).held_out_graded == 1
    )  # the other task is in the run but not required


def test_held_out_tags_need_the_requirement_and_are_omitted_while_empty() -> None:
    with pytest.raises(ValueError, match="need require_held_out"):
        HardGateRule(
            name="g", suite_version="s1", grader_version="2", dataset=PIN, held_out_tags=["security"]
        )
    covered = PINNED.model_copy(update={"require_held_out": True})
    assert "held_out_tags" not in covered.model_dump(mode="json")
    assert covered.model_copy(update={"held_out_tags": ["security"]}).model_dump(mode="json")[
        "held_out_tags"
    ] == ["security"]
