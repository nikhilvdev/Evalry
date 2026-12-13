"""The shape of ``evalry.access`` and the invariant it exists for: every operation on a project goes through the role check."""

import ast
import inspect
from pathlib import Path

import evalry.access as access_package
from evalry.access import ScopedStore
from evalry.access.scoped.base import ScopedBase

ROOT = Path(access_package.__file__).parent
SCOPED = ROOT / "scoped"

# Public operations on a project that do not call ``_resolve`` themselves, and why that is safe.
NOT_RESOLVING = {
    "role_of": "is the lookup _resolve is built on: it returns only the caller's own role, None for a foreign or missing project",
    "create_project": "creates the project, so there is none to resolve: it checks for a tenant admin itself",
    "dispute_exceptions": "delegates to get_dispute, which resolves the caller's READ role first",
}


def domain_modules() -> list[Path]:
    return sorted(p for p in SCOPED.glob("*.py") if p.name not in {"__init__.py", "base.py"})


def test_every_domain_module_is_a_base_of_scoped_store() -> None:
    bases = {
        b.__module__.rsplit(".", 1)[1]
        for b in ScopedStore.__mro__
        if b not in (ScopedStore, ScopedBase, object)
    }
    assert bases == {p.stem for p in domain_modules()}, (
        "A module in evalry/access/scoped is not a base of ScopedStore (or the reverse): its operations would not exist."
    )


def test_domains_depend_on_the_base_and_never_on_each_other() -> None:
    for path in domain_modules():
        imports = {
            n.module
            for n in ast.walk(ast.parse(path.read_text()))
            if isinstance(n, ast.ImportFrom) and n.module
        }
        bad = {
            m for m in imports if m.startswith("evalry.access.scoped") and m != "evalry.access.scoped.base"
        }
        assert not bad, (
            f"{path.name} imports {sorted(bad)}: a domain must stand on its own; share code through the base"
        )


def test_every_public_operation_on_a_project_checks_the_role_first() -> None:
    checked = 0
    for name, fn in inspect.getmembers(ScopedStore, inspect.isfunction):
        if name.startswith("_") or "project_id" not in inspect.signature(fn).parameters:
            continue
        checked += 1
        if name in NOT_RESOLVING:
            continue
        assert "self._resolve(" in inspect.getsource(fn), (
            f"ScopedStore.{name} takes a project but never calls self._resolve: it would skip the role and tenant check"
        )
    assert checked > 40  # the guard actually looked at the operations, not at an empty class


def test_the_named_exceptions_are_real_and_still_needed() -> None:
    for name in NOT_RESOLVING:
        source = inspect.getsource(getattr(ScopedStore, name))
        assert "self._resolve(" not in source, f"{name} resolves now: remove it from NOT_RESOLVING"
    assert "member_role" in inspect.getsource(ScopedStore.role_of)
    assert "is_tenant_admin" in inspect.getsource(ScopedStore.create_project)
    assert "self.get_dispute(" in inspect.getsource(ScopedStore.dispute_exceptions)


def test_the_access_package_root_holds_only_its_small_modules() -> None:
    files = {p.name for p in ROOT.iterdir() if p.is_file()}
    assert files == {"__init__.py", "errors.py", "model.py", "service.py", "store.py"}
