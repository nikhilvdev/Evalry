"""What the database itself guarantees for datasets (migration 0011), independent of the Python access layer."""

from collections.abc import Iterator
from datetime import UTC, date, datetime

import psycopg
import pytest

from evalry import datasets as ds
from evalry.dataset_checks import run_checks
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb

SECRET = "HELD-OUT-ANSWER-7731"
NOW = datetime(2026, 12, 12, tzinfo=UTC)


def item(id: str, split: ds.Split = "dev", **content: str) -> ds.DatasetItem:
    return ds.DatasetItem(
        id=id, content=content or {"prompt": id}, split=split,
        provenance=ds.Provenance(
            source="synthetic generator", author="tester", licence="MIT", created=date(2026, 12, 1), synthetic=True
        ),
    )  # fmt: skip


def make_version(name: str = "v1") -> ds.DatasetVersion:
    return ds.DatasetVersion(
        dataset_id="ds", version=name, created_by="alice", created_at=NOW,
        items=[item("a"), item("b", "validation"), item("h", "held_out", answer=SECRET)],
    )  # fmt: skip


def put(pg: PostgresBackend, tenant: str, v: ds.DatasetVersion) -> None:
    record, held = ds.split_version(v)
    first = ds.DatasetEvent(dataset_id=v.dataset_id, version=v.version, state="draft", actor="alice", at=NOW)
    assert pg.put_dataset_version(tenant, "app", record, held, first, run_checks(v))


@pytest.fixture
def pg(pg_db: PgDb) -> Iterator[PostgresBackend]:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    for tenant in ("acme", "globex"):
        backend.create_tenant(tenant, f"{tenant}-admin")
        backend.create_project(tenant, "app")
    put(backend, "acme", make_version())
    put(backend, "globex", make_version())
    try:
        yield backend
    finally:
        backend.close()


def as_tenant(dsn: str, tenant: str) -> psycopg.Connection:
    conn = psycopg.connect(dsn)
    conn.execute("SELECT set_config('evalry.tenant_id', %s, false)", (tenant,))
    return conn


def test_the_api_role_can_write_but_never_read_held_out_items(pg_db: PgDb, pg: PostgresBackend) -> None:
    with as_tenant(pg_db.app_dsn, "acme") as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT items FROM dataset_held_out")
    with as_tenant(pg_db.app_dsn, "acme") as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT count(*) FROM dataset_held_out")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg.get_held_out_items(
            "acme", "app", "ds", "v1"
        )  # the application code path is refused by the database too
    record = pg.get_dataset_record("acme", "app", "ds", "v1")
    assert record is not None and SECRET not in record.model_dump_json()
    with as_tenant(pg_db.app_dsn, "acme") as c:
        assert SECRET not in str(c.execute("SELECT items FROM dataset_versions").fetchall())


