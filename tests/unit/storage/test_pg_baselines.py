"""What the database guarantees for baselines (migration 0019), whatever the Python layer does."""

from collections.abc import Iterator

import psycopg
import pytest

from evalry.gates.baseline import Baseline, Retirement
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


def retirement(baseline_id: str = "b1", reason: str = "the model changed") -> Retirement:
    return Retirement(baseline_id=baseline_id, retired_by="boss", retired_at=NOW, reason=reason)


def test_a_retirement_round_trips_and_a_baseline_is_retired_only_once(pg: PostgresBackend) -> None:
    pg.put_baseline("acme", "app", baseline())
    assert pg.get_retirement("acme", "app", "b1") is None
    assert pg.put_retirement("acme", "app", retirement())
    assert not pg.put_retirement(
        "acme", "app", retirement(reason="another reason")
    )  # retiring happens once, whatever the reason
    assert pg.get_retirement("acme", "app", "b1") == retirement()
    pg.put_baseline("acme", "app", baseline("b2"))
    pg.put_retirement("acme", "app", retirement("b2"))
    assert [r.baseline_id for r in pg.list_retirements("acme", "app")] == ["b1", "b2"]
    assert pg.get_baseline("acme", "app", "b1") == baseline()  # the approval itself never changed


def test_a_retirement_must_point_at_a_baseline_and_stays_in_its_tenant(pg: PostgresBackend) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg.put_retirement("acme", "app", retirement("never-approved"))
    pg.put_baseline("acme", "app", baseline())
    pg.put_retirement("acme", "app", retirement())
    assert pg.get_retirement("globex", "app", "b1") is None and pg.list_retirements("globex", "app") == []
    pg.put_baseline("globex", "app", baseline())
    assert pg.put_retirement(
        "globex", "app", retirement()
    )  # the same id in another tenant is a different baseline


def test_a_retirement_cannot_be_changed_or_deleted_by_anyone(pg_db: PgDb, pg: PostgresBackend) -> None:
    pg.put_baseline("acme", "app", baseline())
    pg.put_retirement("acme", "app", retirement())
    with psycopg.connect(pg_db.app_dsn, autocommit=True) as app:
        app.execute("SELECT set_config('evalry.tenant_id', 'acme', false)")
        for sql in ("UPDATE baseline_retirements SET retired_at = now()", "DELETE FROM baseline_retirements"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(sql)
    with psycopg.connect(pg_db.admin_dsn, autocommit=True) as admin:
        for sql in ("UPDATE baseline_retirements SET retired_at = now()", "DELETE FROM baseline_retirements"):
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
                admin.execute(sql)
        with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
            admin.execute("DELETE FROM baselines")  # and the baseline it points at is just as fixed
    assert pg.get_retirement("acme", "app", "b1") == retirement()
