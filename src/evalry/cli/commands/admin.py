"""Operator actions on the database and on tenants. Connection strings come from the environment, never from a flag."""

import argparse
import getpass
import os
import sys

import psycopg

from evalry.cli.common import Subparsers
from evalry.storage.db import MigrationError, migrate


def register(sub: Subparsers) -> None:
    sub.add_parser(
        "migrate", help="apply database migrations; reads the admin connection string from EVALRY_ADMIN_DSN"
    ).set_defaults(handler=migrate_database)
    boot = sub.add_parser(
        "bootstrap-tenant",
        help="create a tenant and its first admin (operator action; needs the database admin DSN)",
    )
    boot.add_argument("tenant_id")
    boot.add_argument(
        "admin_subject", help="the identity-provider subject that becomes the tenant's first admin"
    )
    boot.add_argument("--operator", default=getpass.getuser())
    boot.set_defaults(handler=bootstrap_tenant)
    quota = sub.add_parser(
        "tenant-quota-set",
        help="set a tenant's limits (operator action; a tenant cannot change its own). Omitted limits are removed",
    )
    quota.add_argument("tenant_id")
    quota.add_argument(
        "--max-concurrent",
        type=int,
        help="jobs running at once across the tenant (default: the worker's cap)",
    )
    quota.add_argument(
        "--max-queued",
        type=int,
        help="jobs waiting in the queue; a run that would exceed it is refused (429)",
    )
    quota.add_argument("--operator", default=getpass.getuser())
    quota.set_defaults(handler=set_quota)
    rv = sub.add_parser(
        "restore-verify",
        help="check a RESTORED copy of the database (never production) is intact: migrations, protections, audit chains, "
        "stored code; reads EVALRY_RESTORE_DSN (a superuser or BYPASSRLS login on the copy) and the object-store settings",
    )
    rv.add_argument(
        "--incident-at", help="ISO time the outage began; reports the data-loss window against the RPO"
    )
    rv.add_argument(
        "--rpo-minutes", type=float, default=15, help="recovery point objective to check (plan §17: 15)"
    )
    rv.set_defaults(handler=restore_verify)
    sub.add_parser(
        "plugins",
        help="load the installed plugins and list which were accepted or refused (exit 2 if any was refused)",
    ).set_defaults(handler=list_plugins)


def migrate_database(args: argparse.Namespace) -> int:
    """Exit 0 = up to date, 2 = cannot migrate. The DSN holds a password, so it comes from the environment, not a flag."""
    dsn = os.environ.get("EVALRY_ADMIN_DSN")
    if not dsn:
        print("error: set EVALRY_ADMIN_DSN to the schema owner's connection string.", file=sys.stderr)
        return 2
    try:
        applied = migrate(dsn)
    except (MigrationError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("applied: " + ", ".join(applied) if applied else "database is up to date")
    return 0


def bootstrap_tenant(args: argparse.Namespace) -> int:
    """Exit 0 = created, 2 = refused. Uses the same environment variables as the server."""
    from evalry.access import Conflict
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import bootstrap_tenant as create_tenant

    try:
        create_tenant(load_settings(os.environ), args.tenant_id, args.admin_subject, args.operator)
    except (ConfigError, Conflict, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"tenant {args.tenant_id!r} created with admin {args.admin_subject!r}")
    return 0


def set_quota(args: argparse.Namespace) -> int:
    """Exit 0 = set (or already set), 2 = refused. Uses the same environment variables as the server."""
    from pydantic import ValidationError

    from evalry.access import Conflict
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import set_tenant_quota as apply_quota

    try:
        q = apply_quota(
            load_settings(os.environ), args.tenant_id,
            max_concurrent=args.max_concurrent, max_queued=args.max_queued, operator=args.operator,
        )  # fmt: skip
    except (ConfigError, Conflict, psycopg.Error, ValidationError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"tenant {args.tenant_id!r} quota v{q.version}: max_concurrent={q.max_concurrent} max_queued={q.max_queued}"
    )
    return 0


def list_plugins(args: argparse.Namespace) -> int:
    """Exit 0 = every installed plugin loaded, 2 = at least one was refused (so a deploy check can fail on it)."""
    from evalry.plugins import load_plugins

    loaded = load_plugins()
    for (kind, name), _ in sorted(loaded.accepted.items()):
        print(f"ok       {kind:<17} {name}")
    for r in loaded.refused:
        print(f"refused  {r.plugin}: {r.reason}", file=sys.stderr)
    if not loaded.accepted and not loaded.refused:
        print("no plugins installed")
    return 2 if loaded.refused else 0


def restore_verify(args: argparse.Namespace) -> int:
    """Exit 0 = the restored copy is intact and within the RPO, 2 = a problem or no usable input. Time your restore yourself:
    the RTO is the wall-clock time from the incident to this command passing."""
    from datetime import datetime

    from evalry.storage.objects import objects_from_env
    from evalry.storage.restore import verify_restore

    dsn = os.environ.get("EVALRY_RESTORE_DSN")
    if not dsn:
        print(
            "error: set EVALRY_RESTORE_DSN to the restored copy's superuser connection string.",
            file=sys.stderr,
        )
        return 2
    try:
        incident = datetime.fromisoformat(args.incident_at) if args.incident_at else None
        report = verify_restore(dsn, objects=objects_from_env(os.environ))
    except (ValueError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    problems = list(report.problems)
    print(
        f"tenants={report.tenants} audit_events={report.audit_events} runs={report.runs} newest_event={report.newest_event}"
    )
    if incident and report.newest_event:
        lost = (incident - report.newest_event).total_seconds() / 60
        print(f"data-loss window: {max(lost, 0):.1f} min (RPO {args.rpo_minutes:g} min)")
        if lost > args.rpo_minutes:
            problems.append(
                f"the newest restored event is {lost:.1f} min before the incident, over the {args.rpo_minutes:g} min RPO."
            )
    for p in problems:
        print(f"problem: {p}", file=sys.stderr)
    print("restore verified" if not problems else "restore NOT verified")
    return 2 if problems else 0
