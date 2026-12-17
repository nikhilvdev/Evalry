"""Worker attestation: a held-out result is signed by the worker that graded it and checked against the tenant's registered public keys (plan §5)."""

import argparse
import hashlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import ValidationError

from evalry.cli.commands.worker import worker_keygen
from evalry.gates.attestation import (
    WorkerKey,
    WorkerKeyRevocation,
    WorkerKeys,
    WorkerSigner,
    check_worker_id,
    new_keypair,
)
from evalry.schemas import DatasetRef, GraderScore, RunRecord, SampleResult
from tests.helpers.regression_runs import NOW

DS = DatasetRef(dataset_id="d", version="v1", content_hash="a" * 64)


def result(task: str = "h", score: float = 1.0, code: str = "return 1") -> SampleResult:
    return SampleResult(
        task_id=task, task_hash="t", sample=0, generator_model="m", code=code, composite=score,
        scores=[GraderScore(grader="tests", grader_version="2", score=score)],
    )  # fmt: skip


def enrol(*worker_ids: str, revoked: tuple[str, ...] = ()) -> tuple[WorkerKeys, dict[str, WorkerSigner]]:
    """A registry of the given workers (some revoked), and the signer each worker holds."""
    keys, signers = [], {}
    for w in worker_ids:
        private, public = new_keypair()
        keys.append(
            WorkerKey(worker_id=w, public_key=public.decode(), registered_by="admin", registered_at=NOW)
        )
        signers[w] = WorkerSigner(w, private)
    gone = [
        WorkerKeyRevocation(worker_id=w, revoked_by="admin", revoked_at=NOW, reason="lost") for w in revoked
    ]
    return WorkerKeys(keys, gone), signers


@pytest.fixture
def keys() -> tuple[WorkerKeys, WorkerSigner]:
    registry, signers = enrol("w1")
    return registry, signers["w1"]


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
    registry, signer = keys
    signed = signer.sign(result(), run_id="r1", dataset=DS)
    stored = signed.model_copy(update={"code": "", "code_digest": hashlib.sha256(b"return 1").hexdigest()})
    assert registry.verify(stored, run_id="r1", dataset=DS)  # stored with the code in object storage
    withheld = signed.model_copy(
        update={"scores": [GraderScore(grader="tests", grader_version="2", score=1.0, evidence="x")]}
    )
    assert registry.verify(withheld, run_id="r1", dataset=DS)


def test_an_unregistered_revoked_or_unsigned_worker_does_not_verify() -> None:
    registry, signers = enrol("w1", "w2", revoked=("w2",))
    assert registry.verify(signers["w1"].sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS)
    assert not registry.verify(result(), run_id="r", dataset=DS)  # no attestation
    assert not registry.verify(
        signers["w2"].sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS
    )  # revoked
    rogue = WorkerSigner("w1", new_keypair()[0])  # claims to be w1 with a key nobody registered
    assert not registry.verify(rogue.sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS)
    stranger = WorkerSigner("w9", new_keypair()[0])
    assert not registry.verify(stranger.sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS)


def test_a_tenant_is_enforced_once_it_has_any_key_even_if_every_key_is_revoked() -> None:
    assert not WorkerKeys([]).enforced  # nothing registered: the record's own held-out list is trusted
    registry, signers = enrol("w1", revoked=("w1",))
    assert registry.enforced  # revoking the last key must not switch attestation off
    assert not registry.verify(signers["w1"].sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS)


def test_a_worker_id_cannot_name_anything_but_plain_characters() -> None:
    for bad in ("../x", "a/b", "", "x" * 65):
        with pytest.raises(ValueError, match="not valid"):
            check_worker_id(bad)
        with pytest.raises(ValidationError):
            WorkerKey(
                worker_id=bad, public_key=new_keypair()[1].decode(), registered_by="a", registered_at=NOW
            )


def test_only_an_ed25519_public_key_in_pem_form_can_be_registered() -> None:
    def register(pem: str) -> WorkerKey:
        return WorkerKey(worker_id="w", public_key=pem, registered_by="a", registered_at=NOW)

    with pytest.raises(ValidationError, match="not a PEM public key"):
        register("not a key")
    with pytest.raises(ValidationError, match="not a PEM public key"):
        register(new_keypair()[0].decode())  # a private key is never accepted
    rsa_pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    with pytest.raises(ValidationError, match="must be an Ed25519 key"):
        register(rsa_pem)
    public = new_keypair()[1].decode()
    assert (
        register(public).public_key == register("\n" + public.strip() + "\n\n").public_key
    )  # one canonical form


def test_a_task_counts_as_attested_only_when_every_one_of_its_results_verifies() -> None:
    registry, signers = enrol("w1")
    signer = signers["w1"]
    good = signer.sign(result("h1"), run_id="r1", dataset=DS)
    mixed = [
        signer.sign(result("h2"), run_id="r1", dataset=DS),
        result("h2").model_copy(update={"sample": 1}),
    ]
    record = RunRecord(
        run_id="r1", suite_version="s", started_at=NOW, results=[good, *mixed], dataset=DS,
        held_out=["h1", "h2", "h3"],
    )  # fmt: skip
    assert registry.attested_held_out(record) == [
        "h1",
        "h3",
    ]  # h3 has no results, so the gate's own coverage check owns it
    assert registry.attested_held_out(record.model_copy(update={"dataset": None})) == []


def test_worker_keygen_writes_a_private_key_only_the_owner_can_read_and_refuses_to_overwrite(
    tmp_path: Path,
) -> None:
    args = argparse.Namespace(worker_id="w9", private_out=tmp_path / "w9.key", public_out=tmp_path / "w9.pem")
    assert worker_keygen(args) == 0
    assert (tmp_path / "w9.key").stat().st_mode & 0o777 == 0o600
    signer = WorkerSigner("w9", (tmp_path / "w9.key").read_bytes())
    registered = WorkerKey(
        worker_id="w9", public_key=(tmp_path / "w9.pem").read_text(), registered_by="a", registered_at=NOW
    )
    assert WorkerKeys([registered]).verify(
        signer.sign(result(), run_id="r", dataset=DS), run_id="r", dataset=DS
    )
    assert worker_keygen(args) == 2  # a second run would orphan what the first key signed
    bad = argparse.Namespace(worker_id="../x", private_out=tmp_path / "a", public_out=tmp_path / "b")
    assert worker_keygen(bad) == 2
