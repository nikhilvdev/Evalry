"""Worker keys from the command line: register a worker's public key with the tenant, revoke one, list them (plan §5, §9)."""

import argparse
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from evalry.cli.api_client import ApiError, get_json, put_json
from evalry.cli.common import Subparsers


class _Revocation(BaseModel):
    revoked_by: str
    revoked_at: datetime
    reason: str


class _Key(BaseModel):
    worker_id: str
    registered_by: str
    registered_at: datetime
    note: str = ""
    revocation: _Revocation | None = None


class _Page(BaseModel):
    items: list[_Key]
    next_cursor: str | None = None


class _Register(BaseModel):
    public_key: str
    note: str = ""


class _Revoke(BaseModel):
    reason: str


def _line(k: _Key) -> str:
    state = (
        f"REVOKED {k.revocation.revoked_at:%Y-%m-%d} by {k.revocation.revoked_by}: {k.revocation.reason}"
        if k.revocation
        else "trusted"
    )
    return f"{k.worker_id:<24} {k.registered_by:<16} {k.registered_at:%Y-%m-%d}  {state}"


def add(args: argparse.Namespace) -> int:
    """Exit 0 = registered (or already registered with this key), 2 = refused or the file could not be read."""
    try:
        pem = Path(args.public_key).read_text()
        status, k = put_json(
            args.api, f"/v1/worker-keys/{args.worker_id}", _Register(public_key=pem, note=args.note), _Key
        )
    except (ApiError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "registered" if status == 201 else "already registered"
    print(
        f"{verb}: worker {k.worker_id!r}. Its held-out results now count for this tenant's gates only when it signs them."
    )
    return 0


def revoke(args: argparse.Namespace) -> int:
    """Exit 0 = revoked (or already revoked for the same reason), 2 = refused. A revocation cannot be undone."""
    try:
        status, k = put_json(
            args.api, f"/v1/worker-keys/{args.worker_id}/revocation", _Revoke(reason=args.reason), _Key
        )
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "revoked" if status == 201 else "already revoked"
    print(
        f"{verb}: worker {k.worker_id!r}. Results it signed stop counting at the next gate decision; "
        "to use the worker again, register a new key under a new worker id."
    )
    return 0


def list_keys(args: argparse.Namespace) -> int:
    """Exit 0 = listed, 2 = could not fetch. Follows every page."""
    items: list[_Key] = []
    cursor: str | None = None
    try:
        while True:
            query = "limit=100" + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
            page = get_json(args.api, f"/v1/worker-keys?{query}", _Page)
            items += page.items
            cursor = page.next_cursor
            if not cursor:
                break
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    shown = [k for k in items if args.all or not k.revocation]
    if not shown:
        print(
            "No trusted worker keys." if items else "No worker keys.",
            *(["Use --all to include the revoked ones."] if items else []),
        )
        return 0
    print(f"{'WORKER':<24} {'REGISTERED BY':<16} DATE        STATE")
    print("\n".join(_line(k) for k in shown))
    return 0


def _api(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--api", required=True, help="API base URL (https; http only for localhost); token from EVALRY_TOKEN"
    )


def register(sub: Subparsers) -> None:
    ad = sub.add_parser(
        "worker-key-add",
        help="register a worker's public key with your tenant, so its held-out results count (API; tenant admin)",
    )
    _api(ad)
    ad.add_argument("worker_id", help="the id the worker signs under (EVALRY_WORKER_ID)")
    ad.add_argument(
        "--public-key",
        required=True,
        help="the .pem file `evalry worker-keygen` wrote; never the private key",
    )
    ad.add_argument("--note", default="", help="which worker or machine this is")
    ad.set_defaults(handler=add)

    rv = sub.add_parser(
        "worker-key-revoke",
        help="stop trusting a worker's key; results it signed stop counting at the next gate decision (API; tenant admin)",
    )
    _api(rv)
    rv.add_argument("worker_id")
    rv.add_argument("--reason", required=True, help="why; recorded with who and when")
    rv.set_defaults(handler=revoke)

    ls = sub.add_parser("worker-key-list", help="list your tenant's worker keys (API; tenant admin)")
    _api(ls)
    ls.add_argument("--all", action="store_true", help="include revoked keys")
    ls.set_defaults(handler=list_keys)
