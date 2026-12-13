"""Getting a dataset from files to an approver: convert task files, check locally, push to a project, move through review."""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ValidationError

from evalry.cli.api_client import ApiError, post_json, put_json
from evalry.cli.common import Subparsers
from evalry.datasets import DatasetItem, DatasetVersion
from evalry.datasets.checks import CheckConfig, CheckReport, SandboxUnavailable, run_checks
from evalry.datasets.convert import tasks_to_items
from evalry.datasets.validation import ensure_sandbox, sandbox_runner
from evalry.scheduler.suite import load_suite

PENDING = "reference_validation did not run"  # a worker runs it after upload; locally it needs --sandbox


class _Body(BaseModel):
    items: list[DatasetItem]


class _Created(BaseModel):
    content_hash: str
    state: str
    errors: int
    blockers: list[str]


class _Move(BaseModel):
    to: Literal["draft", "review", "approved", "deprecated"]
    note: str = ""


class _Moved(BaseModel):
    state: str
    content_hash: str


def _brief(e: ValidationError) -> str:
    """What is wrong and where, without echoing the offending value (it may be item content)."""
    return "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()[:5])


def _load(path: Path) -> list[DatasetItem]:
    try:
        return _Body.model_validate(yaml.safe_load(path.read_text())).items
    except ValidationError as e:
        raise ValueError(f"{path} is not a valid dataset file: {_brief(e)}") from e
    except (OSError, yaml.YAMLError) as e:
        raise ValueError(f"cannot read {path}: {e}") from e


def _version(items: list[DatasetItem], dataset_id: str = "local", version: str = "local") -> DatasetVersion:
    try:
        return DatasetVersion(
            dataset_id=dataset_id,
            version=version,
            items=items,
            created_by="local",
            created_at=datetime.now(UTC),
        )
    except ValidationError as e:
        raise ValueError(_brief(e)) from e


def from_tasks(args: argparse.Namespace) -> int:
    """Exit 0 = written, 2 = bad tasks or options."""
    try:
        created = date.fromisoformat(args.created) if args.created else date.today()
        items = tasks_to_items(
            load_suite(args.directory), source=args.source, author=args.author, licence=args.licence, created=created,
            synthetic=args.synthetic, held_out_share=args.held_out_share, validation_share=args.validation_share,
        )  # fmt: skip
        args.out.write_text(
            json.dumps({"items": [i.model_dump(mode="json") for i in items]}, indent=1) + "\n"
        )
    except ValidationError as e:
        print(f"error: {_brief(e)}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    by_split = Counter(i.split for i in items)
    print(
        f"wrote {args.out}: {len(items)} items ({dict(sorted(by_split.items()))}). Next: evalry dataset-check {args.out}"
    )
    return 0


def _render(report: CheckReport) -> list[str]:
    lines = []
    for r in report.results:
        lines.append(
            f"  {r.check:<22} {r.status}" + (f": {r.reason}" if r.reason and r.status != "passed" else "")
        )
        lines += [f"      {f.item_id or '-'}: [{f.severity}] {f.message}" for f in r.findings[:5]]
        if len(r.findings) > 5:
            lines.append(f"      ... and {len(r.findings) - 5} more")
    return lines


def check(args: argparse.Namespace) -> int:
    """Exit 0 = nothing blocks approval (a pending sandbox check is not a failure), 1 = something blocks, 2 = bad input or sandbox."""
    try:
        version = _version(_load(args.file))
        runner = None
        if args.sandbox:
            runner = sandbox_runner(args.timeout)
            ensure_sandbox(runner)  # a sandbox that cannot run must not look like items that fail
        report = run_checks(version, CheckConfig(runner=runner))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except SandboxUnavailable as e:
        print(
            f"error: {e}. Nothing was checked; fix Docker, or run without --sandbox and let a worker do it.",
            file=sys.stderr,
        )
        return 2
    held = sum(i.split == "held_out" for i in version.items)
    print(f"Checked {len(version.items)} items ({held} held out), content hash {version.content_hash}")
    print("\n".join(_render(report)))
    blockers = [b for b in report.blockers() if not b.startswith(PENDING)]
    pending = len(report.blockers()) > len(blockers)
    if blockers:
        print("Blocks approval:\n" + "\n".join(f"  - {b}" for b in blockers))
        return 1
    print(
        "Nothing blocks approval."
        + (
            " The sandbox check still has to run (a worker does it after upload, or use --sandbox)."
            if pending
            else ""
        )
    )
    return 0


def push(args: argparse.Namespace) -> int:
    """Exit 0 = stored (or already stored with the same content), 2 = bad file or the API refused."""
    try:
        items = _load(args.file)
        _version(
            items, args.dataset_id, args.version
        )  # the rules across items (unique ids), before any request
        status, made = put_json(
            args.api, f"/v1/projects/{args.project}/datasets/{args.dataset_id}/versions/{args.version}", _Body(items=items), _Created
        )  # fmt: skip
    except (ValueError, ApiError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    verb = "stored" if status == 201 else "already stored with this content"
    held = sum(i.split == "held_out" for i in items)
    print(
        f"{verb}: {args.dataset_id}@{args.version}, {len(items)} items ({held} held out), state {made.state}, hash {made.content_hash}"
    )
    if made.blockers:
        print("Cannot be approved yet:\n" + "\n".join(f"  - {b}" for b in made.blockers))
    waiting = any(b.startswith(PENDING) for b in made.blockers)
    steps = (
        ["an operator's `evalry dataset-validate` has run (it files the sandbox result)"] if waiting else []
    )
    steps += [
        "an author moves it to review: evalry dataset-move ... --to review",
        "an approver approves it: evalry dataset-move ... --to approved",
    ]
    print("Next, once:\n" + "\n".join(f"  {n}. {s}" for n, s in enumerate(steps, 1)))
    return 0


def move(args: argparse.Namespace) -> int:
    """Exit 0 = moved, 2 = the API refused (for example approval while a check blocks it)."""
    try:
        _, moved = post_json(
            args.api, f"/v1/projects/{args.project}/datasets/{args.dataset_id}/versions/{args.version}/state",
            _Move(to=args.to, note=args.note), _Moved,
        )  # fmt: skip
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"{args.dataset_id}@{args.version} is now {moved.state} (hash {moved.content_hash})")
    return 0


def _api_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--api", required=True, help="API base URL (https; http only for localhost); token from EVALRY_TOKEN"
    )
    p.add_argument("--project", required=True)
    p.add_argument("--dataset-id", required=True)
    p.add_argument("--version", required=True, help="the dataset version; it can never change afterwards")


