import json
import time
from pathlib import Path

import psycopg
import pytest

from evalry.billing.quota import TenantQuota
from evalry.cli import main
from evalry.scheduler.jobs import Job, Priority, ProjectLimits, Stage, State, job_key
from evalry.scheduler.worker import work
from evalry.schemas import SampleResult, Task
from evalry.storage.pgjobs import PostgresJobQueue
from evalry.storage.pgstore import PostgresBackend, UnsafeConnection
from tests.conftest import PgDb
from tests.helpers.regression_runs import NOW


def job(task: str = "t", sample: int = 0, tenant: str = "acme", project: str = "app", **kw: object) -> Job:
    return Job(
        key=job_key(project, "s1", task, sample, Stage.GRADE, "g", tenant),
        tenant_id=tenant, project_id=project, task_id=task, sample=sample, **kw,  # type: ignore[arg-type]
    )  # fmt: skip


def result(task: str = "t", cost: float = 0.0) -> SampleResult:
    return SampleResult(
        task_id=task,
        task_hash="h",
        sample=0,
        generator_model="m",
        code="c",
        scores=[],
        composite=1,
        cost_usd=cost,
    )


@pytest.fixture
def db(pg_db: PgDb) -> PgDb:
    pg = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        for t in ("acme", "globex"):
            pg.create_tenant(t, f"{t}-admin")
            pg.create_project(t, "app")
    finally:
        pg.close()
    return pg_db


def enqueue(db: PgDb, *jobs: Job) -> None:
    """Submit the way production does: through the tenant-bound API role. Workers cannot insert."""
    for tenant in {j.tenant_id for j in jobs}:
        api = PostgresJobQueue(db.app_dsn, tenant_id=tenant)
        try:
            for j in jobs:
                if j.tenant_id == tenant:
                    api.submit(j)
        finally:
            api.close()


def worker(db: PgDb, **kw: object) -> PostgresJobQueue:
    return PostgresJobQueue(db.worker_dsn, **kw)  # type: ignore[arg-type]


def test_submit_is_idempotent_and_priority_then_fifo(db: PgDb) -> None:
    q = worker(db)
    try:
        enqueue(db, job("a"), job("b", priority=Priority.SMOKE), job("c"))
        enqueue(db, job("a"))  # resubmitting is a no-op
        assert len(q.jobs()) == 3
        order = [q.claim() for _ in range(3)]
        assert [j.task_id for j in order if j] == ["b", "a", "c"]
        assert q.claim() is None
    finally:
        q.close()


def test_concurrency_limit_budget_and_charge_once(db: PgDb) -> None:
    q = worker(db, limits={("acme", "app"): ProjectLimits(max_concurrent=1, budget_usd=1.0)})
    try:
        enqueue(db, *(job(t) for t in ("a", "b", "c")))
        first = q.claim()
        assert first is not None and q.claim() is None  # one in flight, the limit holds
        q.complete(first.key, result("a", 1.5))
        q.complete(first.key, result("a", 9.0))  # duplicate completion
        assert q.spent("app", "acme") == 1.5 and q.get(first.key).result is not None
        assert q.claim() is None  # budget spent: the rest never run
        assert {j.task_id for j in q.blocked_by_budget("app", "acme")} == {"b", "c"}
    finally:
        q.close()


def test_retries_then_fails(db: PgDb) -> None:
    q = worker(db)
    try:
        enqueue(db, job("a", max_attempts=2))
        for attempt in (1, 2):
            j = q.claim()
            assert j is not None and j.attempts == attempt
            q.fail(j.key, "boom")
        assert j is not None
        assert q.get(j.key).state is State.FAILED and q.get(j.key).error == "boom" and q.claim() is None
    finally:
        q.close()


def test_a_dead_workers_job_is_requeued_when_its_lease_expires(db: PgDb) -> None:
    q = worker(db, lease_s=0.2)
    try:
        enqueue(db, job("a"))
        assert q.claim() is not None and q.claim() is None
        time.sleep(0.4)  # the worker "crashed": nobody completed or failed it
        again = q.claim()
        assert again is not None and again.attempts == 2
    finally:
        q.close()


