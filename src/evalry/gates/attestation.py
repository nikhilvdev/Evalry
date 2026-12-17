"""Worker attestation of held-out results (plan §5, §9).

A held-out result is graded by a worker, but a run record is assembled and stored by the control plane, so a record alone
cannot show that a worker really graded a held-out task. Each worker therefore signs the result it grades with its own
Ed25519 private key, which never leaves the worker. The control plane holds only public keys, one file per worker, and checks
the signatures when it decides a gate, so a worker whose key is removed stops counting at the next decision.

The signature binds worker, run, dataset, task, sample, code and scores. It leaves out the graders' evidence (withheld for
held-out results anyway) and the stored ``code`` text, which an object store may replace by its digest.

shortcut: the registry is a directory of PEM files edited by an operator, with no audit event or API. Move it into the
database, behind the admin role and the audit log, when more than one team runs workers.
"""

import hashlib
import json
import re
from pathlib import Path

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

from evalry.schemas import DatasetRef, RunRecord, SampleResult, WorkerAttestation

_WORKER_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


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


def check_worker_id(worker_id: str) -> None:
    """The id names a file in the registry, so it is limited to characters that cannot leave the directory."""
    if not _WORKER_ID.fullmatch(worker_id):
        raise ValueError(
            f"Worker id {worker_id!r} is not valid: use 1 to 64 letters, digits, dots, dashes or underscores."
        )


def new_keypair() -> tuple[bytes, bytes]:
    """A fresh worker key: (private PEM for the worker, public PEM for the control plane's registry)."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    return private, key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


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
    """The control plane's registry: ``<dir>/<worker_id>.pem`` holds that worker's public key. Read on every use, so adding a
    file registers a worker and deleting one revokes it with no restart. Rotate by registering a new worker id first."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _public(self, worker_id: str) -> Ed25519PublicKey | None:
        if not _WORKER_ID.fullmatch(worker_id):
            return None
        try:
            key = load_pem_public_key((self.directory / f"{worker_id}.pem").read_bytes())
        except (OSError, ValueError):
            return None
        return key if isinstance(key, Ed25519PublicKey) else None

    def verify(self, result: SampleResult, *, run_id: str, dataset: DatasetRef) -> bool:
        att = result.attestation
        public = self._public(att.worker_id) if att else None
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
