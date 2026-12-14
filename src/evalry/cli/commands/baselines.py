"""Baselines from the command line: approve a run as a comparison point, retire one, list them (plan §6)."""

import argparse
import sys
import urllib.parse
from datetime import datetime

from pydantic import BaseModel

from evalry.cli.api_client import ApiError, get_json, put_json
from evalry.cli.common import Subparsers


class _Retirement(BaseModel):
    retired_by: str
    retired_at: datetime
    reason: str


class _Baseline(BaseModel):
    baseline_id: str
    run_id: str
    suite_version: str
    environment: str
    approved_by: str
    approved_at: datetime
    note: str = ""
    retirement: _Retirement | None = None


class _Page(BaseModel):
    items: list[_Baseline]
    next_cursor: str | None = None


class _Approve(BaseModel):
    run_id: str
    note: str = ""


class _Retire(BaseModel):
    reason: str


def _base(args: argparse.Namespace) -> str:
    return f"/v1/projects/{args.project}/baselines"


def _line(b: _Baseline) -> str:
    state = (
        f"RETIRED {b.retirement.retired_at:%Y-%m-%d} by {b.retirement.retired_by}: {b.retirement.reason}"
        if b.retirement
        else "in use"
    )
    return f"{b.baseline_id:<24} {b.suite_version:<16} {b.environment:<11} {b.run_id[:12]:<13} {b.approved_by:<16} {b.approved_at:%Y-%m-%d}  {state}"


def approve(args: argparse.Namespace) -> int:
    """Exit 0 = approved (or already approved the same way), 2 = the API refused (an uploaded run, a different run under that id...)."""
    try:
        status, b = put_json(
            args.api,
            f"{_base(args)}/{args.baseline_id}",
            _Approve(run_id=args.run_id, note=args.note),
            _Baseline,
        )
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "approved" if status == 201 else "already approved"
    print(
        f"{verb}: baseline {b.baseline_id!r} is run {b.run_id[:12]} of suite {b.suite_version!r} ({b.environment}), approved by {b.approved_by}"
    )
    if b.retirement:
        print(f"note: it is retired ({b.retirement.reason}); it cannot gate. Approve a new baseline instead.")
    return 0


def retire(args: argparse.Namespace) -> int:
    """Exit 0 = retired (or already retired for the same reason), 2 = the API refused. A retirement cannot be undone."""
    try:
        status, b = put_json(
            args.api, f"{_base(args)}/{args.baseline_id}/retirement", _Retire(reason=args.reason), _Baseline
        )
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    assert b.retirement is not None  # the API answers with the retirement it just recorded
    verb = "retired" if status == 201 else "already retired"
    print(
        f"{verb}: baseline {b.baseline_id!r} by {b.retirement.retired_by} ({b.retirement.reason}). Regression gates that name it are now refused."
    )
    return 0


def list_baselines(args: argparse.Namespace) -> int:
    """Exit 0 = listed, 2 = could not fetch. Follows every page."""
    items: list[_Baseline] = []
    cursor: str | None = None
    try:
        while True:
            query = "limit=100" + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
            page = get_json(args.api, f"{_base(args)}?{query}", _Page)
            items += page.items
            cursor = page.next_cursor
            if not cursor:
                break
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    shown = [b for b in items if args.all or not b.retirement]
    if not shown:
        print(
            "No baselines in use." if items else "No baselines.",
            *(["Use --all to include the retired ones."] if items else []),
        )
        return 0
    print(f"{'ID':<24} {'SUITE':<16} {'ENVIRONMENT':<11} {'RUN':<13} {'APPROVED BY':<16} DATE        STATE")
    print("\n".join(_line(b) for b in shown))
    return 0


def _options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--api", required=True, help="API base URL (https; http only for localhost); token from EVALRY_TOKEN"
    )
    p.add_argument("--project", required=True)


def register(sub: Subparsers) -> None:
    ap = sub.add_parser(
        "baseline-approve",
        help="approve a run the platform graded as a baseline for regression gates (API; approver role)",
    )
    _options(ap)
    ap.add_argument("--baseline-id", required=True, help="the name a regression gate rule will use")
    ap.add_argument("--run-id", required=True, help="a run from POST /run-requests, never an uploaded run")
    ap.add_argument("--note", default="", help="why this run is the comparison point")
    ap.set_defaults(handler=approve)

    rt = sub.add_parser(
        "baseline-retire",
        help="retire a baseline so regression gates can no longer use it; final (API; approver role)",
    )
    _options(rt)
    rt.add_argument("--baseline-id", required=True)
    rt.add_argument("--reason", required=True, help="why it stops being the comparison point")
    rt.set_defaults(handler=retire)

    ls = sub.add_parser(
        "baseline-list",
        help="list a project's baselines and whether each is in use (API; token from EVALRY_TOKEN)",
    )
    _options(ls)
    ls.add_argument("--all", action="store_true", help="include retired baselines")
    ls.set_defaults(handler=list_baselines)