def test_tenants_are_isolated_and_only_workers_can_claim(db: PgDb) -> None:
    w = worker(db)
    acme = PostgresJobQueue(db.app_dsn, tenant_id="acme")
    globex = PostgresJobQueue(db.app_dsn, tenant_id="globex")
    try:
        mine = acme.submit(job("a"))
        assert [j.key for j in acme.jobs()] == [mine.key] and globex.jobs() == []
        with pytest.raises(KeyError):
            globex.get(mine.key)
        with pytest.raises(psycopg.Error):  # the API role cannot enqueue into another tenant
            globex.submit(job("x", tenant="acme"))
        with pytest.raises(psycopg.Error):  # nor claim, complete or fail anything
            acme.claim()
        claimed = w.claim()
        assert claimed is not None and claimed.tenant_id == "acme"
        w.complete(claimed.key, result())
        assert acme.get(mine.key).state is State.DONE and globex.jobs() == []
    finally:
        for q in (w, acme, globex):
            q.close()


def test_a_scoped_worker_sees_and_claims_only_its_own_tenant(db: PgDb) -> None:
    enqueue(db, job("a", tenant="acme"), job("g", tenant="globex"))
    with psycopg.connect(db.admin_dsn, autocommit=True) as c:
        c.execute(
            "INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme'), ('evalry_w_globex', 'globex')"
        )
        c.execute(
            "INSERT INTO suites (tenant_id, project_id, suite_version, tasks, content_hash, created_by) "
            "VALUES ('globex', 'app', 'v1', '[]', repeat('a', 64), 'x')"
        )
    acme = PostgresJobQueue(db.scoped_worker_dsn("acme"))
    try:
        first = acme.claim()
        assert first is not None and first.tenant_id == "acme"
        assert acme.claim() is None  # globex's queued job is invisible, not merely skipped
        with pytest.raises(KeyError):
            acme.suite_tasks("globex", "app", "v1")
        with psycopg.connect(db.scoped_worker_dsn("acme")) as c:
            assert c.execute("SELECT tenant_id FROM worker_tenants").fetchall() == [("acme",)]
            assert c.execute("SELECT count(*) FROM jobs WHERE tenant_id = 'globex'").fetchone() == (0,)
    finally:
        acme.close()


def test_a_scoped_worker_cannot_pick_another_tenant_through_the_session_setting(db: PgDb) -> None:
    enqueue(db, job("g", tenant="globex"))
    with psycopg.connect(db.admin_dsn, autocommit=True) as c:
        c.execute("INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme')")
        c.execute(
            "INSERT INTO suites (tenant_id, project_id, suite_version, tasks, content_hash, created_by) "
            "VALUES ('globex', 'app', 'v1', '[]', repeat('a', 64), 'x')"
        )
    with psycopg.connect(db.scoped_worker_dsn("acme")) as c:
        # tenant_isolation trusts this setting, which the client chooses: a scoped worker must be bound by its mapping instead
        c.execute("SELECT set_config('evalry.tenant_id', 'globex', false)")
        assert c.execute("SELECT count(*) FROM suites").fetchone() == (0,)
        assert c.execute("SELECT count(*) FROM jobs").fetchone() == (0,)


def test_a_scoped_role_with_no_mapping_sees_nothing(db: PgDb) -> None:
    enqueue(db, job("a", tenant="acme"))
    q = PostgresJobQueue(db.scoped_worker_dsn("acme"))
    try:
        assert q.claim() is None
    finally:
        q.close()


def test_roles_are_checked_at_connect_time(db: PgDb) -> None:
    with pytest.raises(UnsafeConnection, match="evalry_worker"):
        PostgresJobQueue(db.app_dsn)
    with pytest.raises(UnsafeConnection, match="superuser"):
        PostgresJobQueue(db.admin_dsn, tenant_id="acme")


