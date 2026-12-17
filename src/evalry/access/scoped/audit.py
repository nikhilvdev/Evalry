"""Audit export: a tenant admin takes the tenant's whole chain out as evidence (plan §8, §17).

Exporting reads every event the tenant has, so it is a tenant-admin action, and the act itself is recorded in the chain after
the bundle is cut (so a bundle never contains its own export event, and the next one does).
"""

from datetime import UTC, datetime

from evalry.access.errors import Conflict
from evalry.access.scoped.base import ScopedBase
from evalry.audit.export import AuditExport, build_export


class AuditMixin(ScopedBase):
    def export_audit(self, *, key: bytes | None, now: datetime | None = None) -> AuditExport:
        """The tenant's chain from its first event, signed with ``key`` when the server has one.

        shortcut: the whole chain is read into memory, fine to a few hundred thousand events; page it by sequence after that.
        """
        self._require_tenant_admin(
            "export audit log", "audit", "export the audit log", "because it holds every actor's actions"
        )
        tenant = self._p.tenant_id
        events = self._s._audit.events(tenant)
        if any(e.tenant_id != tenant for e in events):
            raise Conflict(
                "This server keeps one audit chain for every tenant (the local file log), so an export would include other "
                "tenants' events. Run the API on PostgreSQL, which keeps a separate chain per tenant."
            )
        bundle = build_export(
            tenant, events, exported_by=self._p.subject,
            exported_at=now or datetime.now(UTC), key=key,
        )  # fmt: skip
        self._s._audit.append(
            self._p.subject, "audit.exported", tenant, source="access", tenant_id=tenant,
            details={"events": str(bundle.count), "head": bundle.head},
        )  # fmt: skip
        return bundle
