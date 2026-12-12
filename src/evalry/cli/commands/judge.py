"""Judge calibration: measure a judge against human labels."""

import argparse
import json
import os
import sys
from pathlib import Path

from evalry.cli.common import Subparsers
from evalry.judge.calibration import Labeled, calibrate
from evalry.judge.remote import RemoteJudge


def register(sub: Subparsers) -> None:
    cal = sub.add_parser(
        "judge-calibrate",
        help="measure a judge against human labels (plan §6); sends the labeled code to the judge service and spends tokens",
    )
    cal.add_argument("labels", type=Path, help='JSON list of {"prompt", "code", "human_score"} (20+ items)')
    cal.add_argument(
        "--judge-url", required=True, help="judge service base URL; token from EVALRY_JUDGE_TOKEN"
    )
    cal.add_argument(
        "--repeats", type=int, default=2, help="times each item is judged, for the stability check"
    )
    cal.add_argument(
        "--sensitivity", choices=["public", "internal", "confidential", "restricted"], default="internal"
    )
    cal.add_argument(
        "--out", type=Path, help="write the report JSON here; upload it to the judge-calibrations endpoint"
    )
    cal.set_defaults(handler=judge_calibrate)


def judge_calibrate(args: argparse.Namespace) -> int:
    """Exit 0 = every target met, 1 = judge not calibrated, 2 = bad input. Never auto-records: an approver uploads the report."""
    token = os.environ.get("EVALRY_JUDGE_TOKEN", "")
    if not token:
        print("error: set EVALRY_JUDGE_TOKEN to the judge service token.", file=sys.stderr)
        return 2
    try:
        labeled = [Labeled.model_validate(x) for x in json.loads(args.labels.read_text())]
        report = calibrate(
            RemoteJudge(args.judge_url, token, sensitivity=args.sensitivity), labeled, repeats=args.repeats
        )
    except (OSError, ValueError, RuntimeError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(report.model_dump_json(indent=2))
    print(
        f"judge {report.judge_version}: agreement within one point {report.agreement_within_one:.2f} (need 0.75), "
        f"stability {report.stability:.2f} (need 0.90), injection-resistant {report.injection_resistant} "
        f"over {report.items} items: {'PASS' if report.passed else 'FAIL'}"
    )
    return 0 if report.passed else 1
