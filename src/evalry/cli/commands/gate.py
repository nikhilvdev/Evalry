"""The hard gate: decide pass or block for a run record and record the decision."""

import argparse
import getpass
import os
import sys
from pathlib import Path

import yaml

from evalry.audit.chain import AuditLog
from evalry.cli.common import Subparsers
from evalry.gates.hard import GateException, HardGateRule, decide
from evalry.schemas import RunRecord


def register(sub: Subparsers) -> None:
    gate = sub.add_parser(
        "gate", help="hard gate: decide pass/block for a run record and record the decision"
    )
    gate.add_argument("run", type=Path)
    gate.add_argument("--rule", type=Path, required=True, help="YAML of evalry.gates.hard.HardGateRule")
    gate.add_argument("--exceptions", type=Path, help="YAML list of evalry.gates.hard.GateException")
    gate.add_argument("--environment", choices=["dev", "staging", "production"], default="dev")
    gate.add_argument("--project", default="local")
    gate.add_argument("--actor", default=getpass.getuser())
    gate.add_argument("--audit-log", type=Path, required=True)
    gate.add_argument("--out", type=Path, help="write the signed decision JSON here")
    gate.set_defaults(handler=run_gate)


def run_gate(args: argparse.Namespace) -> int:
    """Exit 0 = pass, 1 = block, 2 = bad input. The signing key comes from EVALRY_GATE_KEY, never from a flag."""
    try:
        record = RunRecord.model_validate_json(args.run.read_text())
        rule = HardGateRule.model_validate(yaml.safe_load(args.rule.read_text()))
        raw = yaml.safe_load(args.exceptions.read_text()) if args.exceptions else []
        exceptions = [GateException.model_validate(e) for e in raw]
        key = os.environ.get("EVALRY_GATE_KEY", "").encode() or None
        decision = decide(
            record, rule, actor=args.actor, environment=args.environment, project_id=args.project,
            key=key, audit=AuditLog(args.audit_log), exceptions=exceptions,
        )  # fmt: skip
    except (OSError, ValueError, yaml.YAMLError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(decision.model_dump_json(indent=2))
    print(
        f"gate {decision.gate}: {decision.outcome.upper()} ({decision.environment}, signed={bool(decision.signature)})"
    )
    for reason in decision.reasons:
        print(f"  - {reason}")
    return 0 if decision.outcome == "pass" else 1
