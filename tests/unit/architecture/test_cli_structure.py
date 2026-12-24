"""The shape of the ``evalry.cli`` package: one module per area, each registering its subcommands, none depending on another."""

import argparse
import ast
from pathlib import Path

import evalry.cli as cli_package
from evalry.cli.commands import COMMANDS

CLI = Path(cli_package.__file__).parent
SUBCOMMANDS = {
    "api", "run", "suite", "compare", "gate", "worker", "node-check", "reap", "snapshot", "judge-calibrate", "health",
    "monitor", "migrate", "bootstrap-tenant", "tenant-quota-set", "worker-bind", "worker-unbind", "plugins", "retention-purge", "delete-content", "dataset-erase", "restore-verify", "dataset-validate", "suite-push", "dataset-from-tasks", "dataset-check", "dataset-push", "dataset-move", "baseline-approve", "baseline-retire", "baseline-list", "worker-keygen", "worker-key-add", "worker-key-revoke", "worker-key-list", "audit-export", "audit-verify", "decision-verify",
}  # fmt: skip


def test_every_command_module_is_registered() -> None:
    on_disk = {p.stem for p in (CLI / "commands").glob("*.py") if p.name != "__init__.py"}
    registered = {register.__module__.rsplit(".", 1)[1] for register in COMMANDS}
    assert on_disk == registered and len(COMMANDS) == len(on_disk), (
        "A module in evalry/cli/commands is not listed in COMMANDS (or the reverse): its subcommands would not exist."
    )


def test_the_documented_subcommands_exist_and_each_has_a_handler() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    for register in COMMANDS:
        register(sub)
    assert set(sub.choices) == SUBCOMMANDS
    for name, parser in sub.choices.items():
        assert callable(parser.get_default("handler")), f"{name} has no handler"


def test_commands_do_not_depend_on_each_other() -> None:
    for path in (CLI / "commands").glob("*.py"):
        if path.name == "__init__.py":
            continue
        imports = {
            n.module
            for n in ast.walk(ast.parse(path.read_text()))
            if isinstance(n, ast.ImportFrom) and n.module
        }
        bad = {m for m in imports if m.startswith("evalry.cli.commands")}
        assert not bad, (
            f"{path.name} imports {sorted(bad)}: share code through evalry.cli.common or api_client instead"
        )
