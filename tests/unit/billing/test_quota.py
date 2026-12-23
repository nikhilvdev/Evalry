from pathlib import Path

import pytest

from evalry.access import Principal, Store
from evalry.audit.chain import AuditLog
from evalry.scheduler.jobs import Job, JobQueue, ProjectLimits, Stage, State, job_key
from evalry.schemas import SampleResult
from evalry.storage.backend import MemoryBackend


def _job(tenant: str, task: str) -> Job:
    return Job(
        key=job_key("p", "s1", task, 0, Stage.GRADE, "g", tenant), tenant_id=tenant, project_id="p", task_id=task, sample=0
    )  # fmt: skip


def test_a_tenants_own_cap_beats_the_default_and_leaves_other_tenants_alone() -> None:
    roomy = ProjectLimits(max_concurrent=10)
    q = JobQueue(
        {("acme", "p"): roomy, ("globex", "p"): roomy}, tenant_max_concurrent=5, tenant_caps={"acme": 1}
    )
    for t in ("a1", "a2", "a3"):
        q.submit(_job("acme", t))
    for t in ("g1", "g2"):
        q.submit(_job("globex", t))
    claimed = [q.claim() for _ in range(5)]
    assert [j.task_id for j in claimed if j] == [
        "a1",
        "g1",
        "g2",
    ]  # acme stops at its cap of 1; globex keeps the default 5
    assert q.queued("acme") == 2 and q.queued("globex") == 0


def test_queued_counts_only_waiting_jobs_of_that_tenant() -> None:
    q = JobQueue()
    q.submit(_job("acme", "a1"))
    q.submit(_job("globex", "g1"))
    running = q.claim()
    assert running is not None and running.state is State.RUNNING
    assert (q.queued("acme"), q.queued("globex")) == (0, 1)
    q.complete(
        running.key,
        SampleResult(
            task_id="a1", task_hash="h", sample=0, generator_model="m", code="", scores=[], composite=1
        ),
    )


def test_operator_sets_quota_versions_it_audits_it_and_a_repeat_is_a_noop(tmp_path: Path) -> None:
    store = Store(AuditLog(tmp_path / "audit.jsonl"), MemoryBackend())
    store.bootstrap_tenant("acme", "admin", operator="ops")
    store.bootstrap_tenant("globex", "g-admin", operator="ops")
    view = store.view(Principal("admin", "acme"))
    assert view.tenant_quota() is None
    first = store.set_tenant_quota("acme", max_concurrent=2, max_queued=50, operator="ops")
    assert store.set_tenant_quota("acme", max_concurrent=2, max_queued=50, operator="ops") == first
    second = store.set_tenant_quota("acme", max_concurrent=4, max_queued=None, operator="ops")
    assert (first.version, second.version) == (1, 2)
    assert view.tenant_quota() == second
    assert (
        store.view(Principal("g-admin", "globex")).tenant_quota() is None
    )  # another tenant's limits are not visible
    with pytest.raises(ValueError):
        store.set_tenant_quota("acme", max_concurrent=0, max_queued=None, operator="ops")


def test_the_month_counter_restarts_at_midnight_utc_on_the_first() -> None:
    from datetime import UTC, datetime

    from evalry.billing.quota import month_start

    assert month_start(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)) == datetime(2026, 12, 1, tzinfo=UTC)
    assert month_start(datetime(2027, 1, 1, tzinfo=UTC)) == datetime(2027, 1, 1, tzinfo=UTC)
