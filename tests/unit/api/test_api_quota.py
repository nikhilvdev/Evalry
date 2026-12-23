"""A tenant's queue-depth quota: a run that would exceed it is refused with 429 and queues nothing (plan §9)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evalry.access import Principal, QuotaExceeded
from evalry.billing.quota import month_start
from evalry.schemas import RunRecord, SampleResult, load_task
from evalry.storage.objects import FileObjectStore
from tests.helpers.api import Env
from tests.helpers.paths import GOLDEN

RUNS = "/v1/projects/app/run-requests"


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    env.store._b.put_suite("acme", "app", "s1", [load_task(GOLDEN / "fizzbuzz.yaml")], "acme-author")
    return env


def ask(e: Env, samples: int, generator: str = "g") -> int:
    body = {"suite_version": "s1", "samples": samples, "generator": generator}
    return e.client.post(RUNS, json=body, headers=e.h("acme-author")).status_code


def test_without_a_quota_nothing_is_limited(e: Env) -> None:
    assert ask(e, 5) == 202


def test_a_run_over_the_queue_limit_is_refused_with_429_and_queues_nothing(e: Env) -> None:
    e.store.set_tenant_quota("acme", max_concurrent=None, max_queued=3, operator="ops")
    r = e.client.post(
        RUNS, json={"suite_version": "s1", "samples": 4, "generator": "g"}, headers=e.h("acme-author")
    )
    assert r.status_code == 429 and "queued jobs" in r.json()["error"]
    assert e.queue.queued("acme") == 0
    assert ask(e, 3) == 202  # exactly at the limit is allowed
    assert ask(e, 1, generator="h") == 429  # the queue is now full


def test_another_tenant_is_not_limited_by_acmes_quota(e: Env) -> None:
    e.store.set_tenant_quota("acme", max_concurrent=None, max_queued=1, operator="ops")
    e.setup_project("globex")
    e.store._b.put_suite("globex", "app", "s1", [load_task(GOLDEN / "fizzbuzz.yaml")], "globex-author")
    r = e.client.post(
        RUNS, json={"suite_version": "s1", "samples": 5}, headers=e.h("globex-author", "globex")
    )
    assert r.status_code == 202


# -- monthly spend and storage ------------------------------------------------------------------------------------------------


def record(
    e: Env, run_id: str, cost: float, code: str = "c", started: datetime | None = None, tenant: str = "acme"
) -> None:
    sample = SampleResult(
        task_id="fizzbuzz",
        task_hash="h",
        sample=0,
        generator_model="m",
        code=code,
        composite=1.0,
        cost_usd=cost,
        scores=[],
    )
    run = RunRecord(
        run_id=run_id, suite_version="s1", started_at=started or datetime.now(UTC), results=[sample]
    )
    e.store.view(Principal(f"{tenant}-author", tenant)).put_run("app", run)


def test_a_tenant_at_its_monthly_spend_limit_gets_429_and_nothing_queues(e: Env) -> None:
    e.store.set_tenant_quota(
        "acme", max_concurrent=None, max_queued=None, max_monthly_spend_usd=10.0, operator="ops"
    )
    record(e, "r1", 6.0)
    assert ask(e, 1) == 202  # under the limit
    record(e, "r2", 4.0)  # now exactly at it
    queued = e.queue.queued("acme")
    r = e.client.post(
        RUNS, json={"suite_version": "s1", "samples": 1, "generator": "h"}, headers=e.h("acme-author")
    )
    assert (
        r.status_code == 429
        and "$10.00 this month" in r.json()["error"]
        and "limit of $10.00" in r.json()["error"]
    )
    assert e.queue.queued("acme") == queued


def test_last_months_spend_and_other_tenants_spend_do_not_count(e: Env) -> None:
    e.store.set_tenant_quota(
        "acme", max_concurrent=None, max_queued=None, max_monthly_spend_usd=1.0, operator="ops"
    )
    e.setup_project("globex")
    last_month = month_start(datetime.now(UTC)) - timedelta(seconds=1)
    record(e, "old", 50.0, started=last_month)
    record(e, "other", 50.0, tenant="globex")
    assert ask(e, 1) == 202


def test_a_run_that_would_exceed_the_storage_limit_is_refused_and_stores_nothing(
    e: Env, tmp_path: Path
) -> None:
    e.store._objects = FileObjectStore(tmp_path / "objects")
    e.store.set_tenant_quota(
        "acme", max_concurrent=None, max_queued=None, max_storage_bytes=10, operator="ops"
    )
    record(e, "r1", 0, code="123456")  # 6 bytes
    with pytest.raises(QuotaExceeded, match="10-byte storage limit"):
        record(e, "r2", 0, code="abcdef")  # would be 12
    assert e.store._objects.usage("acme") == 6
    assert e.store._b.get_run("acme", "app", "r2") is None
    record(e, "r3", 0, code="abcd")  # exactly 10 fits


def test_storage_is_counted_per_tenant(e: Env, tmp_path: Path) -> None:
    e.store._objects = FileObjectStore(tmp_path / "objects")
    e.setup_project("globex")
    e.store.set_tenant_quota(
        "acme", max_concurrent=None, max_queued=None, max_storage_bytes=5, operator="ops"
    )
    record(e, "g1", 0, code="x" * 1000, tenant="globex")
    record(e, "a1", 0, code="12345")


def test_changing_only_a_new_limit_makes_a_new_quota_version_and_the_same_one_again_does_not(e: Env) -> None:
    first = e.store.set_tenant_quota("acme", max_concurrent=2, max_queued=None, operator="ops")
    again = e.store.set_tenant_quota("acme", max_concurrent=2, max_queued=None, operator="ops")
    spend = e.store.set_tenant_quota(
        "acme", max_concurrent=2, max_queued=None, max_monthly_spend_usd=5.0, operator="ops"
    )
    assert again == first and spend.version == first.version + 1 and spend.max_monthly_spend_usd == 5.0
