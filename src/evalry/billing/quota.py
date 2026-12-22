"""Per-tenant quotas (plan §9, §15): limits the platform operator sets so one tenant cannot starve the others.

Tenants never set their own quota. Each change is a new immutable ``TenantQuota`` version, the highest is in force, and a
limit left as None means "no tenant-specific limit" (concurrency then falls back to the worker's default cap).
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class TenantQuota(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=1)
    max_concurrent: int | None = Field(
        default=None, ge=1, description="Jobs running at once across the tenant's projects."
    )
    max_queued: int | None = Field(
        default=None, ge=1, description="Jobs waiting in the queue; a run that would exceed it is refused."
    )
    set_by: str = Field(min_length=1)
    set_at: datetime


def current_quota(quotas: list[TenantQuota]) -> TenantQuota | None:
    return max(quotas, key=lambda q: q.version, default=None)
