"""Grading leaves one record per grade, built to tell apart two runs of the same solution that scored differently (plan §19).

The records carry hashes, sizes, timings and exit codes. They never carry the solution, the hidden tests or the sandbox's
output, because stderr can quote a hidden test."""

import json
from pathlib import Path
from typing import Any

import pytest

from evalry.graders.cache import GradeCache
from evalry.log import get_logger
from evalry.runner.sandbox import SandboxResult
from evalry.scheduler.engine import grade
from evalry.schemas import Task

SECRET_TESTS = "assert f() == 'HIDDEN-TEST-SECRET'"
SECRET_CODE = "def f(): return 'CANDIDATE-CODE-SECRET'"
SECRET_ERR = "AssertionError: 'HIDDEN-TEST-SECRET' != 'STDERR-SECRET'"
TASK = Task(id="t1", language="python", prompt="Write f().", tests=SECRET_TESTS)


def output(capfd: pytest.CaptureFixture[str]) -> str:
    get_logger("test").flush()  # LogQuill writes asynchronously
    return capfd.readouterr().out


def records(capfd: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    out = output(capfd)
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def meta(record: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = record.get("meta", record)
    return fields


def fake_sandbox(monkeypatch: pytest.MonkeyPatch, result: SandboxResult) -> None:
    monkeypatch.setattr("evalry.graders.python_tests.run_python_tests_rpc", lambda *a, **k: result)


def test_a_grade_records_what_is_needed_to_compare_two_runs_and_nothing_secret(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    fake_sandbox(monkeypatch, SandboxResult(1, "", SECRET_ERR, False))
    grade(TASK, SECRET_CODE)
    out = output(capfd)
    for secret in ("HIDDEN-TEST-SECRET", "CANDIDATE-CODE-SECRET", "STDERR-SECRET"):
        assert secret not in out
    recs = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
    verdict = next(r for r in recs if r["message"] == "sandbox verdict")
    graded = next(r for r in recs if r["message"] == "graded")
    assert (meta(verdict)["exit_code"], meta(verdict)["timed_out"], meta(verdict)["stderr_bytes"]) == (
        1,
        False,
        len(SECRET_ERR),
    )
    assert len(meta(verdict)["stderr_sha256"]) == 16 and len(meta(verdict)["tests_sha256"]) == 16
    m = meta(graded)
    assert (m["task_id"], m["score"], m["cached"], m["isolation"]) == ("t1", 0.0, False, "rpc")
    assert (
        len(m["code_sha256"]) == 64
        and {"image", "seed", "timeout_s", "wall_s", "load_1m", "cache_key"} <= m.keys()
    )


def test_the_same_output_gives_the_same_hash_and_different_output_a_different_one(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    hashes = []
    for err in ("boom", "boom", "bang"):
        fake_sandbox(monkeypatch, SandboxResult(1, "", err, False))
        grade(TASK, SECRET_CODE)
        recs = records(capfd)
        hashes.append(next(r for r in recs if r["message"] == "sandbox verdict"))
    first, again, other = (meta(h)["stderr_sha256"] for h in hashes)
    assert first == again != other


def test_a_cache_hit_is_recorded_as_one_so_a_stale_score_can_be_ruled_in_or_out(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_sandbox(monkeypatch, SandboxResult(0, "", "", False))
    cache = GradeCache(tmp_path / "c")
    grade(TASK, SECRET_CODE, cache=cache)
    output(capfd)
    grade(TASK, SECRET_CODE, cache=cache)
    recs = records(capfd)
    assert [meta(r)["cached"] for r in recs if r["message"] == "graded"] == [True]
    assert not [r for r in recs if r["message"] == "sandbox verdict"]  # the sandbox did not run