def register(sub: Subparsers) -> None:
    ft = sub.add_parser(
        "dataset-from-tasks",
        help="turn a directory of task files into a dataset file, with provenance and a fixed split",
    )
    ft.add_argument("directory", type=Path, help="a directory of v1 task YAML files")
    ft.add_argument("--out", type=Path, required=True)
    ft.add_argument("--source", required=True, help="where the tasks came from (recorded on every item)")
    ft.add_argument("--author", required=True)
    ft.add_argument("--licence", required=True, help="SPDX id, or 'proprietary' / 'unknown'")
    ft.add_argument(
        "--synthetic",
        action="store_true",
        help="the tasks were written for this dataset, not taken from real data",
    )
    ft.add_argument("--created", help="creation date, YYYY-MM-DD (default today)")
    ft.add_argument(
        "--held-out-share",
        type=float,
        default=0.2,
        help="share of items held out of every view (default 0.2)",
    )
    ft.add_argument(
        "--validation-share", type=float, default=0.1, help="share of items in validation (default 0.1)"
    )
    ft.set_defaults(handler=from_tasks)

    ck = sub.add_parser(
        "dataset-check", help="run a dataset file's quality checks locally, before uploading it"
    )
    ck.add_argument("file", type=Path, help="a dataset file: JSON or YAML with an `items` list")
    ck.add_argument(
        "--sandbox",
        action="store_true",
        help="also run reference validation in Docker (a worker otherwise does it later)",
    )
    ck.add_argument(
        "--timeout", type=float, default=10, help="seconds each reference or stub may run with --sandbox"
    )
    ck.set_defaults(handler=check)

    pu = sub.add_parser(
        "dataset-push",
        help="store a dataset file in a project as an immutable version (API; token from EVALRY_TOKEN)",
    )
    pu.add_argument("file", type=Path)
    _api_options(pu)
    pu.set_defaults(handler=push)

    mv = sub.add_parser(
        "dataset-move",
        help="move a dataset version to review, approved or deprecated (API; token from EVALRY_TOKEN)",
    )
    _api_options(mv)
    mv.add_argument("--to", required=True, choices=["draft", "review", "approved", "deprecated"])
    mv.add_argument("--note", default="", help="why, recorded in the version's history")
    mv.set_defaults(handler=move)
