"""Audit evidence from the command line: export a tenant's chain, and check an exported bundle offline (plan §8, §17)."""

import argparse
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from evalry.audit.export import AuditExport, signed_by, verify_export
from evalry.cli.api_client import ApiError, get_json
from evalry.cli.common import Subparsers
from evalry.gates.keys import describe, keys_from_env


def export(args: argparse.Namespace) -> int:
    """Exit 0 = written, 2 = refused or the file exists. An existing file is never overwritten: it may be earlier evidence."""
    try:
        bundle = get_json(args.api, "/v1/audit/export", AuditExport)
        with args.out.open("x") as f:
            f.write(bundle.model_dump_json(indent=1) + "\n")
    except (ApiError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"wrote {args.out}: {bundle.count} events of tenant {bundle.tenant_id!r}, head {bundle.head}.\n"
        "Keep the head somewhere the database's writers cannot reach; pass it to audit-verify --expected-head later."
    )
    return 0


def verify(args: argparse.Namespace) -> int:
    """Exit 0 = intact, 1 = problems found, 2 = the file could not be read. Needs no database or API. The server's signing keys
    (EVALRY_GATE_KEY, and EVALRY_GATE_KEYS_RETIRED after a rotation) come from the environment, never a flag; without them the
    signature is reported as not checked."""
    try:
        bundle = AuditExport.model_validate_json(args.bundle.read_text())
    except (OSError, ValidationError) as e:
        print(f"error: cannot read {args.bundle} as an audit export: {e}", file=sys.stderr)
        return 2
    keys = keys_from_env(os.environ)
    problems = verify_export(bundle, keys=keys, expected_head=args.expected_head)
    if problems:
        print("\n".join(f"PROBLEM: {p}" for p in problems), file=sys.stderr)
        return 1
    if keys:
        index = signed_by(bundle, keys)
        assert index is not None  # verify_export reported no problem, so a key matched
        signature = f"signature valid ({describe(index)})"
    else:
        signature = (
            "signature NOT checked (set EVALRY_GATE_KEY to the server's key)"
            if bundle.signature
            else "unsigned export"
        )
    pinned = (
        "head matches the expected head" if args.expected_head else "head NOT pinned (use --expected-head)"
    )
    print(f"intact: {bundle.count} events of tenant {bundle.tenant_id!r}; {signature}; {pinned}.")
    return 0


def register(sub: Subparsers) -> None:
    ex = sub.add_parser(
        "audit-export", help="save your tenant's audit chain as a signed bundle (API; tenant admin)"
    )
    ex.add_argument(
        "--api", required=True, help="API base URL (https; http only for localhost); token from EVALRY_TOKEN"
    )
    ex.add_argument(
        "--out", type=Path, required=True, help="file to create; an existing file is not overwritten"
    )
    ex.set_defaults(handler=export)

    vf = sub.add_parser(
        "audit-verify", help="check an exported audit bundle offline: chain, count, tenant and signature"
    )
    vf.add_argument("bundle", type=Path)
    vf.add_argument(
        "--expected-head", help="the head you kept at export time; catches events cut off the end"
    )
    vf.set_defaults(handler=verify)
