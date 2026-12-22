"""The store: owns all state (the backend, the audit log, the object store) and hands out a ``ScopedStore`` per caller."""

from datetime import UTC, datetime

from evalry.access.errors import Conflict
from evalry.access.model import Principal
from evalry.access.scoped import ScopedStore
from evalry.audit.chain import AuditLog
from evalry.billing.quota import TenantQuota, current_quota
from evalry.datasets import checks as dataset_checks
from evalry.storage.backend import Backend, MemoryBackend
from evalry.storage.objects import ObjectStore


class Store:
    """Owns all state. Handlers never touch it directly: they get a ``ScopedStore`` from ``view``."""

    def __init__(
        self,
        audit: AuditLog,
        backend: Backend | None = None,
        objects: ObjectStore | None = None,
        check_config: dataset_checks.CheckConfig | None = None,
    ) -> None:
        self._audit = audit
        self._check_config = (
            check_config or dataset_checks.CheckConfig()
        )  # sandbox runner and corpus for dataset checks
        self._b: Backend = backend or MemoryBackend()
        self._objects = objects  # when set, solution code lives here and the run row keeps only its digest

    def bootstrap_tenant(self, tenant_id: str, admin_subject: str, *, operator: str) -> None:
        """Operator action (not reachable from a request): create a tenant with its first admin."""
        if not self._b.create_tenant(tenant_id, admin_subject):
            raise Conflict(f"Tenant {tenant_id!r} already exists.")
        self._audit.append(
            operator, "tenant.created", tenant_id, source="operator", tenant_id=tenant_id,
            details={"first_admin": admin_subject},
        )  # fmt: skip

    def set_tenant_quota(
        self,
        tenant_id: str,
        *,
        max_concurrent: int | None,
        max_queued: int | None,
        operator: str,
        now: datetime | None = None,
    ) -> TenantQuota:
        """Operator action (not reachable from a request): set a tenant's limits as a new version. The same limits again is a no-op."""
        previous = current_quota(self._b.list_quotas(tenant_id))
        if previous and (previous.max_concurrent, previous.max_queued) == (max_concurrent, max_queued):
            return previous
        quota = TenantQuota(
            version=(previous.version if previous else 0) + 1, max_concurrent=max_concurrent, max_queued=max_queued,
            set_by=operator, set_at=now or datetime.now(UTC),
        )  # fmt: skip
        if not self._b.put_quota(tenant_id, quota):
            raise Conflict(
                f"The quota of tenant {tenant_id!r} changed while you were saving. Read it again and retry."
            )
        self._audit.append(
            operator, "tenant.quota_set", tenant_id, source="operator", tenant_id=tenant_id,
            details={"max_concurrent": str(max_concurrent), "max_queued": str(max_queued), "version": str(quota.version)},
        )  # fmt: skip
        return quota

    def view(self, principal: Principal) -> "ScopedStore":
        return ScopedStore(self, principal)
