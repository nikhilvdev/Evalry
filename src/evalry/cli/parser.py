"""Build the command line from the registered commands, and run the one that was asked for."""

import argparse

from evalry.cli.commands import COMMANDS


def main(argv: list[str] | None = None) -> int:
    """The ``evalry`` command. Returns the exit code: 0 success, 1 the thing checked did not pass, 2 bad input or configuration."""
    ap = argparse.ArgumentParser(prog="evalry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for register in COMMANDS:
        register(sub)
    args = ap.parse_args(argv)
    return int(args.handler(args))
