"""Dataset workers: the sandbox checks that only a worker can run."""

import argparse
import os
import socket
import sys
import time

import psycopg

from evalry.cli.common import Subparsers
from evalry.datasets.checks import SandboxUnavailable
from evalry.datasets.validation import sandbox_runner, validate_pending
from evalry.runner.sandbox import reap_orphans
from evalry.storage.pgstore import PostgresBackend, UnsafeConnection


def register(sub: Subparsers) -> None:
    dv = sub.add_parser(
        "dataset-validate",
        help="run reference validation in the sandbox for dataset versions waiting on it; reads EVALRY_DB_WORKER_DSN (the evalry_worker role)",
    )
    dv.add_argument("--once", action="store_true", help="exit when nothing is waiting instead of polling")
    dv.add_argument("--poll", type=float, default=5.0, help="seconds to wait when nothing is waiting")
    dv.add_argument("--limit", type=int, default=20, help="versions to take per batch")
    dv.add_argument(
        "--timeout", type=float, default=10, help="seconds each reference solution or stub may run"
    )
    dv.add_argument(
        "--name",
        default=f"worker@{socket.gethostname()}",
        help="who ran the checks, recorded in each report it files",
    )
    dv.set_defaults(handler=dataset_validate)


def dataset_validate(args: argparse.Namespace) -> int:
    """Exit 0 on a clean stop, 2 on bad configuration or (with --once) an unusable sandbox. The DSN holds a password, so it comes
    from the environment. A sandbox that is down records nothing: the versions stay waiting and are retried."""
    dsn = os.environ.get("EVALRY_DB_WORKER_DSN")
    if not dsn:
        print("error: set EVALRY_DB_WORKER_DSN to the evalry_worker connection string.", file=sys.stderr)
        return 2
    if args.limit < 1 or args.timeout <= 0:
        print("error: --limit must be at least 1 and --timeout above 0.", file=sys.stderr)
        return 2
    try:
        backend = PostgresBackend(dsn)
    except (psycopg.Error, UnsafeConnection) as e:
        print(
            f"error: {type(e).__name__}: {e}" if isinstance(e, UnsafeConnection) else f"error: {e}",
            file=sys.stderr,
        )
        return 2
    runner = sandbox_runner(args.timeout)
    try:
        reap_orphans()  # a worker that died earlier may have left containers behind
        while True:
            try:
                done = validate_pending(backend, runner, ran_by=args.name, limit=args.limit)
            except SandboxUnavailable as e:
                print(f"error: {e}", file=sys.stderr)
                if args.once:
                    return 2
                done = 0  # nothing was recorded; try again after the poll interval
            if args.once:
                return 0
            if done == 0:
                reap_orphans()  # idle is a cheap moment to look
                time.sleep(args.poll)
    except KeyboardInterrupt:
        return 0
    finally:
        backend.close()
