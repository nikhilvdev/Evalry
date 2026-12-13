"""Putting a directory of task files into a project as an immutable suite version."""

import argparse
import sys
from pathlib import Path

from pydantic import BaseModel

from evalry.cli.api_client import ApiError, put_json
from evalry.cli.common import Subparsers
from evalry.scheduler.suite import load_suite
from evalry.schemas import Task


class _Body(BaseModel):
    tasks: list[Task]


class _Created(BaseModel):
    suite_version: str
    content_hash: str


def suite_push(args: argparse.Namespace) -> int:
    """Exit 0 = stored (or already stored with the same content), 2 = bad tasks or the API refused."""
    try:
        tasks = load_suite(args.directory)
        status, made = put_json(
            args.api, f"/v1/projects/{args.project}/suites/{args.version}", _Body(tasks=tasks), _Created
        )
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "stored" if status == 201 else "already stored with this content"
    print(f"{verb}: suite {made.suite_version!r}, {len(tasks)} tasks, content hash {made.content_hash}")
    return 0


def register(sub: Subparsers) -> None:
    p = sub.add_parser(
        "suite-push",
        help="check a directory of task files and store it in a project as an immutable suite version (API; token from EVALRY_TOKEN)",
    )
    p.add_argument("directory", type=Path, help="a directory of v1 task YAML files")
    p.add_argument("--api", required=True, help="API base URL (https; http only for localhost)")
    p.add_argument("--project", required=True)
    p.add_argument(
        "--version", required=True, help="the suite version to create; it can never change afterwards"
    )
    p.set_defaults(handler=suite_push)