def test_a_done_job_cannot_be_changed_even_by_the_worker_role(db: PgDb) -> None:
    q = worker(db)
    try:
        enqueue(db, job("a"))
        j = q.claim()
        assert j is not None
        q.complete(j.key, result())
        with (
            psycopg.connect(db.worker_dsn) as c,
            pytest.raises(psycopg.Error, match="finished job never changes"),
        ):
            c.execute("UPDATE jobs SET error = 'x' WHERE key = %s", (j.key,))
    finally:
        q.close()


def test_worker_loop_runs_on_the_durable_queue(db: PgDb) -> None:
    q = worker(db)
    try:
        enqueue(db, job("a"), job("b"))
        tasks = {t: Task(id=t, language="python", prompt="p", tests="assert True") for t in ("a", "b")}
        n = work(q, tasks, lambda j, _t: result(j.task_id, 0.1))
        assert (
            n == 2
            and all(j.state is State.DONE for j in q.jobs())
            and q.spent("app", "acme") == pytest.approx(0.2)
        )
    finally:
        q.close()


def test_workers_can_read_suites_but_not_write_them(db: PgDb) -> None:
    pg = PostgresBackend(db.app_dsn, admin_dsn=db.admin_dsn)
    try:
        pg.put_suite(
            "acme", "app", "v1", [Task(id="a", language="python", prompt="p", tests="assert True")], "alice"
        )
    finally:
        pg.close()
    with psycopg.connect(db.worker_dsn) as c:
        assert c.execute("SELECT count(*) FROM suites").fetchone() == (1,)
        with pytest.raises(psycopg.Error):
            c.execute("DELETE FROM suites")


def test_worker_finds_the_suite_from_the_job_and_runs_are_tenant_scoped(db: PgDb) -> None:
    tasks = [Task(id="t", language="python", prompt="p", tests="assert True")]
    pg = PostgresBackend(db.app_dsn)
    try:
        assert pg.put_suite("acme", "app", "s1", tasks, "alice")
    finally:
        pg.close()
    enqueue(db, job("t", run_id="r1", suite_version="s1"))
    w = worker(db)
    try:
        claimed = w.claim()
        assert claimed and (claimed.run_id, claimed.suite_version) == ("r1", "s1")
        assert [
            t.id for t in w.suite_tasks(claimed.tenant_id, claimed.project_id, claimed.suite_version)
        ] == ["t"]
        with pytest.raises(KeyError):
            w.suite_tasks("acme", "app", "missing")
        assert w.run_jobs("r1")[0].key == claimed.key
    finally:
        w.close()
    api = PostgresJobQueue(db.app_dsn, tenant_id="-")
    try:
        assert [j.key for j in api.for_tenant("acme").run_jobs("r1")] == [claimed.key]
        assert api.for_tenant("globex").run_jobs("r1") == []  # row-level security, not just a filter
    finally:
        api.close()