def test_the_worker_role_reads_held_out_items_and_can_rebuild_the_exact_version(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    worker = PostgresBackend(pg_db.worker_dsn)
    try:
        record = worker.get_dataset_record("acme", "app", "ds", "v1")
        held = worker.get_held_out_items("acme", "app", "ds", "v1")
        assert record is not None and held is not None and held[0].content == {"answer": SECRET}
        assert ds.merge(record, held).content_hash == make_version().content_hash
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # a worker reads; it never writes
            put(worker, "acme", make_version("v9"))
    finally:
        worker.close()


def test_a_scoped_worker_reads_only_its_own_tenants_held_out_items(pg_db: PgDb, pg: PostgresBackend) -> None:
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c:
        c.execute("INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme')")
    acme = PostgresBackend(pg_db.scoped_worker_dsn("acme"))
    globex = PostgresBackend(pg_db.scoped_worker_dsn("globex"))  # a role with no tenant mapped
    try:
        assert acme.get_held_out_items("acme", "app", "ds", "v1") is not None
        assert acme.get_held_out_items("globex", "app", "ds", "v1") is None  # invisible, not merely refused
        assert acme.get_dataset_record("globex", "app", "ds", "v1") is None
        assert globex.get_held_out_items("globex", "app", "ds", "v1") is None
        assert globex.get_held_out_items("acme", "app", "ds", "v1") is None
    finally:
        acme.close()
        globex.close()


def test_one_tenant_cannot_read_or_write_another_tenants_datasets(pg_db: PgDb, pg: PostgresBackend) -> None:
    with as_tenant(pg_db.app_dsn, "acme") as c:
        assert c.execute("SELECT DISTINCT tenant_id FROM dataset_versions").fetchall() == [("acme",)]
        assert c.execute("SELECT count(*) FROM dataset_events WHERE tenant_id = 'globex'").fetchone() == (0,)
    with (
        as_tenant(pg_db.app_dsn, "acme") as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):  # row-level security refuses the foreign row
        c.execute(
            "INSERT INTO dataset_held_out (tenant_id, project_id, dataset_id, version, items) "
            "VALUES ('globex', 'app', 'ds', 'v1', '[]')"
        )


def test_versions_held_out_items_and_events_cannot_be_changed_or_deleted(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    statements = [
        "UPDATE dataset_versions SET created_by = 'mallory'",
        "DELETE FROM dataset_versions",
        "UPDATE dataset_held_out SET items = '[]'",
        "DELETE FROM dataset_held_out",
        "UPDATE dataset_events SET event = '{}'",
        "DELETE FROM dataset_events",
    ]
    for sql in statements:
        with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c, pytest.raises(psycopg.Error):
            c.execute(sql)  # even the admin role: the trigger forbids it, so history cannot be rewritten
    assert pg.get_dataset_record("acme", "app", "ds", "v1") is not None


def test_events_come_back_oldest_first_and_an_unknown_version_has_none(pg: PostgresBackend) -> None:
    for state in ("review", "approved"):
        assert pg.put_dataset_event(
            "acme",
            "app",
            ds.DatasetEvent(dataset_id="ds", version="v1", state=state, actor="bob", at=NOW),
        )
    assert [e.state for e in pg.list_dataset_events("acme", "app", "ds", "v1")] == [
        "draft",
        "review",
        "approved",
    ]
    assert not pg.put_dataset_event(
        "acme", "app", ds.DatasetEvent(dataset_id="ds", version="nope", state="review", actor="bob", at=NOW)
    )
    assert pg.list_dataset_events("acme", "app", "ds", "nope") == []


def test_a_version_cannot_be_created_twice_and_the_first_copy_survives(pg: PostgresBackend) -> None:
    other = ds.DatasetVersion(
        dataset_id="ds", version="v1", items=[item("z")], created_by="mallory", created_at=NOW
    )
    record, held = ds.split_version(other)
    first = ds.DatasetEvent(dataset_id="ds", version="v1", state="draft", actor="mallory", at=NOW)
    assert not pg.put_dataset_version("acme", "app", record, held, first, run_checks(other))
    kept = pg.get_dataset_record("acme", "app", "ds", "v1")
    assert kept is not None and kept.created_by == "alice"
    assert (
        len(pg.list_dataset_events("acme", "app", "ds", "v1")) == 1
    )  # the refused attempt left no event behind


def test_check_reports_are_append_only_and_tenant_scoped(pg_db: PgDb, pg: PostgresBackend) -> None:
    first = pg.list_check_reports("acme", "app", "ds", "v1")
    assert (
        len(first) == 1 and first[0].content_hash == make_version().content_hash
    )  # written with the version
    assert pg.put_check_report("acme", "app", first[0].model_copy(update={"ran_at": NOW}))
    assert len(pg.list_check_reports("acme", "app", "ds", "v1")) == 2
    for sql in ("UPDATE dataset_check_reports SET report = '{}'", "DELETE FROM dataset_check_reports"):
        with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c, pytest.raises(psycopg.Error):
            c.execute(sql)  # even the admin role: the trigger forbids rewriting history
    with as_tenant(pg_db.app_dsn, "acme") as c:
        assert c.execute("SELECT DISTINCT tenant_id FROM dataset_check_reports").fetchall() == [("acme",)]
