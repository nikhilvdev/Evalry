"""What every command shares."""

import argparse

ISOLATION_HELP = (
    "rpc: tests run in a separate container (default, gate-grade). inprocess: same process, advisory only"
)

# argparse has no public name for the object ``add_subparsers`` returns.
type Subparsers = argparse._SubParsersAction[argparse.ArgumentParser]
