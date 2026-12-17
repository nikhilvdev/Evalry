"""Rotating EVALRY_GATE_KEY: what the old key signed still verifies when it is listed as retired, and nothing else does."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from evalry.audit.chain import AuditLog
from evalry.audit.export import AuditExport, build_export, verify_export
from evalry.audit.export import signed_by as bundle_signed_by
from evalry.cli import main
from evalry.gates.hard import GateDecision, HardGateRule, decide, signed_by
from evalry.gates.keys import describe, first_match, keys_from_env
from evalry.schemas import GraderScore, RunRecord, SampleResult

NOW = datetime(2026, 11, 10, tzinfo=UTC)
OLD, NEW = b"old-key", b"new-key"


def decision(tmp_path: Path, key: bytes | None) -> GateDecision:
    record = RunRecord(
        run_id="r1", suite_version="s1", started_at=NOW,
        results=[SampleResult(
            task_id="a", task_hash="h", sample=0, generator_model="m", code="c", composite=1.0,
            scores=[GraderScore(grader="tests", grader_version="2", score=1.0)],
        )],
    )  # fmt: skip
    return decide(
        record, HardGateRule(name="g", suite_version="s1", grader_version="2"), actor="ci",
        environment="production" if key else "dev", project_id="p", key=key,
        audit=AuditLog(tmp_path / "a.jsonl"), now=NOW,
    )  # fmt: skip


def bundle(tmp_path: Path, key: bytes | None) -> AuditExport:
    log = AuditLog(tmp_path / "chain.jsonl")
    log.append("alice", "thing.done", "t", source="api", tenant_id="acme")
    return build_export("acme", log.events(), exported_by="admin", exported_at=NOW, key=key)


def test_keys_come_from_the_environment_current_first_and_blanks_are_ignored() -> None:
    assert keys_from_env({}) == []
    env = {"EVALRY_GATE_KEY": " new ", "EVALRY_GATE_KEYS_RETIRED": "old1, ,old2,"}
    assert keys_from_env(env) == [b"new", b"old1", b"old2"]
    assert keys_from_env({"EVALRY_GATE_KEYS_RETIRED": "only-old"}) == [b"only-old"]


def test_first_match_reports_the_index_and_describe_says_which_key() -> None:
    assert first_match([b"a", b"b", b"b"], lambda k: k == b"b") == 1
    assert first_match([b"a"], lambda k: False) is None and first_match([], lambda k: True) is None
    assert describe(0) == "the current key" and describe(2) == "retired key #2"


def test_a_decision_signed_before_the_rotation_verifies_only_when_the_old_key_is_listed(
    tmp_path: Path,
) -> None:
    old_decision, new_decision = decision(tmp_path, OLD), decision(tmp_path, NEW)
    assert signed_by(new_decision, [NEW, OLD]) == 0 and signed_by(old_decision, [NEW, OLD]) == 1
    assert (
        signed_by(old_decision, [NEW]) is None
    )  # the retired key was dropped: the old signature no longer counts
    assert signed_by(decision(tmp_path, None), [NEW, OLD]) is None  # an unsigned decision never verifies
    assert (
        signed_by(old_decision.model_copy(update={"actor": "mallory"}), [NEW, OLD]) is None
    )  # nor an edited one


def test_a_bundle_signed_before_the_rotation_verifies_only_when_the_old_key_is_listed(tmp_path: Path) -> None:
    old = bundle(tmp_path, OLD)
    assert verify_export(old, keys=[NEW, OLD]) == [] and bundle_signed_by(old, [NEW, OLD]) == 1
    assert any("none of the given keys" in p for p in verify_export(old, keys=[NEW]))
    assert verify_export(bundle(tmp_path, NEW), keys=[NEW, OLD]) == []


def test_decision_verify_names_the_key_and_explains_a_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "d.json"
    path.write_text(decision(tmp_path, OLD).model_dump_json())
    monkeypatch.delenv("EVALRY_GATE_KEYS_RETIRED", raising=False)
    monkeypatch.setenv("EVALRY_GATE_KEY", OLD.decode())
    assert main(["decision-verify", str(path)]) == 0
    assert "signed with the current key" in capsys.readouterr().out
    monkeypatch.setenv("EVALRY_GATE_KEY", NEW.decode())  # the server rotated
    assert main(["decision-verify", str(path)]) == 1
    assert "EVALRY_GATE_KEYS_RETIRED" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_GATE_KEYS_RETIRED", OLD.decode())
    assert main(["decision-verify", str(path)]) == 0
    assert "signed with retired key #1" in capsys.readouterr().out


def test_decision_verify_exit_codes_for_missing_key_unsigned_and_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "d.json"
    path.write_text(decision(tmp_path, None).model_dump_json())
    monkeypatch.delenv("EVALRY_GATE_KEY", raising=False)
    monkeypatch.delenv("EVALRY_GATE_KEYS_RETIRED", raising=False)
    assert main(["decision-verify", str(path)]) == 2 and "EVALRY_GATE_KEY" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_GATE_KEY", NEW.decode())
    assert main(["decision-verify", str(path)]) == 1 and "not signed" in capsys.readouterr().err
    path.write_text("{}")
    assert main(["decision-verify", str(path)]) == 2 and "cannot read" in capsys.readouterr().err


def test_audit_verify_says_which_key_signed_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "export.json"
    path.write_text(bundle(tmp_path, OLD).model_dump_json())
    monkeypatch.setenv("EVALRY_GATE_KEY", NEW.decode())
    monkeypatch.setenv("EVALRY_GATE_KEYS_RETIRED", OLD.decode())
    assert main(["audit-verify", str(path)]) == 0
    assert "signature valid (retired key #1)" in capsys.readouterr().out
    monkeypatch.delenv("EVALRY_GATE_KEYS_RETIRED")
    assert main(["audit-verify", str(path)]) == 1
    assert "none of the given keys" in capsys.readouterr().err
