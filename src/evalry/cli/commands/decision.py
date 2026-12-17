"""Check a signed gate decision offline: was it made by this server's key, and is it unchanged (plan §6)."""

import argparse
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from evalry.cli.common import Subparsers
from evalry.gates.hard import GateDecision, signed_by
from evalry.gates.keys import describe, keys_from_env


def verify(args: argparse.Namespace) -> int:
    """Exit 0 = signature valid, 1 = unsigned or not made by any given key, 2 = the file or the keys are unusable. The keys
    (EVALRY_GATE_KEY, and EVALRY_GATE_KEYS_RETIRED after a rotation) come from the environment, never a flag."""
    keys = keys_from_env(os.environ)
    if not keys:
        print("error: set EVALRY_GATE_KEY to the server's signing key to check a decision.", file=sys.stderr)
        return 2
    try:
        decision = GateDecision.model_validate_json(args.decision.read_text())
    except (OSError, ValidationError) as e:
        print(f"error: cannot read {args.decision} as a gate decision: {e}", file=sys.stderr)
        return 2
    if not decision.signature:
        print("PROBLEM: the decision is not signed (only production decisions are).", file=sys.stderr)
        return 1
    index = signed_by(decision, keys)
    if index is None:
        print(
            "PROBLEM: the signature does not match: the decision was changed, or none of the given keys is the server's. "
            "After a rotation, list the old keys in EVALRY_GATE_KEYS_RETIRED.",
            file=sys.stderr,
        )
        return 1
    print(f"valid: decision {decision.decision_id} ({decision.outcome}) signed with {describe(index)}.")
    return 0


def register(sub: Subparsers) -> None:
    dv = sub.add_parser(
        "decision-verify", help="check a gate decision's signature offline (key from EVALRY_GATE_KEY)"
    )
    dv.add_argument("decision", type=Path, help="the decision JSON, as GET .../decisions/{id} returns it")
    dv.set_defaults(handler=verify)
