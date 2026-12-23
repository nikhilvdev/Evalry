"""A real restore drill (plan §17): pg_dump a populated database, pg_restore it into a new one, and verify the copy.

The dump and restore run inside the throwaway Postgres container, so no host tooling is needed. The tests also prove the check
fails when a restore is damaged in the ways a bad restore really is: a tampered audit event, missing protections, a lost object.
"""

import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from evalry.access import Principal, Role, Store
from evalry.audit.chain import AuditLog
from evalry.storage.objects import FileObjectStore
from evalry.storage.pgstore import PostgresAuditSink, PostgresBackend
from evalry.storage.restore import verify_restore
from tests.conftest import ADMIN_PASSWORD, PgDb
from tests.helpers.records import run


def docker(pg: PgDb, *cmd: str) -> None:
    subprocess.run(
        ["docker", "exec", "-e", f"PGPASSWORD={ADMIN_PASSWORD}", pg.server.container, *cmd],
        check=True, capture_output=True, text=True,
    )  # fmt: skip


def populate(pg_db: PgDb, objects: FileObjectStore) -> None:
    backend = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        store = Store(AuditLog(PostgresAuditSink(backend)), backend, objects=objects)
        for tenant in ("acme", "globex"):
            store.bootstrap_tenant(tenant, f"{tenant}-admin", operator="ops")
            admin = store.view(Principal(f"{tenant}-admin", tenant))
            admin.create_project("app")
            admin.grant("app", f"{tenant}-author", Role.AUTHOR)
            store.view(Principal(f"{tenant}-author", tenant)).put_run("app", run(f"{tenant}-r1"))
    finally:
        backend.close()


class Restored:
    def __init__(self, db: PgDb, dsn: str, started: float) -> None:
        self.db, self.dsn, self.seconds = db, dsn, time.monotonic() - started


