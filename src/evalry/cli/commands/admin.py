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
