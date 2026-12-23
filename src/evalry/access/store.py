"""The store: owns all state (the backend, the audit log, the object store) and hands out a ``ScopedStore`` per caller."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from evalry.access.errors import AccessError, Conflict, NotFound
from evalry.access.model import Principal
from evalry.access.scoped import ScopedStore
from evalry.audit.chain import AuditLog
from evalry.billing.quota import TenantQuota, current_quota
from evalry.datasets import checks as dataset_checks
from evalry.retention import DatasetErasure
from evalry.storage.backend import Backend, MemoryBackend
from evalry.storage.objects import ObjectStore


@dataclass(frozen=True)
class PurgeResult:
    tenant_id: str
    project_id: str
    removed: int
    error: str = ""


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
        self, tenant_id: str, *, max_concurrent: int | None, max_queued: int | None, operator: str,
        max_monthly_spend_usd: float | None = None, max_storage_bytes: int | None = None, now: datetime | None = None,
    ) -> TenantQuota:  # fmt: skip
        """Operator action (not reachable from a request): set a tenant's limits as a new version. The same limits again is a no-op."""
        limits: dict[str, Any] = {
            "max_concurrent": max_concurrent, "max_queued": max_queued,
            "max_monthly_spend_usd": max_monthly_spend_usd, "max_storage_bytes": max_storage_bytes,
        }  # fmt: skip
        previous = current_quota(self._b.list_quotas(tenant_id))
        if previous and all(getattr(previous, k) == v for k, v in limits.items()):
            return previous
        quota = TenantQuota(
            version=(previous.version if previous else 0) + 1, set_by=operator, set_at=now or datetime.now(UTC), **limits
        )  # fmt: skip
        if not self._b.put_quota(tenant_id, quota):
            raise Conflict(
                f"The quota of tenant {tenant_id!r} changed while you were saving. Read it again and retry."
            )
        self._audit.append(
            operator, "tenant.quota_set", tenant_id, source="operator", tenant_id=tenant_id,
            details={**{k: str(v) for k, v in limits.items()}, "version": str(quota.version)},
        )  # fmt: skip
        return quota

    def purge_retention(
        self, tenants: list[str] | None = None, *, operator: str, now: datetime | None = None
    ) -> list["PurgeResult"]:
        """Operator action (the scheduled purge): delete expired run code in every project of the given tenants, or of all of
        them. A project that fails (for example no object store) is reported and does not stop the others."""
        from evalry.retention.purge import (
            purge_expired,
        )  # inside: purge imports access.errors, so a top-level import would cycle

        now = now or datetime.now(UTC)
        results: list[PurgeResult] = []
        for tenant in tenants if tenants is not None else self._b.list_tenants():
            for project in self._b.list_projects(tenant):
                try:
                    n = purge_expired(
                        self._b,
                        self._objects,
                        self._audit,
                        tenant,
                        project,
                        actor=operator,
                        source="operator",
                        now=now,
                    )
                    results.append(PurgeResult(tenant, project, n))
                except AccessError as e:
                    results.append(PurgeResult(tenant, project, 0, str(e)))
        return results

    def delete_content(
        self, tenant_id: str, *, project: str | None = None, run: str | None = None, reason: str, operator: str,
        now: datetime | None = None,
    ) -> tuple[int, int]:  # fmt: skip
        """Operator action: delete stored run code on a tenant's request, for one run, one project or the whole tenant.
        Returns (runs newly deleted, objects removed). Refused for a project under a legal hold; safe to repeat."""
        from evalry.retention.purge import (
            delete_project_content,
            delete_run_content,
        )  # lazy: see purge_retention

        if tenant_id not in self._b.list_tenants():
            raise NotFound(f"Tenant {tenant_id!r} does not exist.")
        if not reason.strip():
            raise AccessError("A deletion needs a reason: the request, ticket or case it answers.")
        if run and not project:
            raise AccessError("Name the project of the run.")
        now, args = (
            now or datetime.now(UTC),
            {"actor": operator, "source": "operator", "reason": reason.strip()},
        )
        if run and project:
            _, is_new = delete_run_content(
                self._b, self._objects, self._audit, tenant_id, project, run, now=now, **args
            )
            return (1, _.objects) if is_new else (0, 0)
        runs = objects = 0
        for name in [project] if project else self._b.list_projects(tenant_id):
            r, o = delete_project_content(
                self._b, self._objects, self._audit, tenant_id, name, now=now, **args
            )
            runs, objects = runs + r, objects + o
        return runs, objects

    def erase_dataset(
        self, tenant_id: str, project: str, dataset_id: str, version: str, *, reason: str, operator: str,
        now: datetime | None = None,
    ) -> tuple["DatasetErasure", bool]:  # fmt: skip
        """Operator action: erase a dataset version's content and that of suites built from it, on a tenant's request. Refused
        under a legal hold; safe to repeat (the first record stands)."""
        from evalry.retention.purge import erase_dataset  # lazy: see purge_retention

        if tenant_id not in self._b.list_tenants():
            raise NotFound(f"Tenant {tenant_id!r} does not exist.")
        if not reason.strip():
            raise AccessError("An erasure needs a reason: the request, ticket or case it answers.")
        return erase_dataset(
            self._b, self._audit, tenant_id, project, dataset_id, version, actor=operator, source="operator",
            reason=reason.strip(), now=now or datetime.now(UTC),
        )  # fmt: skip

    def view(self, principal: Principal) -> "ScopedStore":
        return ScopedStore(self, principal)
