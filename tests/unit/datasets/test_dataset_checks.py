from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from evalry import datasets as ds
from evalry.datasets import checks as dc

NOW = datetime(2026, 12, 12, tzinfo=UTC)
CFG = dc.CheckConfig()


_CODE_KEYS = {"prompt", "tests", "reference", "stub", "language"}


def item(
    id: str,
    split: ds.Split = "dev",
    synthetic: bool = True,
    licence: str = "MIT",
    **content: Any,
) -> ds.DatasetItem:
    """A code task when the keywords are code-task fields, a labelled text for prompt+label, otherwise custom data."""
    keys = set(content)
    if keys and keys <= _CODE_KEYS:
        typed: dict[str, Any] = {"kind": "code_task", **content}
    elif keys == {"prompt", "label"}:
        typed = {"kind": "text_label", **content}
    else:
        typed = {"kind": "custom", "data": content}
    return ds.DatasetItem.model_validate({
        "id": id, "content": typed, "split": split,
        "provenance": {
            "source": "s", "author": "a", "licence": licence, "created": date(2026, 12, 1), "synthetic": synthetic,
        },
    })  # fmt: skip


def ver(*items: ds.DatasetItem) -> ds.DatasetVersion:
    return ds.DatasetVersion(
        dataset_id="ds", version="v1", items=list(items), created_by="alice", created_at=NOW
    )


def result(report: dc.CheckReport, check: dc.CheckId) -> dc.CheckResult:
    return next(r for r in report.results if r.check == check)


def messages(r: dc.CheckResult) -> list[str]:
    return [f"{f.item_id}: {f.message}" for f in r.findings]


# -- schema ---------------------------------------------------------------------------------------------------------------


def test_schema_flags_what_the_content_models_cannot_express() -> None:
    r = dc.check_schema(
        ver(
            item("ok", prompt="write fizzbuzz"), item("blank", prompt="   "), item("nul", prompt="a\x00b"),
            item("nul2", nested={"deep": ["x\x00y"]}), item("big", note="x" * 300_000),
            item("blanklabel", prompt="  ", label="x"),
        ),
        CFG,
    )  # fmt: skip
    assert r.status == "failed"
    flagged = {f.item_id for f in r.findings if f.severity == "error"}
    assert flagged == {"blank", "nul", "nul2", "big", "blanklabel"}


def test_schema_warns_about_an_unknown_licence_on_real_data_but_does_not_fail() -> None:
    r = dc.check_schema(ver(item("a", synthetic=False, licence="unknown", prompt="p")), CFG)
    assert r.status == "passed" and [f.severity for f in r.findings] == ["warning"]
    assert dc.check_schema(ver(item("a", synthetic=True, licence="unknown", prompt="p")), CFG).findings == []


# -- duplicates -----------------------------------------------------------------------------------------------------------

LONG = " ".join(f"word{i}" for i in range(100))


def test_exact_duplicates_are_errors_even_with_different_case_and_spacing() -> None:
    r = dc.check_duplicates(
        ver(item("a", prompt="Hello   World foo"), item("b", prompt="hello world\nFOO")), CFG
    )
    assert r.status == "failed" and messages(r) == ["b: identical to item a"]


def test_near_duplicates_are_warnings_and_distinct_items_are_clean() -> None:
    near = LONG.replace("word50", "changed")
    r = dc.check_duplicates(
        ver(item("a", prompt=LONG), item("b", prompt=near), item("c", prompt="something else entirely")), CFG
    )
    assert r.status == "passed" and [f.severity for f in r.findings] == ["warning"]
    assert "overlap with item a" in r.findings[0].message


def test_a_held_out_item_that_overlaps_a_visible_one_is_an_error_without_quoting_either() -> None:
    held = item("h1", "held_out", prompt=LONG.replace("word50", "x"))
    r = dc.check_duplicates(ver(item("dev1", prompt=LONG), held), CFG)
    assert r.status == "failed" and "held out" in r.findings[0].message
    assert "word1" not in r.model_dump_json()
    two_held = dc.check_duplicates(
        ver(item("h1", "held_out", prompt=LONG), item("h2", "held_out", prompt=LONG.replace("word50", "x"))),
        CFG,
    )
    assert two_held.status == "passed"  # both held out: not a leak, only a warning


def test_items_without_any_text_are_not_called_duplicates_of_each_other() -> None:
    assert dc.check_duplicates(ver(item("a", n=1), item("b", n=2)), CFG).findings == []


def test_text_in_nested_content_counts() -> None:
    a = item("a", prompt="p", extra={"notes": ["same long text here", "and more of it"]})
    b = item("b", prompt="p", extra={"notes": ["same long text here", "and more of it"]})
    assert dc.check_duplicates(ver(a, b), CFG).status == "failed"


# -- secrets and PII ------------------------------------------------------------------------------------------------------

