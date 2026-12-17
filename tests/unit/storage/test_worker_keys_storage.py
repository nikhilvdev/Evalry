"""What every storage backend guarantees for worker keys, and what PostgreSQL guarantees whatever the Python layer does (migration 0021)."""

from collections.abc import Iterator

import psycopg
import pytest

from evalry.gates.attestation import WorkerKey, WorkerKeyRevocation, new_keypair
from evalry.storage.backend import Backend
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.regression_runs import NOW


def key(worker_id: str = "w1", note: str = "") -> WorkerKey:
    return WorkerKey(
        worker_id=worker_id,
        public_key=new_keypair()[1].decode(),
        registered_by="admin",
        registered_at=NOW,
        note=note,
    )


def revocation(worker_id: str = "w1", reason: str = "lost") -> WorkerKeyRevocation:
    return WorkerKeyRevocation(worker_id=worker_id, revoked_by="admin", revoked_at=NOW, reason=reason)


@pytest.fixture
def tenants(backend: Backend) -> Backend:
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
    return backend


def test_a_key_round_trips_and_a_worker_id_is_never_stored_twice(tenants: Backend) -> None:
    first = key("w1", note="node 3")
    assert tenants.put_worker_key("acme", first)
    assert not tenants.put_worker_key("acme", key("w1"))  # the id is taken, whatever the key
    assert tenants.put_worker_key("acme", key("a0"))
    stored = tenants.list_worker_keys("acme")
    assert [k.worker_id for k in stored] == ["a0", "w1"]
    assert stored[1] == first  # the key, who registered it, when and the note come back as written


def test_a_revocation_needs_a_key_and_happens_once(tenants: Backend) -> None:
    assert not tenants.put_worker_key_revocation("acme", revocation("w1"))  # nothing to revoke yet
    assert tenants.put_worker_key("acme", key("w1"))
    assert tenants.put_worker_key_revocation("acme", revocation("w1", "lost"))
    assert not tenants.put_worker_key_revocation(
        "acme", revocation("w1", "another reason")
    )  # no second revocation
    [stored] = tenants.list_worker_key_revocations("acme")
    assert stored == revocation("w1", "lost")  # the first one stands
    assert [k.worker_id for k in tenants.list_worker_keys("acme")] == ["w1"]  # revoking never removes the key


def test_one_tenants_keys_and_revocations_are_invisible_to_another(tenants: Backend) -> None:
    assert tenants.put_worker_key("acme", key("w1"))
    assert tenants.put_worker_key_revocation("acme", revocation("w1"))
    assert tenants.list_worker_keys("globex") == [] and tenants.list_worker_key_revocations("globex") == []
    assert not tenants.put_worker_key_revocation("globex", revocation("w1"))  # globex has no w1 to revoke
    assert tenants.put_worker_key("globex", key("w1"))  # and the id is free there
    assert tenants.list_worker_key_revocations("globex") == []


# --- what the database itself enforces ------------------------------------------------------------------------------------


@pytest.fixture
def pg(pg_db: PgDb) -> Iterator[PostgresBackend]:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
    try:
        yield backend
    finally:
        backend.close()


def as_tenant(pg_db: PgDb, tenant: str) -> psycopg.Connection[tuple[object, ...]]:
    """The application role bound to one tenant, as a request is: it can do exactly what the grants and policies allow."""
    conn = psycopg.connect(pg_db.app_dsn, autocommit=False)
    conn.execute("SELECT set_config('evalry.tenant_id', %s, false)", (tenant,))
    return conn


def test_a_stored_key_and_revocation_can_be_neither_changed_nor_deleted(
    pg: PostgresBackend, pg_db: PgDb
) -> None:
    assert pg.put_worker_key("acme", key("w1")) and pg.put_worker_key_revocation("acme", revocation("w1"))
    for sql in (
        "UPDATE worker_keys SET worker_key = '{}'::jsonb WHERE worker_id = 'w1'",
        "DELETE FROM worker_keys WHERE worker_id = 'w1'",
        "UPDATE worker_key_revocations SET revocation = '{}'::jsonb WHERE worker_id = 'w1'",
        "DELETE FROM worker_key_revocations WHERE worker_id = 'w1'",
    ):
        with as_tenant(pg_db, "acme") as conn, pytest.raises(psycopg.Error):
            conn.execute(sql)
    assert [k.worker_id for k in pg.list_worker_keys("acme")] == ["w1"]


def test_a_tenant_cannot_read_or_write_another_tenants_keys_even_with_raw_sql(
    pg: PostgresBackend, pg_db: PgDb
) -> None:
    assert pg.put_worker_key("acme", key("w1"))
    with as_tenant(pg_db, "globex") as conn:
        assert conn.execute("SELECT count(*) FROM worker_keys").fetchone() == (
            0,
        )  # row-level security hides acme's row
    with as_tenant(pg_db, "globex") as conn, pytest.raises(psycopg.Error):
        conn.execute(  # writing a row that names another tenant is refused, not silently dropped
            "INSERT INTO worker_keys (tenant_id, worker_id, registered_at, worker_key) VALUES ('acme', 'x', now(), '{}')"
        )


def test_the_database_refuses_a_revocation_of_a_missing_key_and_a_malformed_worker_id(
    pg: PostgresBackend, pg_db: PgDb
) -> None:
    with as_tenant(pg_db, "acme") as conn, pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(
            "INSERT INTO worker_key_revocations (tenant_id, worker_id, revoked_at, revocation) "
            "VALUES ('acme', 'ghost', now(), '{}')"
        )
    with as_tenant(pg_db, "acme") as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO worker_keys (tenant_id, worker_id, registered_at, worker_key) "
            "VALUES ('acme', '../etc', now(), '{}')"
        )
