"""Worker attestation of held-out results (plan §5, §9).

A held-out result is graded by a worker, but a run record is assembled and stored by the control plane, so a record alone
cannot show that a worker really graded a held-out task. Each worker therefore signs the result it grades with its own
Ed25519 private key, which never leaves the worker. A tenant admin registers the worker's public key with the tenant (the
registry lives in the database and every change is audited), and the gate checks the signatures when it decides, so a key
revoked afterwards stops counting at the next decision.

The signature binds worker, run, dataset, task, sample, code and scores. It leaves out the graders' evidence (withheld for
held-out results anyway) and the stored ``code`` text, which an object store may replace by its digest.
"""

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from evalry.schemas import WORKER_ID_PATTERN, DatasetRef, RunRecord, SampleResult, WorkerAttestation

_WORKER_ID = re.compile(WORKER_ID_PATTERN)


def check_worker_id(worker_id: str) -> None:
    """Worker ids appear in URLs, file names and signatures, so they are limited to plain characters."""
    if not _WORKER_ID.fullmatch(worker_id):
        raise ValueError(
            f"Worker id {worker_id!r} is not valid: use 1 to 64 letters, digits, dots, dashes or underscores."
        )


def _public(pem: str) -> Ed25519PublicKey:
    try:
        key = load_pem_public_key(pem.encode())
    except (ValueError, TypeError) as e:
        raise ValueError(
            "The public key is not a PEM public key. Give the .pem file that `evalry worker-keygen` wrote."
        ) from e
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError(  # noqa: TRY004 (a bad value, reported as one)
            "The public key must be an Ed25519 key (evalry worker-keygen makes one)."
        )
    return key


def canonical_public_pem(pem: str) -> str:
    """The key re-encoded one way, so the same key given with different whitespace is recognised as the same."""
    return _public(pem).public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


PublicKeyPem = Annotated[str, AfterValidator(canonical_public_pem)]


class WorkerKey(BaseModel):
    """A worker's public key as one tenant registered it. Immutable: a key is revoked, never edited or deleted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    worker_id: str = Field(pattern=WORKER_ID_PATTERN)
    public_key: PublicKeyPem = Field(description="PEM, Ed25519. The private half stays on the worker.")
    registered_by: str = Field(min_length=1)
    registered_at: datetime
    note: str = Field(default="", max_length=2_000)


class WorkerKeyRevocation(BaseModel):
    """The end of a worker key: who revoked it, when and why. Happens once and has no undo; register a new key under a new
    worker id instead."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    worker_id: str = Field(pattern=WORKER_ID_PATTERN)
    revoked_by: str = Field(min_length=1)
    revoked_at: datetime
    reason: str = Field(min_length=1, max_length=2_000)


def new_keypair() -> tuple[bytes, bytes]:
    """A fresh worker key: (private PEM for the worker, public PEM to register with the tenant)."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    return private, key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


def _payload(worker_id: str, run_id: str, dataset: DatasetRef, result: SampleResult) -> bytes:
    code = hashlib.sha256(result.code.encode()).hexdigest() if result.code else (result.code_digest or "")
    body = {
        "v": 1,
        "worker": worker_id,
        "run": run_id,
        "dataset": dataset.model_dump(mode="json"),
        "task": result.task_id,
        "task_hash": result.task_hash,
        "sample": result.sample,
        "code_sha256": code,
        "composite": result.composite,
        "scores": [[s.grader, s.grader_version, s.score] for s in result.scores],
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


class WorkerSigner:
    """Held by one worker process. Signs the held-out results it grades."""

    def __init__(self, worker_id: str, private_pem: bytes) -> None:
        check_worker_id(worker_id)
        key = load_pem_private_key(private_pem, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(  # noqa: TRY004 (a bad key file is bad configuration, which the worker CLI reports as ValueError)
                "The worker key must be an Ed25519 private key (evalry worker-keygen makes one)."
            )
        self.worker_id, self._key = worker_id, key

    def sign(self, result: SampleResult, *, run_id: str, dataset: DatasetRef) -> SampleResult:
        sig = self._key.sign(_payload(self.worker_id, run_id, dataset, result)).hex()
        return result.model_copy(
            update={"attestation": WorkerAttestation(worker_id=self.worker_id, signature=sig)}
        )


class WorkerKeys:
    """One tenant's registry as it stands now: the keys registered, minus the ones revoked. Built fresh for each gate decision,
    so a revocation takes effect at the next one.

    ``enforced`` is true once the tenant has registered any key, revoked or not: revoking the last key must not send the tenant
    back to trusting the record's own held-out list."""

    def __init__(self, keys: Iterable[WorkerKey], revocations: Iterable[WorkerKeyRevocation] = ()) -> None:
        registered = list(keys)
        revoked = {r.worker_id for r in revocations}
        self.enforced = bool(registered)
        self._public = {k.worker_id: _public(k.public_key) for k in registered if k.worker_id not in revoked}

    def verify(self, result: SampleResult, *, run_id: str, dataset: DatasetRef) -> bool:
        att = result.attestation
        public = self._public.get(att.worker_id) if att else None
        if not att or not public:
            return False
        try:
            public.verify(bytes.fromhex(att.signature), _payload(att.worker_id, run_id, dataset, result))
        except (InvalidSignature, ValueError):
            return False
        return True

    def attested_held_out(self, record: RunRecord) -> list[str]:
        """The held-out tasks of the run for which every result carries a valid signature from a registered worker."""
        if not record.dataset:
            return []
        unverified = {
            r.task_id
            for r in record.results
            if r.task_id in record.held_out
            and not self.verify(r, run_id=record.run_id, dataset=record.dataset)
        }
        return sorted(set(record.held_out) - unverified)
