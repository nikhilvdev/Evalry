"""The shape of ``tests/``: unit tests mirror the source packages, shared code lives in ``tests/helpers``, tests never import each other."""

import ast
from collections import Counter
from pathlib import Path

import evalry

TESTS = Path(__file__).resolve().parents[2]
UNIT = TESTS / "unit"
SRC = Path(evalry.__file__).parent
# Folders of unit tests that are not a source package: guards on the layout itself, and the single-module ``log`` and ``schemas``.
EXTRA = {"architecture", "log", "schemas"}


def all_test_files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("test_*.py") if "__pycache__" not in p.parts)


def test_unit_tests_live_in_a_folder_named_after_the_package_they_test() -> None:
    packages = {p.name for p in SRC.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    loose = sorted(p.name for p in UNIT.glob("test_*.py"))
    assert not loose, f"{loose} at the top of tests/unit: put each in the folder of the package it tests"
    folders = {p.name for p in UNIT.iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert not folders - packages - EXTRA, (
        f"tests/unit/{sorted(folders - packages - EXTRA)} is not an evalry package: unit tests mirror evalry/<package>"
    )


def test_unit_test_folders_are_not_nested_further() -> None:
    deep = [str(p.relative_to(TESTS)) for p in UNIT.rglob("test_*.py") if p.parent.parent != UNIT]
    assert not deep, f"{deep}: keep tests directly inside tests/unit/<package>/, one level deep"


def test_file_names_are_unique_because_pytest_imports_them_by_name() -> None:
    names = Counter(p.name for p in all_test_files())
    assert not {n for n, c in names.items() if c > 1}, (
        "two test files share a name: pytest cannot import both"
    )


def test_tests_import_shared_code_from_helpers_never_from_each_other() -> None:
    for path in all_test_files():
        for node in ast.walk(ast.parse(path.read_text())):
            module = node.module if isinstance(node, ast.ImportFrom) else None
            if module and module.startswith(("tests.unit", "tests.sandbox", "tests.golden")):
                raise AssertionError(
                    f"{path.relative_to(TESTS)} imports {module}: move what it needs to tests/helpers (or conftest.py)"
                )
