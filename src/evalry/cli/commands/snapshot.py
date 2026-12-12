"""Repository snapshots for tier 3 and 4 tasks."""

import argparse
import os
import sys
from pathlib import Path

from evalry.cli.common import Subparsers
from evalry.storage.objects import objects_from_env
from evalry.tasks.repo import pack_snapshot, read_snapshot


def register(sub: Subparsers) -> None:
    snap = sub.add_parser(
        "snapshot",
        help="pack a source tree into a pinned repository snapshot and store it (tier 3 and 4 tasks)",
    )
    snap.add_argument("directory", type=Path)
    snap.add_argument("--tenant", required=True)
    snap.add_argument("--project", required=True)
    snap.set_defaults(handler=snapshot)


def snapshot(args: argparse.Namespace) -> int:
    """Pack deterministically, validate, store by digest. Prints the digest a task's ``repo.snapshot`` pins."""
    try:
        objects = objects_from_env(os.environ)
        if objects is None:
            print(
                "error: set EVALRY_OBJECT_DIR (dev) or the EVALRY_S3_* settings to say where snapshots are stored.",
                file=sys.stderr,
            )
            return 2
        data = pack_snapshot(args.directory)
        read_snapshot(
            data
        )  # the same validation a worker applies, so a bad snapshot fails here and not mid-run
        stored = objects.put(args.tenant, args.project, data)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"{stored}  ({len(data)} bytes)")
    return 0
