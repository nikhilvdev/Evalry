"""What the database itself guarantees for datasets (migration 0011), independent of the Python access layer."""

from collections.abc import Iterator
from datetime import UTC, date, datetime

import psycopg
import pytest

from evalry import datasets as ds
from evalry.datasets.checks import run_checks
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.dataset_versions import with_tests

SECRET = "HELD-OUT-ANSWER-7731"
NOW = datetime(2026, 12, 12, tzinfo=UTC)


def item(id: str, split: ds.Split = "dev", **content: str) -> ds.DatasetItem:
    typed: dict[str, object] = (
        {"kind": "custom", "data": content} if content else {"kind": "code_task", "prompt": id}
    )
    return ds.DatasetItem.model_validate({
        "id": id, "content": typed, "split": split,
        "provenance": {
            "source": "synthetic generator", "author": "tester", "licence": "MIT",
            "created": date(2026, 12, 1), "synthetic": True,
        },
    })  # fmt: skip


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
        assert record is not None and held is not None
        held_content = held[0].content
        assert isinstance(held_content, ds.CustomContent) and held_content.data == {"answer": SECRET}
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


# -- the worker path for reference validation (migration 0014) -----------------------------------------------------------------


def fake_runner(code: str, tests: str) -> bool:
    return "BUG" not in code


def test_a_worker_finds_waiting_versions_across_tenants_and_files_the_result(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    from evalry.datasets.validation import validate_pending

    put(pg, "acme", with_tests())
    put(pg, "globex", with_tests())
    assert (
        pg.list_pending_validations(10) == []
    )  # the API role sees no work: it has no tenant bound and no worker policy
    worker = PostgresBackend(pg_db.worker_dsn)
    try:
        assert {(p.tenant_id, p.dataset_id, p.version) for p in worker.list_pending_validations(10)} == {
            ("acme", "dv", "t1"), ("globex", "dv", "t1"),
        }  # fmt: skip
        assert (
            validate_pending(worker, fake_runner, ran_by="worker-9") == 2
        )  # held-out items were read and validated too
        assert worker.list_pending_validations(10) == []
    finally:
        worker.close()
    latest = pg.list_check_reports("acme", "app", "dv", "t1")[-1]
    reference = next(r for r in latest.results if r.check == "reference_validation")
    assert latest.ran_by == "worker-9" and reference.status == "passed"
    assert (
        len(pg.list_check_reports("acme", "app", "dv", "t1")) == 2
    )  # appended, the API's own report is still there


def test_a_scoped_worker_serves_only_the_tenant_it_is_mapped_to(pg_db: PgDb, pg: PostgresBackend) -> None:
    from evalry.datasets.validation import validate_pending

    put(pg, "acme", with_tests())
    put(pg, "globex", with_tests())
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as c:
        c.execute("INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme')")
    scoped, unscoped = PostgresBackend(pg_db.scoped_worker_dsn("acme")), PostgresBackend(pg_db.worker_dsn)
    try:
        assert [(p.tenant_id, p.version) for p in scoped.list_pending_validations(10)] == [("acme", "t1")]
        assert validate_pending(scoped, fake_runner, ran_by="scoped") == 1
        assert [p.tenant_id for p in unscoped.list_pending_validations(10)] == [
            "globex"
        ]  # globex was left alone
        foreign = pg.list_check_reports("globex", "app", "dv", "t1")[-1].model_copy(
            update={"ran_by": "intruder"}
        )
        assert not scoped.complete_validation(
            "globex", "app", foreign
        )  # it cannot even see globex's latest report
    finally:
        scoped.close()
        unscoped.close()
    with psycopg.connect(pg_db.scoped_worker_dsn("acme")) as c:
        c.execute(
            "SELECT set_config('evalry.tenant_id', 'globex', false)"
        )  # lying about the tenant does not help
        assert c.execute(
            "SELECT count(*) FROM dataset_check_reports WHERE tenant_id = 'globex'"
        ).fetchone() == (0,)
    assert [r.ran_by for r in pg.list_check_reports("globex", "app", "dv", "t1")] == ["api"]


def test_a_worker_can_read_and_append_reports_but_never_change_or_delete_one(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    put(pg, "acme", with_tests())
    for sql in ("UPDATE dataset_check_reports SET report = '{}'", "DELETE FROM dataset_check_reports"):
        with psycopg.connect(pg_db.worker_dsn) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql)


def test_concurrent_workers_file_exactly_one_verdict_per_version(pg_db: PgDb, pg: PostgresBackend) -> None:
    import threading

    from evalry.datasets.checks import CheckReport, CheckResult

    def passed_report(name: str) -> CheckReport:
        latest = pg.list_check_reports("acme", "app", "dv", name)[-1]
        results = [
            CheckResult(check="reference_validation", status="passed")
            if r.check == "reference_validation"
            else r
            for r in latest.results
        ]
        return latest.model_copy(update={"results": results})

    names = [f"t{i}" for i in range(1, 5)]
    for n in names:
        put(pg, "acme", with_tests(n))
    workers = [PostgresBackend(pg_db.worker_dsn), PostgresBackend(pg_db.worker_dsn)]
    outcomes: dict[str, list[bool]] = {n: [] for n in names}
    try:
        for n in names:
            report, barrier = passed_report(n), threading.Barrier(2)

            def file(w: PostgresBackend, name: str, report: CheckReport, barrier: threading.Barrier) -> None:
                barrier.wait()  # both workers file at the same instant
                outcomes[name].append(w.complete_validation("acme", "app", report))

            threads = [threading.Thread(target=file, args=(w, n, report, barrier)) for w in workers]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        for w in workers:
            w.close()
    assert all(sorted(v) == [False, True] for v in outcomes.values()), outcomes  # never two verdicts
    for n in names:
        assert len(pg.list_check_reports("acme", "app", "dv", n)) == 2


def test_a_worker_resolves_a_held_out_task_the_api_role_can_only_name(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    from evalry.datasets.heldout import HeldOutTasks
    from evalry.schemas import DatasetRef

    put(pg, "acme", with_tests())
    record = pg.get_dataset_record("acme", "app", "dv", "t1")
    assert record and record.held_out_tags == {"h": []}  # labels survive the database too
    assert record.held_out_gradable == ["h"]  # the API can name the held-out task...
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # ...but never read it: its role has no SELECT
        pg.get_held_out_items("acme", "app", "dv", "t1")
    ref = DatasetRef(dataset_id="dv", version="t1", content_hash=record.content_hash)
    worker = PostgresBackend(pg_db.worker_dsn)
    try:
        task = HeldOutTasks(worker).get("acme", "app", ref, "h")
        assert (task.id, task.tests, task.reference) == ("h", "assert True", "return 2")
        with pytest.raises(ValueError, match="no longer has the content hash"):
            HeldOutTasks(worker).get("acme", "app", ref.model_copy(update={"content_hash": "0" * 64}), "h")
        with pytest.raises(ValueError, match="was not found"):
            HeldOutTasks(worker).get("globex", "app", ref, "h")  # another tenant's version is not this one
    finally:
        worker.close()
