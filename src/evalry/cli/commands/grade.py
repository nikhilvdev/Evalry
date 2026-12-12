"""Local grading (plan §18, local mode): one solution against one task, or a directory of tasks with N samples."""

import argparse
import getpass
import hashlib
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from evalry.audit.chain import AuditLog
from evalry.billing.cost import Rates, check_budget, estimate
from evalry.cli.common import ISOLATION_HELP, Subparsers
from evalry.generation.base import FakeGenerator
from evalry.graders.cache import GradeCache
from evalry.graders.python_tests import DEFAULT_ISOLATION
from evalry.log import get_logger
from evalry.scheduler.engine import grade
from evalry.scheduler.suite import load_suite, run_suite, summarize
from evalry.schemas import RunRecord, Task, load_task

log = get_logger("cli")


def register(sub: Subparsers) -> None:
    run = sub.add_parser("run", help="grade a solution file against a task")
    run.add_argument("task", type=Path)
    run.add_argument("solution", type=Path)
    run.add_argument("--out", type=Path, help="write the run record JSON here")
    run.add_argument("--timeout", type=float, default=10)
    run.add_argument(
        "--isolation", choices=["rpc", "inprocess"], default=DEFAULT_ISOLATION, help=ISOLATION_HELP
    )
    run.add_argument("--suite-version", default="local", help="immutable suite version this task belongs to")
    run.set_defaults(handler=grade_one)
    suite = sub.add_parser("suite", help="run every task in a directory with N samples from recorded replies")
    suite.add_argument("directory", type=Path)
    suite.add_argument(
        "--replies", type=Path, required=True, help='JSON {"task_id": ["reply", ...]}, one reply per sample'
    )
    suite.add_argument("--samples", type=int, default=1)
    suite.add_argument("-k", type=int, default=1, help="k for pass@k")
    suite.add_argument("--suite-version", default="local")
    suite.add_argument("--out", type=Path)
    suite.add_argument("--timeout", type=float, default=10)
    suite.add_argument(
        "--isolation", choices=["rpc", "inprocess"], default=DEFAULT_ISOLATION, help=ISOLATION_HELP
    )
    suite.add_argument(
        "--workers",
        type=int,
        default=1,
        help="jobs in flight at once; each rpc sample runs two containers (~512 MB)",
    )
    suite.add_argument("--project", default="local", help="project id for limits, budget and audit")
    suite.add_argument(
        "--actor", default=getpass.getuser(), help="who is running this, recorded in the audit log"
    )
    suite.add_argument(
        "--audit-log", type=Path, help="append run and job events to this hash-chained audit file"
    )
    suite.add_argument(
        "--cache-dir",
        type=Path,
        help="reuse grading results across runs (keyed by code, tests, grader, image)",
    )
    suite.add_argument(
        "--rates", type=Path, help="JSON of evalry.billing.cost.Rates; prints the estimate before the run"
    )
    suite.add_argument(
        "--budget",
        type=float,
        help="USD hard stop; needs --rates. Refuses to start if the estimate exceeds it",
    )
    suite.add_argument(
        "--expected-tokens-out", type=int, default=500, help="per-sample output tokens for the estimate"
    )
    suite.set_defaults(handler=grade_suite)


def grade_one(args: argparse.Namespace) -> int:
    try:
        result = grade(
            load_task(args.task), args.solution.read_text(), timeout_s=args.timeout, isolation=args.isolation
        )
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    record = RunRecord(
        run_id=uuid.uuid4().hex,
        suite_version=args.suite_version,
        started_at=datetime.now(UTC),
        results=[result],
    )
    if args.out:
        args.out.write_text(record.model_dump_json(indent=2))
    log.info("graded", task_id=result.task_id, composite=result.composite)
    print(f"{result.task_id}: composite={result.composite:.2f}")
    return 0 if result.composite == 1.0 else 1


def _estimate(args: argparse.Namespace, tasks: list[Task]) -> None:
    """Print the pre-run estimate and enforce the budget (plan §15). Input tokens are approximated as chars / 4."""
    if args.budget is not None and args.rates is None:
        raise ValueError("--budget needs --rates to estimate against. Pass a rates JSON file.")
    if args.rates is None:
        return
    rates = Rates.model_validate_json(args.rates.read_text())
    tokens_in = sum(len(t.prompt) for t in tasks) // 4 // max(len(tasks), 1)
    cost = estimate(
        rates,
        tasks=len(tasks),
        samples=args.samples,
        tokens_in=tokens_in,
        tokens_out=args.expected_tokens_out,
    )
    print(f"estimated cost: ${cost:.4f} ({len(tasks)} tasks x {args.samples} samples)")
    if args.budget is not None:
        check_budget(cost, args.budget)


def grade_suite(args: argparse.Namespace) -> int:
    try:
        replies = json.loads(args.replies.read_text())
        tasks = load_suite(args.directory)
        _estimate(args, tasks)
        cache = GradeCache(args.cache_dir) if args.cache_dir else None
        record = run_suite(
            tasks,
            lambda t, i: FakeGenerator(
                replies.get(t.id, [])[i : i + 1]
            ),  # one scripted reply per (task, sample)
            samples=args.samples,
            suite_version=args.suite_version,
            timeout_s=args.timeout,
            cache=cache,
            isolation=args.isolation,
            workers=args.workers,
            project_id=args.project,
            generator_hash=hashlib.sha256(args.replies.read_bytes()).hexdigest(),
            budget_usd=args.budget if args.budget is not None else float("inf"),
            audit=AuditLog(args.audit_log) if args.audit_log else None,
            actor=args.actor,
        )
    except (OSError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(record.model_dump_json(indent=2))
    if cache:
        print(f"grading cache: {cache.hits} hits, {cache.misses} misses")
    for tid, t in summarize(record, args.k).items():
        p = "n/a" if t.pass_at_k is None else f"{t.pass_at_k:.2f}"
        print(
            f"{tid}: mean={t.stats.mean:.2f} min={t.stats.min:.2f} max={t.stats.max:.2f} std={t.stats.std:.2f} pass@{args.k}={p}"
        )
    return 0