def test_cli_worker_grades_a_queued_run_in_the_sandbox(
    db: PgDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API-side enqueue, then `evalry worker --once` as the evalry_worker role, then the API-side assembly of the run."""
    task = Task(
        id="double", language="python", prompt="p", tests="assert double(2) == 4\nassert double(0) == 0"
    )
    pg = PostgresBackend(db.app_dsn)
    try:
        pg.put_suite("acme", "app", "s1", [task], "alice")
    finally:
        pg.close()
    enqueue(db, job("double", run_id="r1", suite_version="s1"))
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"double": ["```python\ndef double(n):\n    return n * 2\n```"]}))
    monkeypatch.setenv("EVALRY_DB_WORKER_DSN", db.worker_dsn)
    assert main(["worker", "--once", "--replies", str(replies)]) == 0
    api = PostgresJobQueue(db.app_dsn, tenant_id="acme")
    try:
        (done,) = api.run_jobs("r1")
    finally:
        api.close()
    assert (
        done.state is State.DONE
        and done.result
        and done.result.composite == 1.0
        and done.result.isolation == "rpc"
    )
    monkeypatch.delenv("EVALRY_DB_WORKER_DSN")
    assert (
        main(["worker", "--once", "--replies", str(replies)]) == 2
    )  # no DSN: refuses with a message, not a traceback


def test_calibrations_are_append_only_and_tenant_scoped(db: PgDb) -> None:
    from datetime import UTC, datetime

    from evalry.judge.calibration import CalibrationRecord

    rec = CalibrationRecord(
        judge_version="jv", set_hash="a" * 64, items=20, agreement_within_one=1, stability=1, injection_resistant=True,
        passed=True, calibration_id="c1", created_at=datetime.now(UTC), created_by="alice",
    )  # fmt: skip
    pg = PostgresBackend(db.app_dsn)
    try:
        assert pg.put_calibration("acme", "app", rec) and not pg.put_calibration("acme", "app", rec)
        assert [r.calibration_id for r in pg.list_calibrations("acme", "app")] == ["c1"]
        assert pg.list_calibrations("globex", "app") == []
        with psycopg.connect(db.app_dsn) as conn:
            conn.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
            with pytest.raises(
                (psycopg.errors.InsufficientPrivilege, psycopg.errors.IntegrityConstraintViolation)
            ):  # no grant, and a trigger behind it
                conn.execute("UPDATE judge_calibrations SET passed = false")
    finally:
        pg.close()


def test_labeling_rows_are_append_only_tenant_scoped_and_one_label_per_reviewer(db: PgDb) -> None:
    from datetime import UTC, datetime

    from evalry.evalops import labeling

    now = datetime.now(UTC)
    batch = labeling.LabelBatch(
        batch_id="b1", guideline="g", created_by="boss", created_at=now,
        items=labeling.make_items([labeling.LabelItemIn(prompt="p", code="c")], 0),
    )  # fmt: skip
    label = labeling.Label(batch_id="b1", item_id=0, reviewer="ann", score=4, created_at=now)
    pg = PostgresBackend(db.app_dsn)
    try:
        assert pg.put_label_batch("acme", "app", batch) and not pg.put_label_batch("acme", "app", batch)
        assert pg.put_label("acme", "app", label) and not pg.put_label("acme", "app", label)
        assert [x.score for x in pg.list_labels("acme", "app", "b1")] == [4]
        assert pg.get_label_batch("acme", "app", "b1") == batch
        assert (
            pg.get_label_batch("globex", "app", "b1") is None and pg.list_labels("globex", "app", "b1") == []
        )
        with psycopg.connect(db.app_dsn) as conn:
            conn.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
            with pytest.raises(
                (psycopg.errors.InsufficientPrivilege, psycopg.errors.IntegrityConstraintViolation)
            ):
                conn.execute("UPDATE labels SET reviewer = 'mallory'")  # no grant, and a trigger behind it
    finally:
        pg.close()


def test_dispute_rows_need_a_real_decision_and_are_append_only_and_tenant_scoped(db: PgDb) -> None:
    from datetime import UTC, datetime

    from evalry.evalops.disputes import Dispute, Resolution
    from evalry.gates.hard import GateDecision
    from evalry.schemas import RunRecord

    now = datetime.now(UTC)
    run = RunRecord(run_id="r1", suite_version="s1", started_at=now, results=[])
    decision = GateDecision(
        decision_id="d1", gate="g", rule_hash="h", run_id="r1", suite_version="s1", environment="dev", outcome="block",
        reasons=["x"], waived=[], pass_rate=0.0, samples=1, actor="a", decided_at=now,
    )  # fmt: skip
    dispute = Dispute(
        decision_id="d1", run_id="r1", opened_by="ann", reason="why", task_ids=["t"], created_at=now
    )
    res = Resolution(decision_id="d1", resolved_by="boss", outcome="rejected", rationale="no", created_at=now)
    pg = PostgresBackend(db.app_dsn)
    try:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            pg.put_dispute("acme", "app", dispute)  # no such decision yet
        pg.put_run("acme", "app", run)
        pg.put_decision("acme", "app", decision)
        assert pg.put_dispute("acme", "app", dispute) and not pg.put_dispute("acme", "app", dispute)
        assert pg.get_resolution("acme", "app", "d1") is None
        assert pg.put_resolution("acme", "app", res) and not pg.put_resolution("acme", "app", res)
        assert (
            pg.get_dispute("acme", "app", "d1") == dispute and pg.get_resolution("acme", "app", "d1") == res
        )
        assert pg.list_disputes("acme", "app") == [dispute] and pg.list_disputes("globex", "app") == []
        assert pg.get_dispute("globex", "app", "d1") is None
        with psycopg.connect(db.app_dsn) as conn:
            conn.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
            with pytest.raises(
                (psycopg.errors.InsufficientPrivilege, psycopg.errors.IntegrityConstraintViolation)
            ):
                conn.execute("UPDATE dispute_resolutions SET decision_id = 'x'")
    finally:
        pg.close()


def test_production_rows_are_idempotent_append_only_and_tenant_scoped(db: PgDb) -> None:
    from datetime import UTC, datetime, timedelta

    from evalry.evalops.monitoring import Closure, Incident, Signal

    now = datetime.now(UTC)
    sig = Signal(signal_id="s1", task_id="t", kind="reverted", observed_at=now)
    inc = Incident(incident_id="i1", task_id="t", kind="other", note="n", opened_by="boss", created_at=now)
    closed = Closure(
        incident_id="i1", outcome="not_an_eval_problem", rationale="r", suite_version=None, added_task_ids=[],
        closed_by="boss", created_at=now,
    )  # fmt: skip
    pg = PostgresBackend(db.app_dsn)
    try:
        assert pg.put_signals("acme", "app", [sig, sig.model_copy(update={"signal_id": "s2"})]) == 2
        assert pg.put_signals("acme", "app", [sig]) == 0  # resending is harmless
        since = now - timedelta(days=1)
        assert (
            len(pg.list_signals("acme", "app", since)) == 2 and pg.list_signals("globex", "app", since) == []
        )
        assert pg.list_signals("acme", "app", now + timedelta(days=1)) == []
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            pg.put_closure("acme", "app", closed)  # no such incident yet
        assert pg.put_incident("acme", "app", inc) and not pg.put_incident("acme", "app", inc)
        assert pg.put_closure("acme", "app", closed) and not pg.put_closure("acme", "app", closed)
        assert pg.list_incidents("acme", "app") == [inc] and pg.list_closures("acme", "app") == [closed]
        assert pg.list_incidents("globex", "app") == []
        with psycopg.connect(db.app_dsn) as conn:
            conn.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
            with pytest.raises(
                (psycopg.errors.InsufficientPrivilege, psycopg.errors.IntegrityConstraintViolation)
            ):
                conn.execute("UPDATE production_signals SET kind = 'accepted'")
    finally:
        pg.close()


def test_the_dataset_a_run_declared_survives_the_durable_queue_and_changes_the_job_key(db: PgDb) -> None:
    from evalry.schemas import DatasetRef

    ref = DatasetRef(dataset_id="ds", version="v1", content_hash="a" * 64)
    plain = job_key("app", "s1", "t", 0, Stage.GRADE, "g", "acme")
    assert (
        job_key("app", "s1", "t", 0, Stage.GRADE, "g", "acme", None) == plain
    )  # no dataset: the key is unchanged
    on_ds = job_key("app", "s1", "t", 0, Stage.GRADE, "g", "acme", ref)
    other = job_key("app", "s1", "t", 0, Stage.GRADE, "g", "acme", ref.model_copy(update={"version": "v2"}))
    assert len({plain, on_ds, other}) == 3
    q = worker(db)
    try:
        enqueue(
            db,
            Job(
                key=on_ds, tenant_id="acme", project_id="app", task_id="t", sample=0, run_id="r", dataset=ref
            ),
        )
        enqueue(db, job("u"))
        stored = {j.task_id: j.dataset for j in q.jobs()}
        assert stored == {"t": ref, "u": None}
    finally:
        q.close()


def test_the_held_out_flag_survives_the_durable_queue(db: PgDb) -> None:
    from evalry.schemas import DatasetRef

    ref = DatasetRef(dataset_id="ds", version="v1", content_hash="a" * 64)
    key = job_key("app", "s1", "held_out:h", 0, Stage.GRADE, "g", "acme", ref)
    q = worker(db)
    try:
        enqueue(
            db,
            Job(
                key=key, tenant_id="acme", project_id="app", task_id="h", sample=0, held_out=True, dataset=ref
            ),
        )
        enqueue(db, job("u"))
        assert {j.task_id: j.held_out for j in q.jobs()} == {"h": True, "u": False}
        claimed = q.claim()
        assert claimed is not None and claimed.held_out is (claimed.task_id == "h")
    finally:
        q.close()


def test_a_tenant_over_its_cap_waits_across_projects_and_workers_and_other_tenants_are_not_held_up(
    db: PgDb,
) -> None:
    roomy = ProjectLimits(max_concurrent=10)
    limits = {("acme", "app"): roomy, ("acme", "web"): roomy, ("globex", "app"): roomy}
    one, two = (
        worker(db, limits=limits, tenant_max_concurrent=2),
        worker(db, limits=limits, tenant_max_concurrent=2),
    )
    pg = PostgresBackend(db.app_dsn)
    try:
        pg.create_project("acme", "web")
    finally:
        pg.close()
    try:
        enqueue(db, job("a1"), job("a2"), job("w1", project="web"), job("g1", tenant="globex"))
        taken = [
            one.claim(),
            two.claim(),
            one.claim(),
            two.claim(),
        ]  # different workers, one shared count in the database
        got = {j.task_id: j for j in taken if j}  # tenants are queued in no fixed order, so compare as a set
        assert sorted(got) == ["a1", "a2", "g1"]  # acme is held at 2 whichever worker asks
        assert one.claim() is None and two.claim() is None
        waiting = one.get(next(j.key for j in one.jobs() if j.task_id == "w1"))
        assert waiting.state is State.QUEUED  # queued, not failed
        one.complete(got["a1"].key, result("a1"))  # an acme job finishing frees an acme slot
        assert two.claim().task_id == "w1"  # type: ignore[union-attr]
    finally:
        one.close()
        two.close()


def test_a_cap_below_one_is_refused_before_connecting(db: PgDb) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        PostgresJobQueue(db.worker_dsn, tenant_max_concurrent=0)


def test_the_worker_refuses_a_tenant_cap_below_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    replies = tmp_path / "r.json"
    replies.write_text("{}")
    monkeypatch.setenv("EVALRY_DB_WORKER_DSN", "host=127.0.0.1 port=1 dbname=none")  # never reached
    assert main(["worker", "--once", "--replies", str(replies), "--tenant-max-concurrent", "0"]) == 2
    assert "--tenant-max-concurrent must be at least 1" in capsys.readouterr().err


def test_an_operator_quota_caps_one_tenant_and_queued_counts_waiting_jobs(db: PgDb) -> None:
    pg = PostgresBackend(db.app_dsn, admin_dsn=db.admin_dsn)
    try:
        pg.put_quota(
            "acme", TenantQuota(version=1, max_concurrent=1, max_queued=None, set_by="ops", set_at=NOW)
        )
    finally:
        pg.close()
    roomy = ProjectLimits(max_concurrent=10)
    q = worker(db, limits={("acme", "app"): roomy, ("globex", "app"): roomy}, tenant_max_concurrent=5)
    try:
        enqueue(db, job("a1"), job("a2"), job("g1", tenant="globex"), job("g2", tenant="globex"))
        claimed = [q.claim() for _ in range(4)]
        assert sorted(j.task_id for j in claimed if j) == [
            "a1",
            "g1",
            "g2",
        ]  # acme capped at 1, globex at the default
        assert (q.queued("acme"), q.queued("globex")) == (1, 0)
    finally:
        q.close()