SECRETS = {
    "AWS access key": "AKIA" + "IOSFODNN7EXAMPLE",
    "GitHub token": "ghp_" + "a1B2c3D4" * 5,
    "Slack token": "xoxb-" + "1234567890-abcdefgh",
    "API key (sk-)": "sk-" + "abcDEF123456" * 2,
    "JWT": "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl",
    "private key block": "-----BEGIN RSA PRIVATE KEY-----",
}


@pytest.mark.parametrize(("kind", "value"), SECRETS.items())
def test_each_kind_of_secret_is_an_error_and_its_value_is_never_reported(kind: str, value: str) -> None:
    r = dc.check_secrets_pii(ver(item("a", prompt=f"line one\nuse {value} here")), CFG)
    assert r.status == "failed" and r.findings[0].message == f"{kind} in content.prompt, line 2"
    assert value not in r.model_dump_json()


def test_pii_numbers_are_checked_for_validity() -> None:
    ok = dc.check_secrets_pii(
        ver(item("ssn", prompt="id 123-45-6789"), item("card", prompt="pay 4111 1111 1111 1111")), CFG
    )
    assert {f.item_id for f in ok.findings} == {"ssn", "card"} and ok.status == "failed"
    clean = dc.check_secrets_pii(
        ver(
            item("a", prompt="not an ssn 000-12-3456 or 123-45-67890"),
            item("b", prompt="order 4111 1111 1111 1112"),
        ),
        CFG,
    )
    assert clean.findings == []  # invalid SSN shapes and a number that fails the Luhn check are not flagged


def test_email_severity_depends_on_provenance_and_example_domains_are_ignored() -> None:
    real = dc.check_secrets_pii(ver(item("a", synthetic=False, prompt="mail jane.doe@corp-mail.io")), CFG)
    synth = dc.check_secrets_pii(ver(item("a", synthetic=True, prompt="mail jane.doe@corp-mail.io")), CFG)
    assert real.status == "failed" and synth.status == "passed" and synth.findings[0].severity == "warning"
    ignored = dc.check_secrets_pii(
        ver(item("a", prompt="a@example.com b@example.org c@host.test d@localhost e@x.invalid")), CFG
    )
    assert ignored.findings == []


def test_phone_numbers_warn_and_secret_looking_assignments_warn() -> None:
    r = dc.check_secrets_pii(
        ver(item("a", prompt='call 415-555-0134 then password = "hunter2hunter2hunter2"')), CFG
    )
    kinds = sorted(f.message.split(" in ")[0] for f in r.findings)
    assert r.status == "passed" and kinds == ["phone number", "possible hard-coded secret"]


def test_secrets_are_found_in_nested_values_and_every_item_is_scanned() -> None:
    value = SECRETS["AWS access key"]
    r = dc.check_secrets_pii(
        ver(
            item("a", prompt="p", extra={"files": [{"body": f"key={value}"}]}),
            item("b", prompt="p", tests=f"x = '{value}'"),
        ),
        CFG,
    )
    assert messages(r) == [
        "a: AWS access key in content.data.extra.files[0].body, line 1",
        "b: AWS access key in content.tests, line 1",
    ]


def test_clean_text_has_no_findings() -> None:
    clean = item("a", prompt="Write a function that adds two numbers.", tests="assert add(1, 2) == 3")
    assert dc.check_secrets_pii(ver(clean), CFG).findings == []


# -- label consistency ----------------------------------------------------------------------------------------------------


def test_label_consistency_is_not_applicable_without_labels() -> None:
    assert dc.check_label_consistency(ver(item("a", prompt="p")), CFG).status == "not_applicable"


def test_near_identical_items_with_different_labels_conflict_and_same_labels_do_not() -> None:
    near = LONG.replace("word50", "x")
    conflict = dc.check_label_consistency(
        ver(item("a", prompt=LONG, label="safe"), item("b", prompt=near, label="unsafe")), CFG
    )
    assert conflict.status == "failed" and "labelled differently" in conflict.findings[0].message
    agree = dc.check_label_consistency(
        ver(item("a", prompt=LONG, label="safe"), item("b", prompt=near, label="safe")), CFG
    )
    assert agree.status == "passed"
    apart = dc.check_label_consistency(
        ver(item("a", prompt=LONG, label="safe"), item("b", prompt="different", label="unsafe")), CFG
    )
    assert apart.status == "passed"


# -- reference validation -------------------------------------------------------------------------------------------------


def fake_runner(code: str, tests: str) -> bool:
    return "BUG" not in code


def task(id: str, ref: str | None = "return 1", stub: str | None = "BUG") -> ds.DatasetItem:
    content: dict[str, Any] = {"prompt": f"task {id}", "tests": "assert True"}
    if ref is not None:
        content["reference"] = ref
    if stub is not None:
        content["stub"] = stub
    return item(id, **content)


def test_reference_validation_is_not_applicable_without_tests_and_not_run_without_a_runner() -> None:
    cfg = dc.CheckConfig(runner=fake_runner)
    assert dc.check_reference_validation(ver(item("a", prompt="p")), cfg).status == "not_applicable"
    r = dc.check_reference_validation(ver(task("a")), CFG)
    assert r.status == "not_run" and "sandbox" in r.reason


