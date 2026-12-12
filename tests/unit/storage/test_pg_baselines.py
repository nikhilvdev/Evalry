"""What the database guarantees for baselines (migration 0019), whatever the Python layer does."""

from collections.abc import Iterator

import psycopg
import pytest

from evalry.gates.baseline import Baseline
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.regression_runs import NOW, make_run, tasks


def baseline(baseline_id: str = "b1", run_id: str = "base") -> Baseline:
    return Baseline(
        baseline_id=baseline_id, run_id=run_id, suite_version="s1", environment="production", approved_by="boss",
        approved_at=NOW,
    )  # fmt: skip


@pytest.fixture
def pg(pg_db: PgDb) -> Iterator[PostgresBackend]:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    for tenant in ("acme", "globex"):
        backend.create_tenant(tenant, f"{tenant}-admin")
        backend.create_project(tenant, "app")
        assert backend.put_run(tenant, "app", make_run("base", tasks(3), platform_graded=True))
    try:
        yield backend
    finally:
        backend.close()


def test_a_baseline_round_trips_and_the_same_id_is_never_stored_twice(pg: PostgresBackend) -> None:
    assert pg.put_baseline("acme", "app", baseline())
    assert not pg.put_baseline("acme", "app", baseline())  # the id is taken
    assert pg.get_baseline("acme", "app", "b1") == baseline()
    assert pg.put_baseline("acme", "app", baseline("a0"))
    assert [b.baseline_id for b in pg.list_baselines("acme", "app")] == ["a0", "b1"]
    assert pg.get_baseline("acme", "app", "nope") is None


def test_baselines_are_tenant_scoped(pg: PostgresBackend) -> None:
    pg.put_baseline("acme", "app", baseline())
    assert pg.get_baseline("globex", "app", "b1") is None and pg.list_baselines("globex", "app") == []
    assert pg.put_baseline(
        "globex", "app", baseline()
    )  # the same id in another tenant is a different baseline


def test_a_baseline_must_point_at_a_run_that_exists(pg: PostgresBackend) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg.put_baseline("acme", "app", baseline("ghost", run_id="no-such-run"))


def test_a_baseline_cannot_be_changed_or_deleted_even_by_a_superuser(
    pg_db: PgDb, pg: PostgresBackend
) -> None:
    pg.put_baseline("acme", "app", baseline())
    with psycopg.connect(pg_db.app_dsn, autocommit=True) as app:
        app.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
        for sql in ("UPDATE baselines SET run_id = 'x'", "DELETE FROM baselines"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(sql)  # the application role was never granted either
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as admin:
        for sql in ("UPDATE baselines SET run_id = 'x'", "DELETE FROM baselines"):
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
                admin.execute(sql)  # and the trigger stops the owner too
    assert pg.get_baseline("acme", "app", "b1") == baseline()
