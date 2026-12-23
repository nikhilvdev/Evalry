"""Binding a worker id to a database login (migration 0026): a signed result completes only from the bound login."""

from collections.abc import Iterator

import psycopg
import pytest

from evalry.gates.attestation import WorkerKey, new_keypair
from evalry.schemas import SampleResult, WorkerAttestation
from evalry.storage.pgjobs import PostgresJobQueue
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.pgjobs import enqueue, job
from tests.helpers.regression_runs import NOW


def signed(worker_id: str | None, task: str = "t") -> SampleResult:
    return SampleResult(
        task_id=task, task_hash="h", sample=0, generator_model="m", code="c", scores=[], composite=1,
        attestation=WorkerAttestation(worker_id=worker_id, signature="aa") if worker_id else None,
    )  # fmt: skip


@pytest.fixture
def pg(pg_db: PgDb) -> Iterator[PostgresBackend]:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
        backend.create_project(t, "app")
    for worker_id in ("w1", "w2"):
        backend.put_worker_key(
            "acme",
            WorkerKey(
                worker_id=worker_id,
                public_key=new_keypair()[1].decode(),
                registered_by="admin",
                registered_at=NOW,
            ),
        )
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c:
        c.execute(
            "INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme'), ('evalry_w_globex', 'globex')"
        )
    yield backend
    backend.close()


def complete_as(db: PgDb, tenant: str, result: SampleResult) -> None:
    q = PostgresJobQueue(db.scoped_worker_dsn(tenant))
    try:
        claimed = q.claim()
        assert claimed is not None
        q.complete(claimed.key, result)
    finally:
        q.close()


def state(db: PgDb, task: str = "t") -> str:
    with psycopg.connect(db.admin_dsn) as c:
        row = c.execute("SELECT state FROM jobs WHERE task_id = %s", (task,)).fetchone()
    assert row
    return str(row[0])


def test_a_tenant_with_no_binding_completes_signed_results_as_before(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    enqueue(pg_db, job("t"))
    complete_as(pg_db, "acme", signed("w1"))
    assert state(pg_db) == "done"


def test_a_signed_result_completes_only_from_the_login_bound_to_its_worker(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    assert pg.bind_worker_login("acme", "w1", "evalry_w_acme") is None
    enqueue(pg_db, job("t"))
    complete_as(pg_db, "acme", signed("w1"))  # bound login, bound worker
    assert state(pg_db) == "done"


def test_a_stolen_key_used_from_another_login_is_refused_by_the_database(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    pg.bind_worker_login("acme", "w1", "evalry_w_acme")
    pg.bind_worker_login("acme", "w2", "evalry_worker")  # w2 belongs to a different login
    enqueue(pg_db, job("t"))
    q = PostgresJobQueue(pg_db.scoped_worker_dsn("acme"))
    try:
        claimed = q.claim()
        assert claimed is not None
        with pytest.raises(
            psycopg.errors.InsufficientPrivilege,
            match="worker w2 is not bound to database login evalry_w_acme",
        ):
            q.complete(claimed.key, signed("w2"))  # the acme login signing as w2
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            q.complete(claimed.key, signed("nobody"))  # an unbound worker id is refused too
        assert state(pg_db) == "running"  # nothing was accepted
        q.complete(claimed.key, signed("w1"))  # its own worker id still works
    finally:
        q.close()
    assert state(pg_db) == "done"


def test_an_unsigned_result_is_not_blocked_by_bindings(pg_db: PgDb, pg: PostgresBackend) -> None:
    pg.bind_worker_login("acme", "w1", "evalry_w_acme")
    enqueue(pg_db, job("t"))
    complete_as(
        pg_db, "acme", signed(None)
    )  # nothing to impersonate; the gate does not count it as held-out anyway
    assert state(pg_db) == "done"


def test_bindings_are_per_tenant(pg_db: PgDb, pg: PostgresBackend) -> None:
    pg.bind_worker_login("acme", "w1", "evalry_w_acme")
    enqueue(pg_db, job("g", tenant="globex"))
    complete_as(pg_db, "globex", signed("w9", task="g"))  # globex has no bindings, so it is not checked
    assert state(pg_db, "g") == "done"


def test_rebinding_replaces_the_login_and_unbinding_reports_what_is_left(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    assert pg.bind_worker_login("acme", "w1", "evalry_worker") is None
    assert pg.bind_worker_login("acme", "w1", "evalry_w_acme") == "evalry_worker"
    pg.bind_worker_login("acme", "w2", "evalry_w_acme")
    assert pg.unbind_worker_login("acme", "w1") == 1
    assert pg.unbind_worker_login("acme", "w1") is None  # already gone
    assert pg.unbind_worker_login("acme", "w2") == 0  # the check is off again for acme


def test_binding_needs_a_registered_key_and_a_real_login(pg: PostgresBackend) -> None:
    with pytest.raises(ValueError, match="no registered key"):
        pg.bind_worker_login("acme", "ghost", "evalry_w_acme")
    with pytest.raises(ValueError, match="does not exist or cannot log in"):
        pg.bind_worker_login("acme", "w1", "no_such_role")
    with pytest.raises(ValueError, match="does not exist or cannot log in"):
        pg.bind_worker_login("acme", "w1", "evalry_worker_scoped")  # a group role cannot log in


def test_no_application_or_worker_role_can_read_or_change_the_bindings(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    pg.bind_worker_login("acme", "w1", "evalry_w_acme")
    for dsn in (pg_db.app_dsn, pg_db.worker_dsn, pg_db.scoped_worker_dsn("acme")):
        with psycopg.connect(dsn, autocommit=True) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT * FROM worker_logins")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("DELETE FROM worker_logins")
