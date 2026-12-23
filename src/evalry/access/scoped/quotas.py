"""The caller's own tenant quota, read-only. Operators set it (``Store.set_tenant_quota``); no request can change it."""

from datetime import datetime

from evalry.access.scoped.base import ScopedBase
from evalry.billing.quota import TenantQuota, current_quota, month_start


class QuotasMixin(ScopedBase):
    def tenant_quota(self) -> TenantQuota | None:
        """The quota in force for the caller's tenant, or None if the operator set none. No role check of its own: it reveals
        only the caller's own tenant's limits, and the callers (a run request) have already been authorised."""
        return current_quota(self._b.list_quotas(self._p.tenant_id))

    def tenant_spend_this_month(self, now: datetime) -> float:
        """USD spent by the caller's tenant on runs recorded this calendar month (UTC), across its projects.

        shortcut: counted when a run is recorded, so runs still in flight are not yet in it, and it reads every run record;
        keep a running monthly total if a tenant has tens of thousands of runs.
        """
        t, start = self._p.tenant_id, month_start(now)
        runs = (self._b.get_run(t, p, r) for p in self._b.list_projects(t) for r in self._b.list_runs(t, p))
        return sum(x.cost_usd for run in runs if run and run.started_at >= start for x in run.results)
