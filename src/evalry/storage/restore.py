"""Check a restored database before anyone trusts it (plan §17: restores are tested every quarter against RPO and RTO).

A backup that restores is not the same as a backup that is intact. This runs against a restored copy (never production) and
checks what a bad restore silently loses: migrations, the immutability triggers and forced row-level security that the tenant
guarantees rest on, every tenant's audit hash chain, and that every stored run's code is still in object storage. It also reports
the newest audit event, so the operator can work out the data-loss window against the RPO.

It reads across tenants, so the connection must be a superuser or a role that bypasses row-level security; with any other role
the policies would hide every row and the check would pass on an empty view, so it refuses instead.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import psycopg

from evalry.audit.chain import AuditEvent, verify_chain
from evalry.retention import RetentionSetting, current, expired
from evalry.schemas import RunRecord
from evalry.storage.db import _files
from evalry.storage.objects import ObjectError, ObjectStore


@dataclass
class RestoreReport:
    problems: list[str] = field(default_factory=list)
    tenants: int = 0
    audit_events: int = 0
    runs: int = 0
    newest_event: datetime | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def _expected_protection() -> tuple[set[str], set[str]]:
    """Immutability triggers and forced-RLS tables the migrations create, read from the migration files themselves."""
    text = "\n".join(sql for _, sql in _files())
    triggers = set(re.findall(r"CREATE TRIGGER\s+(\w+)\s+BEFORE UPDATE", text))
    tables = set(re.findall(r"ALTER TABLE\s+(\w+)\s+FORCE ROW LEVEL SECURITY", text))
    return triggers, tables


def verify_restore(admin_dsn: str, *, objects: ObjectStore | None = None) -> RestoreReport:
    report = RestoreReport()
    with psycopg.connect(admin_dsn) as c:
        row = c.execute(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        if not row or not row[0]:
            report.problems.append(
                "this connection cannot read across tenants, so the check would see nothing; use a superuser or a "
                "role with BYPASSRLS on the restored copy."
            )
            return report
        _migrations(c, report)
        _protections(c, report)
        _audit(c, report)
        _objects(c, report, objects)
    return report


def _migrations(c: psycopg.Connection, report: RestoreReport) -> None:
    try:
        have: dict[str, str] = dict(c.execute("SELECT version, checksum FROM schema_migrations").fetchall())
    except psycopg.errors.UndefinedTable:
        c.rollback()
        report.problems.append(
            "schema_migrations is missing: this is not an Evalry database, or the restore is empty."
        )
        return
    for name, sql in _files():
        if name not in have:
            report.problems.append(
                f"migration {name} is not recorded: the restore is older than this build, or incomplete."
            )
        elif have[name] != hashlib.sha256(sql.encode()).hexdigest():
            report.problems.append(
                f"migration {name} was applied from different content than this build's file."
            )
    for extra in sorted(set(have) - {n for n, _ in _files()}):
        report.problems.append(
            f"the database has migration {extra} this build does not know; deploy a newer build."
        )


def _protections(c: psycopg.Connection, report: RestoreReport) -> None:
    triggers, tables = _expected_protection()
    if (
        not triggers or not tables
    ):  # the patterns stopped matching the migration files: fail loudly, never pass on nothing
        report.problems.append(
            "could not read the expected triggers and row-level security from the migration files."
        )
        return
    # 'O' and 'A' are enabled; 'D' (disabled) leaves the trigger present but doing nothing, which is what tampering looks like
    present = {
        r[0]
        for r in c.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgenabled IN ('O', 'A')")
    }
    for t in sorted(triggers - present):
        report.problems.append(
            f"trigger {t} is missing: rows it protects could be changed or deleted. Restore with triggers on."
        )
    forced = {
        r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity")
    }
    for t in sorted(tables - forced):
        report.problems.append(
            f"table {t} no longer forces row-level security: tenants could read each other's rows."
        )


def _audit(c: psycopg.Connection, report: RestoreReport) -> None:
    chains = [r[0] for r in c.execute("SELECT DISTINCT chain_id FROM audit_events ORDER BY 1")]
    report.tenants = len(chains)
    for chain in chains:
        rows = c.execute(
            "SELECT event FROM audit_events WHERE chain_id = %s ORDER BY seq", (chain,)
        ).fetchall()
        events = [AuditEvent.model_validate(r[0]) for r in rows]
        report.audit_events += len(events)
        for p in verify_chain(events):
            report.problems.append(f"audit chain of tenant {chain!r}: {p}")
        if events and (report.newest_event is None or events[-1].ts > report.newest_event):
            report.newest_event = events[-1].ts


def _rows(
    c: psycopg.Connection, table: str, column: str, tenant: str, project: str
) -> list[tuple[dict[str, str]]]:
    """Rows of a per-project table, or none if the restore is older than the migration that created it (the migration check
    already reports that). ``table`` and ``column`` are our own constants, never input."""
    try:
        return c.execute(
            f"SELECT {column} FROM {table} WHERE tenant_id = %s AND project_id = %s",
            (tenant, project),
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        c.rollback()
        return []


def _objects(c: psycopg.Connection, report: RestoreReport, objects: ObjectStore | None) -> None:
    runs = c.execute("SELECT tenant_id, project_id, record FROM runs ORDER BY 1, 2, run_id").fetchall()
    report.runs = len(runs)
    if objects is None:
        return
    policy: dict[tuple[str, str], RetentionSetting | None] = {}
    deleted: dict[tuple[str, str], set[str]] = {}
    now = datetime.now().astimezone()
    for tenant, project, record in runs:
        run = RunRecord.model_validate(record)
        if (tenant, project) not in policy:
            policy[(tenant, project)] = current(
                [
                    RetentionSetting.model_validate(r[0])
                    for r in _rows(c, "retention_settings", "setting", tenant, project)
                ]
            )
            deleted[(tenant, project)] = {
                r[0]["run_id"] for r in _rows(c, "content_deletions", "deletion", tenant, project)
            }
        if expired(policy[(tenant, project)], run.started_at, now + timedelta(seconds=1)):
            continue  # purged on purpose by the retention policy, not lost
        if run.run_id in deleted[(tenant, project)]:
            continue  # deleted on request: the immutable deletion record says so
        for digest in sorted({r.code_digest for r in run.results if r.code_digest}):
            try:
                found_blob = objects.get(tenant, project, digest)
            except ObjectError as e:
                report.problems.append(f"run {run.run_id!r} of {tenant}/{project}: {e}")
                continue
            if found_blob is None:
                report.problems.append(
                    f"run {run.run_id!r} of {tenant}/{project}: code object {digest[:12]} is missing from object storage "
                    "(restore the object store from the same point in time)."
                )
