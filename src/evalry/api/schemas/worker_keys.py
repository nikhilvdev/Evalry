"""Worker keys."""

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.gates.attestation import PublicKeyPem, WorkerKey, WorkerKeyRevocation


class WorkerKeyRequest(Body):
    public_key: PublicKeyPem = Field(
        description="The worker's Ed25519 public key as PEM (the .pem file `evalry worker-keygen` writes). Never the private key."
    )
    note: str = Field(default="", max_length=2_000, description="Which worker or machine this is.")


class RevokeWorkerKeyRequest(Body):
    reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="Why the key stops being trusted; recorded with who and when.",
    )


class WorkerKeyView(WorkerKey):
    """A registered key as the API shows it: the registration, and the revocation once there is one."""

    revocation: WorkerKeyRevocation | None = Field(
        default=None,
        description="Set once the key is revoked. Results it signed stop counting at the next gate decision.",
    )


class WorkerKeyPage(Body):
    items: list[WorkerKeyView]
    next_cursor: str | None = Field(default=None, description=NEXT)
