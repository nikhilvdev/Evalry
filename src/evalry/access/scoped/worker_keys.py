"""Worker keys: which workers a tenant trusts to vouch for held-out results (plan §5, §9).

Registering and revoking a key changes what the tenant's gates accept, so both need the tenant admin role and both are audited
in the tenant's chain. The tenant's keys are never visible to another tenant.
"""

from datetime import UTC, datetime

from pydantic import ValidationError

from evalry.access.errors import AccessError, Conflict, NotFound
from evalry.access.scoped.base import ScopedBase
from evalry.gates.attestation import WorkerKey, WorkerKeyRevocation, WorkerKeys


class WorkerKeysMixin(ScopedBase):
    def _require_keys_admin(self, what: str) -> None:
        self._require_tenant_admin(
            what,
            "worker-keys",
            "manage worker keys",
            "because they decide which workers' results a gate accepts",
        )

    def register_worker_key(
        self, worker_id: str, public_key: str, *, note: str = "", now: datetime | None = None
    ) -> tuple[WorkerKey, bool]:
        """Register a worker's public key (tenant admin). Returns the key and whether it is new.

        A worker id is used once: the same id with the same key again is a safe retry, and a different key under a used id is a
        conflict, because results already signed under that id must keep meaning the same key. Rotate with a new worker id.
        """
        self._require_keys_admin("register worker key")
        try:
            key = WorkerKey(
                worker_id=worker_id, public_key=public_key, registered_by=self._p.subject,
                registered_at=now or datetime.now(UTC), note=note,
            )  # fmt: skip
        except ValidationError as e:
            raise AccessError(e.errors()[0]["msg"].removeprefix("Value error, ")) from e
        if self._b.put_worker_key(self._p.tenant_id, key):
            self._s._audit.append(
                self._p.subject, "worker_key.registered", worker_id, source="access", tenant_id=self._p.tenant_id,
                details={"note": note[:200]},
            )  # fmt: skip
            return key, True
        existing = next(k for k in self._b.list_worker_keys(self._p.tenant_id) if k.worker_id == worker_id)
        if existing.public_key == key.public_key:
            return existing, False
        raise Conflict(
            f"Worker id {worker_id!r} is already registered with a different key, and a key never changes. Register the new key "
            "under a new worker id, then revoke the old one."
        )

    def revoke_worker_key(
        self, worker_id: str, reason: str, *, now: datetime | None = None
    ) -> tuple[WorkerKeyRevocation, bool]:
        """Revoke a worker key (tenant admin): results it signed stop counting at the next gate decision. Returns the revocation
        and whether it is new. It happens once and cannot be undone; the same reason again is a safe retry."""
        self._require_keys_admin("revoke worker key")
        if worker_id not in {k.worker_id for k in self._b.list_worker_keys(self._p.tenant_id)}:
            raise NotFound(f"Worker key {worker_id!r} was not found in your tenant.")
        revocation = WorkerKeyRevocation(
            worker_id=worker_id, revoked_by=self._p.subject, revoked_at=now or datetime.now(UTC), reason=reason
        )  # fmt: skip
        if self._b.put_worker_key_revocation(self._p.tenant_id, revocation):
            self._s._audit.append(
                self._p.subject, "worker_key.revoked", worker_id, source="access", tenant_id=self._p.tenant_id,
                details={"reason": reason[:200]},
            )  # fmt: skip
            return revocation, True
        existing = next(
            r for r in self._b.list_worker_key_revocations(self._p.tenant_id) if r.worker_id == worker_id
        )
        if existing.reason == reason:
            return existing, False
        raise Conflict(
            f"Worker key {worker_id!r} is already revoked (by {existing.revoked_by}) with a different reason, and a "
            "revocation cannot change. Register a new key under a new worker id if the worker should count again."
        )

    def list_worker_keys(self) -> tuple[list[WorkerKey], dict[str, WorkerKeyRevocation]]:
        """Every key the tenant registered with the revocations by worker id (tenant admin)."""
        self._require_keys_admin("list worker keys")
        t = self._p.tenant_id
        return self._b.list_worker_keys(t), {r.worker_id: r for r in self._b.list_worker_key_revocations(t)}

    def worker_registry(self) -> WorkerKeys:
        """The tenant's registry as it stands now, for checking signatures. No role check of its own: it only verifies, and the
        caller (a gate decision) has already required the approver role."""
        t = self._p.tenant_id
        return WorkerKeys(self._b.list_worker_keys(t), self._b.list_worker_key_revocations(t))
