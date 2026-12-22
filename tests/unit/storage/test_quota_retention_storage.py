"""What every backend guarantees for tenant quotas and retention settings (migrations 0022, 0023)."""

import pytest

from evalry.billing.quota import TenantQuota
from evalry.retention import RetentionSetting
from evalry.storage.backend import Backend
from tests.helpers.regression_runs import NOW


@pytest.fixture
def tenants(backend: Backend) -> Backend:
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
        backend.create_project(t, "app")
    return backend


def quota(version: int, concurrent: int | None = 3) -> TenantQuota:
    return TenantQuota(version=version, max_concurrent=concurrent, max_queued=None, set_by="ops", set_at=NOW)


def setting(version: int, days: int | None = 30) -> RetentionSetting:
    return RetentionSetting(version=version, code_days=days, set_by="admin", set_at=NOW)


def test_quota_versions_are_stored_once_in_order_and_per_tenant(tenants: Backend) -> None:
    assert tenants.put_quota("acme", quota(2))
    assert tenants.put_quota("acme", quota(1, None))
    assert not tenants.put_quota("acme", quota(2, 9))  # a version is never rewritten
    assert [q.version for q in tenants.list_quotas("acme")] == [1, 2]
    assert tenants.list_quotas("acme")[1].max_concurrent == 3
    assert tenants.list_quotas("globex") == []


def test_retention_versions_are_stored_once_in_order_and_per_project(tenants: Backend) -> None:
    assert tenants.put_retention("acme", "app", setting(1))
    assert not tenants.put_retention("acme", "app", setting(1, 7))
    assert tenants.put_retention("acme", "app", setting(2, None))
    assert [(s.version, s.code_days) for s in tenants.list_retention("acme", "app")] == [(1, 30), (2, None)]
    assert tenants.list_retention("globex", "app") == []
