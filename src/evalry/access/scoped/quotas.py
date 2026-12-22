"""The caller's own tenant quota, read-only. Operators set it (``Store.set_tenant_quota``); no request can change it."""

from evalry.access.scoped.base import ScopedBase
from evalry.billing.quota import TenantQuota, current_quota


class QuotasMixin(ScopedBase):
    def tenant_quota(self) -> TenantQuota | None:
        """The quota in force for the caller's tenant, or None if the operator set none. No role check of its own: it reveals
        only the caller's own tenant's limits, and the callers (a run request) have already been authorised."""
        return current_quota(self._b.list_quotas(self._p.tenant_id))
