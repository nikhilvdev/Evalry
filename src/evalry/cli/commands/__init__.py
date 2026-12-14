"""One module per area of the command line. Each defines ``register(sub)``, which adds its subcommands and sets each one's
``handler``; ``COMMANDS`` is the order they appear in ``evalry --help``."""

from collections.abc import Callable

from evalry.cli.commands import (
    admin,
    baselines,
    compare,
    dataset_authoring,
    datasets,
    gate,
    grade,
    judge,
    node,
    reports,
    snapshot,
    suites,
    worker,
)
from evalry.cli.common import Subparsers

COMMANDS: list[Callable[[Subparsers], None]] = [
    grade.register,  # run, suite
    suites.register,  # suite-push
    baselines.register,  # baseline-approve, baseline-retire, baseline-list
    compare.register,  # compare
    gate.register,  # gate
    worker.register,  # worker
    dataset_authoring.register,  # dataset-from-tasks, dataset-check, dataset-push, dataset-move
    datasets.register,  # dataset-validate
    node.register,  # node-check, reap
    snapshot.register,  # snapshot
    judge.register,  # judge-calibrate
    reports.register,  # health, monitor
    admin.register,  # migrate, bootstrap-tenant
]
