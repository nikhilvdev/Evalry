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
    quota.add_argument(
        "--max-monthly-spend-usd",
        type=float,
        help="spend on finished jobs per calendar month (UTC); at it, no new job starts",
    )
    quota.add_argument(
        "--max-storage-mb", type=int, help="stored run code; a run that would exceed it is refused (429)"
    )
    quota.add_argument("--operator", default=getpass.getuser())
    quota.set_defaults(handler=set_quota)
    bind = sub.add_parser(
        "worker-bind",
        help="allow only one database login to complete jobs signed by a worker id (operator action); binds from then on for the tenant",
    )
    bind.add_argument("tenant_id")
    bind.add_argument("worker_id", help="a worker id with a registered key (evalry worker-key-add)")
    bind.add_argument("login", help="the database role the worker connects as (for example evalry_w_acme)")
    bind.add_argument("--operator", default=getpass.getuser())
    bind.set_defaults(handler=worker_bind)
    unbind = sub.add_parser("worker-unbind", help="remove a worker's login binding (operator action)")
    unbind.add_argument("tenant_id")
    unbind.add_argument("worker_id")
    unbind.add_argument("--operator", default=getpass.getuser())
    unbind.set_defaults(handler=worker_unbind)
    purge = sub.add_parser(
        "retention-purge",
        help="delete run code past each project's retention window, for the named tenants or all (operator action; schedule it)",
    )
    purge.add_argument("tenants", nargs="*", help="tenant ids; none means every tenant")
    purge.add_argument(
        "--interval-s", type=int, default=0, help="repeat every N seconds until stopped; 0 runs once"
    )
    purge.add_argument("--operator", default=getpass.getuser())
    purge.set_defaults(handler=retention_purge)
    dele = sub.add_parser(
        "delete-content",
        help="delete a tenant's stored run code on request: one run, one project or the whole tenant (operator action)",
    )
    dele.add_argument("tenant_id")
    dele.add_argument("--project", help="limit to one project")
    dele.add_argument("--run", help="limit to one run (needs --project)")
    dele.add_argument(
        "--reason", required=True, help="the request, ticket or case this answers; recorded in the audit log"
    )
    dele.add_argument(
        "--yes", action="store_true", help="confirm: this destroys stored code and cannot be undone"
    )
    dele.add_argument("--operator", default=getpass.getuser())
    dele.set_defaults(handler=delete_content)
    era = sub.add_parser(
        "dataset-erase",
        help="erase a dataset version's content and the task content of suites built from it, on a tenant's request (operator action)",
    )
    era.add_argument("tenant_id")
    era.add_argument("project_id")
    era.add_argument("dataset_id")
    era.add_argument("version")
    era.add_argument(
        "--reason", required=True, help="the request, ticket or case this answers; recorded in the audit log"
    )
    era.add_argument("--yes", action="store_true", help="confirm: this destroys content and cannot be undone")
    era.add_argument("--operator", default=getpass.getuser())
    era.set_defaults(handler=dataset_erase)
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
            max_monthly_spend_usd=args.max_monthly_spend_usd,
            max_storage_bytes=args.max_storage_mb * 1024 * 1024 if args.max_storage_mb else None,
        )  # fmt: skip
    except (ConfigError, Conflict, psycopg.Error, ValidationError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"tenant {args.tenant_id!r} quota v{q.version}: max_concurrent={q.max_concurrent} max_queued={q.max_queued} "
        f"max_monthly_spend_usd={q.max_monthly_spend_usd} max_storage_bytes={q.max_storage_bytes}"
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


def retention_purge(args: argparse.Namespace) -> int:
    """Exit 0 = every project purged (or skipped under a hold), 2 = a project failed or the configuration is invalid. With
    ``--interval-s`` it keeps running and exits 0 on Ctrl-C; a failed pass is reported and the next one still runs."""
    import time

    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import purge_retention as run_purge

    try:
        settings = load_settings(os.environ)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    failed = False
    while True:
        try:
            results = run_purge(settings, args.tenants or None, args.operator)
        except (psycopg.Error, RuntimeError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            results, failed = [], True
        for r in results:
            if r.error:
                failed = True
                print(f"error: {r.tenant_id}/{r.project_id}: {r.error}", file=sys.stderr)
        print(f"purged {sum(r.removed for r in results)} objects in {len(results)} projects")
        if args.interval_s <= 0:
            return 2 if failed else 0
        try:
            time.sleep(args.interval_s)
        except KeyboardInterrupt:
            return 0


def delete_content(args: argparse.Namespace) -> int:
    """Exit 0 = done, 2 = refused (hold, unknown tenant or run, missing confirmation)."""
    from evalry.access import AccessError
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import delete_content as run_delete

    if not args.yes:
        print(
            "error: this deletes stored code and cannot be undone; repeat the command with --yes to confirm.",
            file=sys.stderr,
        )
        return 2
    try:
        runs, objects = run_delete(
            load_settings(os.environ), args.tenant_id, project=args.project, run=args.run, reason=args.reason,
            operator=args.operator,
        )  # fmt: skip
    except (ConfigError, AccessError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"deleted the stored code of {runs} runs ({objects} objects); run records and scores are kept")
    return 0


def worker_bind(args: argparse.Namespace) -> int:
    """Exit 0 = bound, 2 = refused (no such key or login, or no PostgreSQL configured)."""
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import bind_worker as run_bind

    try:
        previous = run_bind(
            load_settings(os.environ), args.tenant_id, args.worker_id, args.login, args.operator
        )
    except (ConfigError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    note = f" (replacing {previous!r})" if previous and previous != args.login else ""
    print(
        f"worker {args.worker_id!r} is bound to login {args.login!r}{note}. In tenant {args.tenant_id!r}, a result signed by a worker "
        "can now only be completed by the login bound to it: bind every worker you run there."
    )
    return 0


def worker_unbind(args: argparse.Namespace) -> int:
    """Exit 0 = removed, 2 = there was no such binding or the configuration is invalid."""
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import unbind_worker as run_unbind

    try:
        left = run_unbind(load_settings(os.environ), args.tenant_id, args.worker_id, args.operator)
    except (ConfigError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if left is None:
        print(
            f"error: worker {args.worker_id!r} has no login binding in tenant {args.tenant_id!r}.",
            file=sys.stderr,
        )
        return 2
    warning = " That was the last one: the tenant no longer checks logins." if left == 0 else ""
    print(f"worker {args.worker_id!r} is no longer bound.{warning}")
    return 0


def dataset_erase(args: argparse.Namespace) -> int:
    """Exit 0 = erased (or already erased), 2 = refused (hold, unknown tenant or dataset, missing confirmation)."""
    from evalry.access import AccessError
    from evalry.api.server import ConfigError, load_settings
    from evalry.api.server import erase_dataset as run_erase

    if not args.yes:
        print(
            "error: this destroys dataset content and cannot be undone; repeat the command with --yes to confirm.",
            file=sys.stderr,
        )
        return 2
    try:
        erasure, is_new = run_erase(
            load_settings(os.environ), args.tenant_id, args.project_id, args.dataset_id, args.version,
            reason=args.reason, operator=args.operator,
        )  # fmt: skip
    except (ConfigError, AccessError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    suites = ", ".join(erasure.suites) or "none"
    print(
        f"{'erased' if is_new else 'already erased'}: {erasure.items} items of {erasure.dataset_id}@{erasure.version}; suites erased with it: {suites}. "
        "Run records, scores and gate decisions are kept."
    )
    return 0