@pytest.fixture
def restored(pg_db: PgDb, tmp_path: Path) -> Iterator[tuple[Restored, FileObjectStore]]:
    objects = FileObjectStore(tmp_path / "objects")
    populate(pg_db, objects)
    copy = f"r_{uuid.uuid4().hex[:10]}"
    started = time.monotonic()
    docker(pg_db, "pg_dump", "-U", "postgres", "-Fc", "-f", "/tmp/drill.dump", pg_db.name)
    docker(pg_db, "createdb", "-U", "postgres", copy)
    docker(pg_db, "pg_restore", "-U", "postgres", "-d", copy, "/tmp/drill.dump")
    dsn = pg_db.server.dsn("postgres", ADMIN_PASSWORD, copy)
    try:
        yield Restored(pg_db, dsn, started), objects
    finally:
        with psycopg.connect(pg_db.server.dsn("postgres", ADMIN_PASSWORD), autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {copy} WITH (FORCE)")


def test_an_intact_restore_verifies_and_reports_the_newest_event(
    restored: tuple[Restored, FileObjectStore],
) -> None:
    r, objects = restored
    report = verify_restore(r.dsn, objects=objects)
    assert report.ok, report.problems
    assert (report.tenants, report.runs) == (2, 2) and report.audit_events >= 8
    assert report.newest_event is not None and datetime.now(UTC) - report.newest_event < timedelta(minutes=5)
    assert (
        r.seconds < 60
    )  # the drill's own dump and restore time; real RTO is timed by the operator around their restore


def test_a_tampered_audit_event_in_the_restore_is_caught(restored: tuple[Restored, FileObjectStore]) -> None:
    r, objects = restored
    with psycopg.connect(r.dsn, autocommit=True) as c:
        c.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_immutable")
        c.execute(
            "UPDATE audit_events SET event = jsonb_set(event, '{actor}', '\"mallory\"') WHERE chain_id = 'acme' AND seq = 1"
        )
    problems = verify_restore(r.dsn, objects=objects).problems
    assert any("acme" in p and "edited" in p for p in problems)
    assert any("audit_events_immutable" in p for p in problems)  # and the disabled trigger is reported too


def test_a_restore_that_lost_row_level_security_is_caught(restored: tuple[Restored, FileObjectStore]) -> None:
    r, objects = restored
    with psycopg.connect(r.dsn, autocommit=True) as c:
        c.execute("ALTER TABLE runs NO FORCE ROW LEVEL SECURITY")
    assert any(
        "runs" in p and "row-level security" in p for p in verify_restore(r.dsn, objects=objects).problems
    )


def test_a_missing_code_object_is_caught_unless_retention_purged_it(
    restored: tuple[Restored, FileObjectStore], tmp_path: Path
) -> None:
    r, objects = restored
    with psycopg.connect(r.dsn) as c:
        digest = c.execute(
            "SELECT record->'results'->0->>'code_digest' FROM runs WHERE tenant_id = 'acme'"
        ).fetchone()
    assert digest and digest[0]
    objects.delete("acme", "app", digest[0])
    assert any("missing from object storage" in p for p in verify_restore(r.dsn, objects=objects).problems)
    with psycopg.connect(
        r.dsn, autocommit=True
    ) as c:  # the run is old and the project's window has passed: a purge, not a loss
        c.execute(
            "INSERT INTO retention_settings VALUES ('acme', 'app', 1, "
            '\'{"version":1,"code_days":1,"hold":false,"reason":"","set_by":"a","set_at":"2026-11-10T00:00:00Z"}\')'
        )
    assert verify_restore(r.dsn, objects=objects).ok


def test_a_login_that_cannot_see_across_tenants_is_refused(
    restored: tuple[Restored, FileObjectStore],
) -> None:
    r, _ = restored
    app = r.db.server.dsn("evalry_app", "app-test-pw", r.dsn.split("dbname=")[1])
    assert "cannot read across tenants" in verify_restore(app).problems[0]


def test_the_expected_protections_are_read_from_the_migrations() -> None:
    from evalry.storage.restore import _expected_protection

    triggers, tables = _expected_protection()
    assert {
        "audit_events_immutable",
        "runs_immutable",
        "worker_keys_immutable",
        "retention_settings_immutable",
    } <= triggers
    assert {
        "runs",
        "audit_events",
        "jobs",
        "tenant_quotas",
    } <= tables  # incl. tables written with padded whitespace


def test_the_cli_passes_an_intact_restore_and_fails_one_over_the_rpo(
    restored: tuple[Restored, FileObjectStore],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from evalry.cli import main

    r, _ = restored
    monkeypatch.setenv("EVALRY_RESTORE_DSN", r.dsn)
    monkeypatch.setenv("EVALRY_OBJECT_DIR", str(tmp_path / "objects"))
    now = datetime.now(UTC)
    assert main(["restore-verify", "--incident-at", (now + timedelta(minutes=2)).isoformat()]) == 0
    assert "restore verified" in capsys.readouterr().out
    assert main(["restore-verify", "--incident-at", (now + timedelta(hours=1)).isoformat()]) == 2
    assert "over the 15 min RPO" in capsys.readouterr().err
    monkeypatch.delenv("EVALRY_RESTORE_DSN")
    assert main(["restore-verify"]) == 2


def test_code_deleted_on_request_is_not_reported_as_lost(restored: tuple[Restored, FileObjectStore]) -> None:
    r, objects = restored
    with psycopg.connect(r.dsn) as c:
        digest = c.execute(
            "SELECT record->'results'->0->>'code_digest' FROM runs WHERE tenant_id = 'acme'"
        ).fetchone()
        run_id = c.execute("SELECT run_id FROM runs WHERE tenant_id = 'acme'").fetchone()
    assert digest and digest[0] and run_id
    objects.delete("acme", "app", digest[0])
    assert not verify_restore(r.dsn, objects=objects).ok  # gone with no record: lost
    deletion = (
        f'{{"run_id":"{run_id[0]}","requested_by":"admin","requested_at":"2026-12-22T00:00:00Z",'
        '"reason":"ticket 1","objects":1}'
    )
    with psycopg.connect(r.dsn, autocommit=True) as c:
        c.execute("INSERT INTO content_deletions VALUES ('acme', 'app', %s, %s)", (run_id[0], deletion))
    assert verify_restore(r.dsn, objects=objects).ok  # the immutable record says it was deliberate
