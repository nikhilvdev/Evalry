"""The runner node: probe its sandbox posture, and clean up after a dead worker."""

import argparse
import json

from evalry.cli.common import Subparsers
from evalry.runner.nodecheck import render as render_checks
from evalry.runner.nodecheck import run_node_checks
from evalry.runner.sandbox import reap_orphans


def register(sub: Subparsers) -> None:
    nc = sub.add_parser(
        "node-check",
        help="probe this runner node's real sandbox posture (security review checklist C and H items)",
    )
    nc.add_argument("--json", action="store_true", help="print the checks as JSON")
    nc.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 on warnings too (for a node that must be rootless or use gVisor)",
    )
    nc.set_defaults(handler=node_check)
    sub.add_parser(
        "reap",
        help="remove sandbox containers whose deadline has passed (orphans of a dead worker); safe to run from cron",
    ).set_defaults(handler=reap)


def node_check(args: argparse.Namespace) -> int:
    """Exit 0 = no failures, 1 = a sandbox guarantee does not hold (or a warning with --strict), 2 = could not run."""
    checks = run_node_checks()
    if args.json:
        print(json.dumps([c.__dict__ for c in checks], indent=2))
    else:
        print(render_checks(checks))
    bad = {"fail", "warn"} if args.strict else {"fail"}
    return int(any(c.status in bad for c in checks))


def reap(args: argparse.Namespace) -> int:
    reaped = reap_orphans()
    print(f"reaped {len(reaped)} orphaned containers" + (f": {', '.join(reaped)}" if reaped else ""))
    return 0
