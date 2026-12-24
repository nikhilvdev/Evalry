"""One module per area of the command line. Each defines ``register(sub)``, which adds its subcommands and sets each one's
``handler``; ``COMMANDS`` is the order they appear in ``evalry --help``."""

from collections.abc import Callable

from evalry.cli.commands import (
    admin,
    api,
    audit,
    baselines,
    compare,
    dataset_authoring,
    datasets,
    decision,
    gate,
    grade,
    judge,
    node,
    reports,
    snapshot,
    suites,
    worker,
    worker_keys,
)
from evalry.cli.common import Subparsers

COMMANDS: list[Callable[[Subparsers], None]] = [
    grade.register,  # run, suite
    suites.register,  # suite-push
    baselines.register,  # baseline-approve, baseline-retire, baseline-list
    compare.register,  # compare
    gate.register,  # gate
    worker.register,  # worker, worker-keygen
    worker_keys.register,  # worker-key-add, worker-key-revoke, worker-key-list
    audit.register,  # audit-export, audit-verify
    decision.register,  # decision-verify
    dataset_authoring.register,  # dataset-from-tasks, dataset-check, dataset-push, dataset-move
    datasets.register,  # dataset-validate
    node.register,  # node-check, reap
    snapshot.register,  # snapshot
    judge.register,  # judge-calibrate
    reports.register,  # health, monitor
    admin.register,  # migrate, bootstrap-tenant
    api.register,  # api: every API operation, generated from the contract
]
