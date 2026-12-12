"""The top level of the ``evalry`` package: a few conventional modules, everything else in a package by area."""

from pathlib import Path

import evalry

ROOT = Path(evalry.__file__).parent
# The logging convention every module follows (CLAUDE.md) and the public v1 schemas. The CLI is the cli/ package.
ALLOWED = {"__init__.py", "log.py", "schemas.py", "py.typed"}


def test_the_package_root_holds_only_the_conventional_modules() -> None:
    files = {p.name for p in ROOT.iterdir() if p.is_file()}
    assert files == ALLOWED, (
        f"{sorted(files - ALLOWED)} at the top of evalry/: put it in the package for its area "
        "(access, api, datasets, evalops, gates, graders, runner, scheduler, storage, tasks, ...)"
    )


def test_every_package_says_what_it_is() -> None:
    for pkg in sorted(p for p in ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()):
        doc = (pkg / "__init__.py").read_text().lstrip()
        assert doc.startswith(('"""', "'''")), (
            f"evalry/{pkg.name}/__init__.py needs a docstring saying what the package is for"
        )
