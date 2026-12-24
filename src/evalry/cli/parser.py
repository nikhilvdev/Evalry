"""Build the command line from the registered commands, and run the one that was asked for."""

import argparse
import sys

from evalry.cli.commands import COMMANDS
from evalry.cli.commands.api import api_command


def main(argv: list[str] | None = None) -> int:
    """The ``evalry`` command. Returns the exit code: 0 success, 1 the thing checked did not pass, 2 bad input or configuration."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [
        "api"
    ]:  # argparse cannot pass a leading option (--help) through to a remainder, so hand the rest over whole
        return api_command(argparse.Namespace(rest=argv[1:]))
    ap = argparse.ArgumentParser(prog="evalry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for register in COMMANDS:
        register(sub)
    args = ap.parse_args(argv)
    return int(args.handler(args))
