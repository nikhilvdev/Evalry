"""Compare two run records with a paired bootstrap over tasks."""

import argparse
import sys
from pathlib import Path

from evalry.cli.common import Subparsers
from evalry.schemas import RunRecord
from evalry.scoring.compare import min_samples, paired_bootstrap, regression_gate, task_means


def register(sub: Subparsers) -> None:
    cmp = sub.add_parser("compare", help="paired-bootstrap comparison of two run records")
    cmp.add_argument("baseline", type=Path)
    cmp.add_argument("candidate", type=Path)
    cmp.add_argument(
        "--threshold", type=float, default=0.05, help="regression gate: block if the CI is below minus this"
    )
    cmp.set_defaults(handler=compare)


def compare(args: argparse.Namespace) -> int:
    """Exit 0 = no regression (or underpowered, reported as advisory), 1 = gate blocks, 2 = bad input."""
    try:
        base = RunRecord.model_validate_json(args.baseline.read_text())
        cand = RunRecord.model_validate_json(args.candidate.read_text())
        if base.suite_version != cand.suite_version:
            raise ValueError(
                f"Suite versions differ ({base.suite_version!r} vs {cand.suite_version!r}). "
                "Compare runs of the same immutable suite version."
            )
        delta = paired_bootstrap(task_means(base), task_means(cand))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"delta={delta.mean:+.3f} 95% CI [{delta.lo:+.3f}, {delta.hi:+.3f}] over {len(task_means(base).keys() & task_means(cand).keys())} tasks"
    )
    try:
        blocked = regression_gate(
            delta,
            args.threshold,
            n_tasks=len(task_means(cand)),
            min_samples=min(min_samples(base), min_samples(cand)),
        )
    except ValueError as e:
        print(f"advisory only: {e}")
        return 0
    print("REGRESSION: gate blocks" if blocked else "no regression beyond the threshold")
    return 1 if blocked else 0
