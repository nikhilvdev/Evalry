"""Many workers racing on one Postgres queue: the guarantees the single-worker tests in test_pgjobs.py cannot show."""

import threading
import time
from collections import Counter

import psycopg

from evalry.scheduler.jobs import ProjectLimits, QueueFull
from evalry.schemas import SampleResult
from evalry.storage.pgjobs import PostgresJobQueue
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.pgjobs import enqueue, job

PER_TENANT = 30
CAP = 3


def _result(task: str) -> SampleResult:
    return SampleResult(
        task_id=task,
        task_hash="h",
        sample=0,
        generator_model="m",
        code="c",
        scores=[],
        composite=1,
        cost_usd=0.0,
    )


def test_scoped_workers_racing_claim_each_job_once_and_never_exceed_the_tenant_cap(pg_db: PgDb) -> None:
    pg = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        for t in ("acme", "globex"):
            pg.create_tenant(t, f"{t}-admin")
            pg.create_project(t, "app")
    finally:
        pg.close()
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c:
        c.execute(
            "INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme'), ('evalry_w_globex', 'globex')"
        )
    enqueue(
        pg_db,
        *[job(f"a{i}", tenant="acme") for i in range(PER_TENANT)],
        *[job(f"g{i}", tenant="globex") for i in range(PER_TENANT)],
    )

    roomy = {
        (t, "app"): ProjectLimits(max_concurrent=100) for t in ("acme", "globex")
    }  # only the tenant cap should bind
    lock = threading.Lock()
    in_flight: Counter[str] = Counter()
    peak: Counter[str] = Counter()
    claimed: list[tuple[str, str, str]] = []  # (worker's tenant, job's tenant, task)
    errors: list[Exception] = []

    def run(tenant: str) -> None:
        q = PostgresJobQueue(pg_db.scoped_worker_dsn(tenant), limits=roomy, tenant_max_concurrent=CAP)
        try:
            idle = 0
            while idle < 40:  # a held-back worker retries; give up only after the queue stays empty
                j = q.claim()
                if j is None:
                    idle += 1
                    time.sleep(0.02)
                    continue
                idle = 0
                with lock:
                    in_flight[j.tenant_id] += 1
                    peak[j.tenant_id] = max(peak[j.tenant_id], in_flight[j.tenant_id])
                    claimed.append((tenant, j.tenant_id, j.task_id))
                time.sleep(0.01)  # hold the slot so overlapping claims would show
                with lock:
                    in_flight[j.tenant_id] -= 1  # before complete(), so the count never reads high
                q.complete(j.key, _result(j.task_id))
        except Exception as e:  # noqa: BLE001 - a thread's exception must fail the test, not vanish
            errors.append(e)
        finally:
            q.close()

    threads = [threading.Thread(target=run, args=(t,)) for t in ("acme", "acme", "globex", "globex")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=120)

    assert not errors, errors
    assert len(claimed) == 2 * PER_TENANT
    assert len({task for _, _, task in claimed}) == 2 * PER_TENANT  # no job claimed twice
    assert all(
        worker == owner for worker, owner, _ in claimed
    )  # a scoped login never touched the other tenant
    assert max(peak.values()) <= CAP
    check = PostgresJobQueue(pg_db.worker_dsn)
    try:
        assert {j.state.value for j in check.jobs()} == {"done"}
    finally:
        check.close()


def _acme(pg_db: PgDb) -> None:
    pg = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        pg.create_tenant("acme", "acme-admin")
        pg.create_project("acme", "app")
    finally:
        pg.close()


def test_concurrent_submissions_cannot_both_fit_under_the_queue_limit(pg_db: PgDb) -> None:
    _acme(pg_db)
    barrier = threading.Barrier(8)
    outcomes: list[str] = []

    def submit(n: int) -> None:
        q = PostgresJobQueue(pg_db.app_dsn, tenant_id="acme")
        try:
            batch = [
                job(f"r{n}-{i}") for i in range(6)
            ]  # 6 jobs each: a limit of 10 fits one request, never two
            barrier.wait()
            try:
                q.submit_many(batch, max_queued=10)
                outcomes.append("in")
            except QueueFull:
                outcomes.append("full")
        finally:
            q.close()

    threads = [threading.Thread(target=submit, args=(n,)) for n in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    assert sorted(outcomes) == ["full"] * 7 + ["in"]
    check = PostgresJobQueue(pg_db.worker_dsn)
    try:
        assert len(check.jobs()) == 6  # a refused request left nothing behind
    finally:
        check.close()


def test_resubmitting_a_queued_run_is_not_new_work_and_does_not_hit_the_limit(pg_db: PgDb) -> None:
    _acme(pg_db)
    q = PostgresJobQueue(pg_db.app_dsn, tenant_id="acme")
    try:
        batch = [job(f"t{i}") for i in range(5)]
        assert len(q.submit_many(batch, max_queued=5)) == 5
        assert len(q.submit_many(batch, max_queued=5)) == 5
        assert q.queued("acme") == 5
    finally:
        q.close()
