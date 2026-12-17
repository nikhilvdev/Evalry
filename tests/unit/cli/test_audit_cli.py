"""evalry audit-export and audit-verify: the bundle is written once, and checked offline with exit codes a script can rely on."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from evalry.audit.chain import AuditLog
from evalry.audit.export import AuditExport, build_export
from evalry.cli import main

KEY = "server-key"


def bundle(tmp_path: Path, key: str | None = KEY) -> AuditExport:
    log = AuditLog(tmp_path / "chain.jsonl")
    for i in range(3):
        log.append("alice", "thing.done", f"t{i}", source="api", tenant_id="acme")
    return build_export(
        "acme", log.events(), exported_by="admin", exported_at=datetime(2026, 12, 1, tzinfo=UTC),
        key=key.encode() if key else None,
    )  # fmt: skip


def write(tmp_path: Path, b: AuditExport) -> Path:
    path = tmp_path / "export.json"
    path.write_text(b.model_dump_json())
    return path


def test_verify_says_what_it_checked_and_what_it_did_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    b = bundle(tmp_path)
    path = write(tmp_path, b)
    monkeypatch.delenv("EVALRY_GATE_KEY", raising=False)
    assert main(["audit-verify", str(path)]) == 0
    out = capsys.readouterr().out
    assert "intact: 3 events" in out and "signature NOT checked" in out and "head NOT pinned" in out
    monkeypatch.setenv("EVALRY_GATE_KEY", KEY)
    assert main(["audit-verify", str(path), "--expected-head", b.head]) == 0
    out = capsys.readouterr().out
    assert "signature valid" in out and "head matches the expected head" in out


def test_verify_fails_with_exit_1_on_a_forged_bundle_and_names_the_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    b = bundle(tmp_path)
    edited = b.events[0].model_copy(update={"actor": "mallory"})
    path = write(tmp_path, b.model_copy(update={"events": [edited, *b.events[1:]]}))
    monkeypatch.delenv("EVALRY_GATE_KEY", raising=False)
    assert main(["audit-verify", str(path)]) == 1
    assert "PROBLEM: event 0: content does not match its hash (edited)" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_GATE_KEY", "not-the-servers-key")
    assert main(["audit-verify", str(write(tmp_path, b))]) == 1  # untouched, but the key is wrong
    assert "signature does not match" in capsys.readouterr().err


def test_verify_exits_2_for_a_file_that_is_not_an_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    junk = tmp_path / "junk.json"
    junk.write_text('{"not": "an export"}')
    assert main(["audit-verify", str(junk)]) == 2
    assert "cannot read" in capsys.readouterr().err
    assert main(["audit-verify", str(tmp_path / "missing.json")]) == 2


def test_export_writes_the_bundle_and_never_overwrites_earlier_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    b = bundle(tmp_path)
    monkeypatch.setattr("evalry.cli.commands.audit.get_json", lambda api, path, model: b)
    out = tmp_path / "evidence.json"
    assert main(["audit-export", "--api", "https://api.example", "--out", str(out)]) == 0
    assert AuditExport.model_validate_json(out.read_text()) == b
    assert b.head in capsys.readouterr().out
    assert main(["audit-export", "--api", "https://api.example", "--out", str(out)]) == 2
    assert "exists" in capsys.readouterr().err
    assert AuditExport.model_validate_json(out.read_text()) == b  # untouched
