"""``evalry dataset-validate``: configuration errors, a real worker role filing a report, and a sandbox that is down."""

from collections.abc import Iterator

import pytest

from evalry import datasets as ds
from evalry.cli import main
from evalry.datasets.checks import CheckReport, SandboxUnavailable, run_checks
from evalry.storage.pgstore import PostgresBackend
from tests.conftest import PgDb
from tests.helpers.dataset_versions import NOW, with_tests

TARGET = "evalry.cli.commands.datasets"


def fake_runner(code: str, tests: str) -> bool:
    return "BUG" not in code


@pytest.fixture
def api(pg_db: PgDb, monkeypatch: pytest.MonkeyPatch) -> Iterator[PostgresBackend]:
    """The API's own backend with one tenant and one version that waits for a worker; the worker DSN is in the environment."""
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    backend.create_tenant("acme", "admin")
    backend.create_project("acme", "app")
    v = with_tests("t1")
    record, held = ds.split_version(v)
    first = ds.DatasetEvent(dataset_id="dv", version="t1", state="draft", actor="alice", at=NOW)
    assert backend.put_dataset_version("acme", "app", record, held, first, run_checks(v))
    monkeypatch.setenv("EVALRY_DB_WORKER_DSN", pg_db.worker_dsn)
    monkeypatch.setattr(f"{TARGET}.reap_orphans", list)  # no Docker in these tests
    try:
        yield backend
    finally:
        backend.close()


def latest(backend: PostgresBackend) -> CheckReport:
    return backend.list_check_reports("acme", "app", "dv", "t1")[-1]


def test_it_needs_the_worker_dsn_and_sensible_numbers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("EVALRY_DB_WORKER_DSN", raising=False)
    assert main(["dataset-validate", "--once"]) == 2
    assert "EVALRY_DB_WORKER_DSN" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_DB_WORKER_DSN", "host=nowhere")
    assert main(["dataset-validate", "--once", "--limit", "0"]) == 2
    assert main(["dataset-validate", "--once", "--timeout", "0"]) == 2
    assert "--limit must be at least 1" in capsys.readouterr().err


def test_it_refuses_a_superuser_connection(
    pg_db: PgDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_DB_WORKER_DSN", pg_db.admin_dsn)  # it would bypass row-level security
    assert main(["dataset-validate", "--once"]) == 2
    assert "UnsafeConnection" in capsys.readouterr().err


def test_a_real_worker_role_files_the_report_and_names_itself(
    api: PostgresBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{TARGET}.sandbox_runner", lambda timeout: fake_runner)
    assert (
        api.list_pending_validations(5) == [] and len(api.list_check_reports("acme", "app", "dv", "t1")) == 1
    )
    assert main(["dataset-validate", "--once", "--name", "ci-worker"]) == 0
    report = latest(api)
    reference = next(r for r in report.results if r.check == "reference_validation")
    assert (report.ran_by, reference.status) == ("ci-worker", "passed")
    assert main(["dataset-validate", "--once"]) == 0  # nothing left: a clean no-op


def test_a_sandbox_that_is_down_records_nothing_and_exits_2_when_asked_to_run_once(
    api: PostgresBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(code: str, tests: str) -> bool:
        raise SandboxUnavailable("Docker could not run the container (exit 125)")

    monkeypatch.setattr(f"{TARGET}.sandbox_runner", lambda timeout: down)
    assert main(["dataset-validate", "--once"]) == 2
    assert "exit 125" in capsys.readouterr().err
    assert (
        latest(api).ran_by == "api" and len(api.list_check_reports("acme", "app", "dv", "t1")) == 1
    )  # still waiting


def test_polling_survives_a_down_sandbox_and_stops_cleanly_on_ctrl_c(
    api: PostgresBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(code: str, tests: str) -> bool:
        raise SandboxUnavailable("down")

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(f"{TARGET}.sandbox_runner", lambda timeout: down)
    monkeypatch.setattr(f"{TARGET}.time.sleep", interrupt)
    assert (
        main(["dataset-validate", "--poll", "0.01"]) == 0
    )  # it printed the error, waited, and was interrupted
    assert "error: down" in capsys.readouterr().err
    assert len(api.list_check_reports("acme", "app", "dv", "t1")) == 1
