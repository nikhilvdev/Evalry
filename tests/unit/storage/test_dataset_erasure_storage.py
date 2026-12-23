"""Dataset erasure on every backend, and what PostgreSQL guarantees whatever the Python layer does (migration 0027)."""

from collections.abc import Iterator
from datetime import UTC, date, datetime

import psycopg
import pytest

from evalry import datasets as ds
from evalry.datasets.checks import run_checks
from evalry.retention import DatasetErasure
from evalry.schemas import SuiteSource, Task
from evalry.storage.backend import Backend
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb

NOW = datetime(2026, 12, 12, tzinfo=UTC)
SECRET = "HELD-OUT-ANSWER-7731"


def item(id: str, split: ds.Split = "dev", **content: str) -> ds.DatasetItem:
    typed: dict[str, object] = (
        {"kind": "custom", "data": content} if content else {"kind": "code_task", "prompt": id}
    )
    return ds.DatasetItem.model_validate({
        "id": id, "content": typed, "split": split,
        "provenance": {"source": "synthetic generator", "author": "tester", "licence": "MIT", "created": date(2026, 12, 1), "synthetic": True},
    })  # fmt: skip


def put(b: Backend, tenant: str, name: str = "v1") -> str:
    v = ds.DatasetVersion(
        dataset_id="ds", version=name, created_by="alice", created_at=NOW,
        items=[item("a"), item("b", "validation"), item("h", "held_out", answer=SECRET)],
    )  # fmt: skip
    record, held = ds.split_version(v)
    first = ds.DatasetEvent(dataset_id="ds", version=name, state="draft", actor="alice", at=NOW)
    assert b.put_dataset_version(tenant, "app", record, held, first, run_checks(v))
    return record.content_hash


def suite(b: Backend, tenant: str, name: str, source: SuiteSource | None) -> None:
    tasks = [Task(id="t", prompt="p", tests="assert True", language="python")]
    assert b.put_suite(tenant, "app", name, tasks, "alice", source)


def held(b: Backend, tenant: str) -> list[ds.DatasetItem] | None:
    """Held-out items as the backend returns them; the PostgreSQL application role may not read them, which reads as None."""
    try:
        return b.get_held_out_items(tenant, "app", "ds", "v1")
    except psycopg.errors.InsufficientPrivilege:
        return None


def erase(b: Backend, tenant: str = "acme", version: str = "v1") -> tuple[DatasetErasure, bool] | None:
    return b.erase_dataset(
        tenant, "app", "ds", version, requested_by="admin", requested_at=NOW, reason="ticket 1"
    )


@pytest.fixture
def tenants(backend: Backend) -> Backend:
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
        backend.create_project(t, "app")
    return backend


def test_erasure_empties_the_version_and_its_suites_and_keeps_ids_and_hashes(tenants: Backend) -> None:
    digest = put(tenants, "acme")
    put(tenants, "acme", "v2")  # another version of the same dataset
    suite(tenants, "acme", "from-v1", SuiteSource(dataset_id="ds", version="v1", content_hash=digest))
    suite(tenants, "acme", "from-v2", SuiteSource(dataset_id="ds", version="v2", content_hash="b" * 64))
    suite(tenants, "acme", "by-hand", None)

    found = erase(tenants)
    assert found is not None
    erasure, is_new = found
    assert is_new and (erasure.items, erasure.suites, erasure.content_hash) == (3, ["from-v1"], digest)

    record = tenants.get_dataset_record("acme", "app", "ds", "v1")
    assert (
        record is not None
        and record.items == []
        and record.content_hash == digest
        and record.held_out_count == 1
    )
    assert held(tenants, "acme") in ([], None)
    assert tenants.get_suite("acme", "app", "from-v1") == []
    assert (
        tenants.get_suite_source("acme", "app", "from-v1") is not None
    )  # what it was built from is still known
    assert tenants.get_suite("acme", "app", "from-v2") and tenants.get_suite(
        "acme", "app", "by-hand"
    )  # untouched
    other = tenants.get_dataset_record("acme", "app", "ds", "v2")
    assert other is not None and len(other.items) == 2
    assert tenants.get_dataset_erasure("acme", "app", "ds", "v1") == erasure
    assert tenants.get_dataset_erasure("acme", "app", "ds", "v2") is None


def test_asking_again_returns_the_first_record_and_a_missing_version_is_none(tenants: Backend) -> None:
    put(tenants, "acme")
    first = erase(tenants)
    again = tenants.erase_dataset(
        "acme", "app", "ds", "v1", requested_by="other", requested_at=NOW, reason="different"
    )
    assert first is not None and again is not None and again == (first[0], False)
    assert erase(tenants, version="nope") is None
    assert erase(tenants, tenant="globex") is None  # globex has no such dataset


