"""Reports read from a running API: eval health and the production monitor."""

import argparse
import sys
from pathlib import Path

from evalry.cli.api_client import ApiError, get_json
from evalry.cli.common import Subparsers
from evalry.evalops.health import EvalHealth, render_html, render_text
from evalry.evalops.monitoring import MonitorReport
from evalry.evalops.monitoring import render_text as render_monitor


def register(sub: Subparsers) -> None:
    hl = sub.add_parser(
        "health",
        help="fetch a project's eval health from the API and print it or write a self-contained HTML dashboard",
    )
    hl.add_argument(
        "--api", required=True, help="API base URL (https; http only for localhost); token from EVALRY_TOKEN"
    )
    hl.add_argument("--project", required=True)
    hl.add_argument("--html", type=Path, help="write the dashboard here instead of printing the text summary")
    hl.add_argument(
        "--fail-on",
        choices=["critical", "warning"],
        help="exit 1 when an issue of this severity or worse is open",
    )
    hl.set_defaults(handler=health)
    mo = sub.add_parser(
        "monitor",
        help="compare a project's offline scores with production outcomes (API; token from EVALRY_TOKEN)",
    )
    mo.add_argument("--api", required=True)
    mo.add_argument("--project", required=True)
    mo.add_argument("--days", type=int, default=30)
    mo.add_argument(
        "--fail-on-finding",
        action="store_true",
        help="exit 1 when offline and production disagree (for cron or CI)",
    )
    mo.set_defaults(handler=monitor)


def monitor(args: argparse.Namespace) -> int:
    """Exit 0 = rendered, 1 = findings with --fail-on-finding, 2 = could not fetch."""
    try:
        report = get_json(
            args.api, f"/v1/projects/{args.project}/production-monitor?days={args.days}", MonitorReport
        )
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(render_monitor(report))
    return int(args.fail_on_finding and bool(report.findings))


def health(args: argparse.Namespace) -> int:
    """Exit 0 = rendered (and no issue at --fail-on), 1 = issue at or above --fail-on, 2 = could not fetch."""
    try:
        report = get_json(args.api, f"/v1/projects/{args.project}/eval-health", EvalHealth)
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.html:
        args.html.write_text(render_html(report))
        print(f"wrote {args.html}")
    else:
        print(render_text(report))
    rank = {"critical": 0, "warning": 1}
    return int(
        bool(args.fail_on)
        and any(i.severity in rank and rank[i.severity] <= rank[args.fail_on] for i in report.issues)
    )
