"""Worker attestation: a held-out result is signed by the worker that graded it and checked against registered public keys (plan §5)."""

from pathlib import Path

import pytest

from evalry.gates.attestation import WorkerKeys, WorkerSigner, check_worker_id, new_keypair
from evalry.schemas import DatasetRef, GraderScore, RunRecord, SampleResult
from tests.helpers.regression_runs import NOW

DS = DatasetRef(dataset_id="d", version="v1", content_hash="a" * 64)


def result(task: str = "h", score: float = 1.0, code: str = "return 1") -> SampleResult:
    return SampleResult(
        task_id=task, task_hash="t", sample=0, generator_model="m", code=code, composite=score,
        scores=[GraderScore(grader="tests", grader_version="2", score=score)],
    )  # fmt: skip


@pytest.fixture
def keys(tmp_path: Path) -> tuple[WorkerKeys, WorkerSigner]:
    private, public = new_keypair()
    (tmp_path / "w1.pem").write_bytes(public)
    return WorkerKeys(tmp_path), WorkerSigner("w1", private)


def test_a_signed_result_verifies_and_serialises_without_the_key(
    keys: tuple[WorkerKeys, WorkerSigner],
) -> None:
    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    assert registry.verify(signed, run_id="r1", dataset=DS)
    assert signed.attestation and signed.attestation.worker_id == "w1"
    assert "attestation" not in result().model_dump(mode="json")  # old records serialise as before


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: r.model_copy(update={"composite": 0.0}),
        lambda r: r.model_copy(update={"code": "return 2"}),
        lambda r: r.model_copy(update={"sample": 1}),
        lambda r: r.model_copy(update={"task_id": "other"}),
        lambda r: r.model_copy(
            update={"scores": [GraderScore(grader="tests", grader_version="2", score=0.5)]}
        ),
    ],
)
def test_changing_anything_the_worker_signed_breaks_the_signature(
    keys: tuple[WorkerKeys, WorkerSigner], tamper: object
) -> None:
    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    assert not registry.verify(tamper(signed), run_id="r1", dataset=DS)  # type: ignore[operator]


def test_a_signature_cannot_be_replayed_into_another_run_or_dataset(
    keys: tuple[WorkerKeys, WorkerSigner],
) -> None:
    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    assert not registry.verify(signed, run_id="r2", dataset=DS)
    assert not registry.verify(signed, run_id="r1", dataset=DS.model_copy(update={"version": "v2"}))


def test_the_evidence_and_an_object_stores_code_digest_do_not_change_the_signature(
    keys: tuple[WorkerKeys, WorkerSigner],
) -> None:
    import hashlib

    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    stored = signed.model_copy(update={"code": "", "code_digest": hashlib.sha256(b"return 1").hexdigest()})
    assert registry.verify(stored, run_id="r1", dataset=DS)  # stored with the code in object storage
    withheld = signed.model_copy(
        update={"scores": [GraderScore(grader="tests", grader_version="2", score=1.0, evidence="x")]}
    )
    assert registry.verify(withheld, run_id="r1", dataset=DS)


def test_an_unregistered_removed_or_unsigned_worker_does_not_verify(
    tmp_path: Path, keys: tuple[WorkerKeys, WorkerSigner]
) -> None:
    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    assert not registry.verify(result(), run_id="r1", dataset=DS)  # no attestation
    (tmp_path / "w1.pem").unlink()
    assert not registry.verify(signed, run_id="r1", dataset=DS)  # revoked
    (tmp_path / "w1.pem").write_bytes(b"not a key")
    assert not registry.verify(signed, run_id="r1", dataset=DS)  # unreadable key is no key


def test_a_worker_id_cannot_name_a_file_outside_the_registry() -> None:
    for bad in ("../x", "a/b", "", "x" * 65):
        with pytest.raises(ValueError, match="not valid"):
            check_worker_id(bad)


def test_a_task_counts_as_attested_only_when_every_one_of_its_results_verifies(
    keys: tuple[WorkerKeys, WorkerSigner],
) -> None:
    registry, signer = keys
    good = signer.sign(result("h1"), run_id="r1", dataset=DS)
    mixed = [
        signer.sign(result("h2"), run_id="r1", dataset=DS),
        result("h2").model_copy(update={"sample": 1}),
    ]
    record = RunRecord(
        run_id="r1",
        suite_version="s",
        started_at=NOW,
        results=[good, *mixed],
        dataset=DS,
        held_out=["h1", "h2", "h3"],
    )
    assert registry.attested_held_out(record) == [
        "h1",
        "h3",
    ]  # h3 has no results, so the gate's own coverage check owns it
    assert registry.attested_held_out(record.model_copy(update={"dataset": None})) == []


def test_worker_keygen_writes_a_private_key_only_the_owner_can_read_and_refuses_to_overwrite(
    tmp_path: Path,
) -> None:
    import argparse

    from evalry.cli.commands.worker import worker_keygen

    args = argparse.Namespace(worker_id="w9", private_out=tmp_path / "w9.key", public_out=tmp_path / "w9.pem")
    assert worker_keygen(args) == 0
    assert (tmp_path / "w9.key").stat().st_mode & 0o777 == 0o600
    signer = WorkerSigner("w9", (tmp_path / "w9.key").read_bytes())
    assert WorkerKeys(tmp_path).verify(signer.sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS)
    assert worker_keygen(args) == 2  # a second run would orphan what the first key signed
    assert (
        worker_keygen(
            argparse.Namespace(worker_id="../x", private_out=tmp_path / "a", public_out=tmp_path / "b")
        )
        == 2
    )