def test_a_passing_reference_and_a_failing_stub_is_a_valid_task() -> None:
    assert (
        dc.check_reference_validation(ver(task("a")), dc.CheckConfig(runner=fake_runner)).status == "passed"
    )


def test_a_failing_reference_and_a_passing_stub_are_errors() -> None:
    cfg = dc.CheckConfig(runner=fake_runner)
    bad_ref = dc.check_reference_validation(ver(task("a", ref="BUG")), cfg)
    assert messages(bad_ref) == ["a: the reference solution fails its own tests"]
    weak_tests = dc.check_reference_validation(ver(task("b", stub="return 2")), cfg)
    assert messages(weak_tests) == ["b: the stub passes the tests, so the tests do not check anything"]


def test_tests_without_a_reference_warn_and_a_task_without_a_stub_only_needs_its_reference() -> None:
    cfg = dc.CheckConfig(runner=fake_runner)
    r = dc.check_reference_validation(ver(task("a", ref=None), task("b", stub=None)), cfg)
    assert (
        r.status == "passed"
        and [f.item_id for f in r.findings] == ["a"]
        and r.findings[0].severity == "warning"
    )


def test_a_runner_that_crashes_becomes_a_finding_not_a_pass_or_an_exception() -> None:
    def boom(code: str, tests: str) -> bool:
        raise RuntimeError("docker is down")

    r = dc.check_reference_validation(ver(task("a")), dc.CheckConfig(runner=boom))
    assert r.status == "failed" and "could not run" in r.findings[0].message
    assert "docker is down" not in r.model_dump_json()


# -- contamination --------------------------------------------------------------------------------------------------------

KNOWN = "write a function that returns the sum of all even numbers in a list of integers and ignores negative values"


def test_contamination_is_not_run_without_a_corpus() -> None:
    r = dc.check_contamination(ver(item("a", prompt=KNOWN)), CFG)
    assert r.status == "not_run" and "EVALRY_CONTAMINATION_CORPUS" in r.reason


def test_an_item_copied_from_a_known_source_is_flagged_and_others_are_not() -> None:
    cfg = dc.CheckConfig(contamination_corpus=(("humaneval-like", KNOWN + " and returns zero otherwise"),))
    fresh = "design a rate limiter with a sliding window and tests"
    r = dc.check_contamination(
        ver(item("copy", prompt=KNOWN), item("fresh", prompt=fresh), item("tiny", prompt="sum")), cfg
    )
    assert r.status == "failed" and [f.item_id for f in r.findings] == ["copy"]
    assert "'humaneval-like'" in r.findings[0].message


def test_load_corpus_reads_jsonl_and_names_the_bad_line(tmp_path: Path) -> None:
    ok = tmp_path / "ok.jsonl"
    ok.write_text('{"source": "a", "text": "one"}\n\n{"source": "b", "text": "two"}\n')
    assert dc.load_corpus(ok) == (("a", "one"), ("b", "two"))
    cases = (
        ('{"source": "a"}', "line 1"),
        ('{"source": "a", "text": "x"}\nnot json', "line 2"),
        ('{"source": 1, "text": 2}', "line 1"),
    )
    for body, where in cases:
        bad = tmp_path / "bad.jsonl"
        bad.write_text(body)
        with pytest.raises(ValueError, match=where):
            dc.load_corpus(bad)


# -- the report -----------------------------------------------------------------------------------------------------------


def test_run_checks_reports_every_check_and_a_clean_version_has_no_blockers() -> None:
    v = ver(item("a", prompt="p one"), item("b", "validation", prompt="p two"))
    report = dc.run_checks(v, now=NOW)
    assert [r.check for r in report.results] == [
        "schema", "duplicates", "secrets_pii", "label_consistency", "reference_validation", "contamination",
        "drift_saturation",
    ]  # fmt: skip
    assert report.ran_at == NOW and report.content_hash == v.content_hash
    assert report.blockers() == [] and report.errors() == []
    assert (
        result(report, "contamination").status == "not_run"
        and result(report, "drift_saturation").status == "not_run"
    )


def test_blockers_name_failed_and_required_unrun_checks_but_not_warnings_or_optional_gaps() -> None:
    bad = dc.run_checks(ver(item("a", prompt="key " + SECRETS["AWS access key"], tests="assert 1")))
    assert bad.blockers() == [
        "secrets_pii failed with 1 error",
        (
            "reference_validation did not run: a worker with the sandbox runs it (evalry dataset-validate); "
            "the version cannot be approved until it has"
        ),
    ]
    warned = dc.run_checks(ver(item("a", synthetic=False, licence="unknown", prompt="p")))
    assert warned.errors() == [] and warned.blockers() == []


def test_the_checks_never_raise_on_odd_content() -> None:
    odd = ver(
        item("a", prompt="p", nested={"k": [None, 1, {"z": "text"}], "n": None}),
        item("b", weird=[[[]]]),
        item("c", prompt="é" * 50),
    )
    report = dc.run_checks(odd)
    assert result(report, "schema").findings == [] and report.blockers() == []
