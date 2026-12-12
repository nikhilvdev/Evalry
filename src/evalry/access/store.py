"""The store: owns all state (the backend, the audit log, the object store) and hands out a ``ScopedStore`` per caller."""

from evalry.access.errors import Conflict
from evalry.access.model import Principal
from evalry.access.scoped import ScopedStore
from evalry.audit.chain import AuditLog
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

    def view(self, principal: Principal) -> "ScopedStore":
        return ScopedStore(self, principal)