def test_one_tenants_erasure_never_touches_another_tenants_same_named_dataset(tenants: Backend) -> None:
    put(tenants, "acme")
    put(tenants, "globex")
    erase(tenants)
    record = tenants.get_dataset_record("globex", "app", "ds", "v1")
    assert record is not None and len(record.items) == 2
    assert (
        held(tenants, "globex") != []
    )  # PostgreSQL's application role cannot read held-out items at all (None)
    assert tenants.get_dataset_erasure("globex", "app", "ds", "v1") is None


# -- PostgreSQL: the database refuses what the function does not do ----------------------------------------------------------


@pytest.fixture
def pg(pg_db: PgDb) -> Iterator[PostgresBackend]:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    for t in ("acme", "globex"):
        backend.create_tenant(t, f"{t}-admin")
        backend.create_project(t, "app")
        digest = put(backend, t)
        suite(backend, t, "s1", SuiteSource(dataset_id="ds", version="v1", content_hash=digest))
    try:
        yield backend
    finally:
        backend.close()


def as_app(db: PgDb, tenant: str | None) -> psycopg.Connection:
    conn = psycopg.connect(db.app_dsn, autocommit=True)
    if tenant:
        conn.execute("SELECT set_config('evalry.tenant_id', %s, false)", (tenant,))
    return conn


def test_the_application_role_cannot_change_or_delete_dataset_content_directly(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    with as_app(pg_db, "acme") as c:
        for sql in (
            "UPDATE dataset_versions SET items = '[]'",
            "DELETE FROM dataset_held_out",
            "UPDATE suites SET tasks = '[]'",
            "DELETE FROM dataset_erasures",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(sql)


def test_even_the_owner_cannot_change_content_outside_the_function(pg_db: PgDb, pg: PostgresBackend) -> None:
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c:
        for sql in (
            "UPDATE dataset_versions SET items = '[]'",
            "DELETE FROM dataset_held_out",
            "UPDATE suites SET tasks = '[]'",
        ):
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation, match="immutable"):
                c.execute(sql)


def test_the_function_works_only_on_the_tenant_bound_to_the_session(pg_db: PgDb, pg: PostgresBackend) -> None:
    # no tenant bound: refused outright
    with (
        as_app(pg_db, None) as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="no tenant is bound"),
    ):
        c.execute("SELECT evalry_erase_dataset('app', 'ds', 'v1', 'x', now(), 'r')")
    with as_app(pg_db, "globex") as c:  # bound to globex, naming acme's project: finds nothing of acme's
        assert c.execute("SELECT evalry_erase_dataset('nope', 'ds', 'v1', 'x', now(), 'r')").fetchone() == (
            None,
        )
    acme = pg.get_dataset_record("acme", "app", "ds", "v1")
    assert acme is not None and len(acme.items) == 2  # acme untouched by the attempts


def test_erasing_leaves_the_flag_off_so_later_changes_are_refused_again(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    assert erase(pg) is not None
    with as_app(pg_db, "acme") as c:
        assert c.execute("SELECT current_setting('evalry.erasing', true)").fetchone() in (
            ("off",),
            ("",),
            (None,),
        )
    with (
        psycopg.connect(pg_db.admin_dsn, autocommit=True) as c,
        pytest.raises(psycopg.errors.IntegrityConstraintViolation),
    ):
        c.execute("UPDATE dataset_versions SET items = '[]' WHERE dataset_id = 'ds'")


def test_in_postgres_the_erasure_empties_the_rows_of_one_tenant_only(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    assert erase(pg) is not None
    with psycopg.connect(pg_db.admin_dsn) as c:
        rows = {
            t: (
                c.execute(
                    "SELECT jsonb_array_length(items) FROM dataset_versions WHERE tenant_id = %s", (t,)
                ).fetchone(),
                c.execute("SELECT count(*) FROM dataset_held_out WHERE tenant_id = %s", (t,)).fetchone(),
                c.execute(
                    "SELECT jsonb_array_length(tasks) FROM suites WHERE tenant_id = %s", (t,)
                ).fetchone(),
            )
            for t in ("acme", "globex")
        }
    assert rows["acme"] == ((0,), (0,), (0,))  # items, held-out rows and suite tasks are all gone
    assert rows["globex"] == ((2,), (1,), (1,))  # the other tenant's identical dataset is untouched
