"""The shape of the ``evalry.api`` package: routes in routers, models in schemas, orchestration in services, wiring in app."""

import ast
from pathlib import Path

import evalry.api as api_package
from evalry.api.routers import ROUTERS

API = Path(api_package.__file__).parent


def modules(folder: str) -> list[Path]:
    return sorted(p for p in (API / folder).glob("*.py") if p.name != "__init__.py")


def imported(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
            out |= {f"{node.module}.{a.name}" for a in node.names}
    return out


def test_the_package_root_holds_only_entry_points_and_folders() -> None:
    files = {p.name for p in API.iterdir() if p.is_file()}
    assert files == {"__init__.py", "__main__.py", "app.py", "server.py"}, (
        f"{sorted(files - {'__init__.py', '__main__.py', 'app.py', 'server.py'})} at the root of evalry/api: put it in core/, "
        "routers/, schemas/, services/ or contract/ (see docs/usage.md, 'Where API code goes')"
    )


def test_every_router_module_is_registered() -> None:
    on_disk = {p.stem for p in modules("routers")}
    prefix = "evalry.api.routers."
    registered = {
        m.removeprefix(prefix) for m in imported(API / "routers" / "__init__.py") if m.startswith(prefix)
    }
    assert on_disk == registered and len(ROUTERS) == len(on_disk), (
        "A module in evalry/api/routers is not imported and listed in ROUTERS (or the reverse): its routes would not be served."
    )


def test_services_do_no_http() -> None:
    for path in modules("services"):
        bad = {m for m in imported(path) if m == "fastapi" or m.startswith(("fastapi.", "starlette"))}
        assert not bad, (
            f"{path.name} imports {sorted(bad)}: services return models and raise domain errors, routers do HTTP"
        )


def test_dependencies_point_one_way_router_to_service_to_store() -> None:
    for path in modules("schemas"):
        bad = {m for m in imported(path) if m.startswith(("evalry.api.routers", "evalry.api.services"))}
        assert not bad, (
            f"{path.name} imports {sorted(bad)}: models must not depend on the code that uses them"
        )
    for path in modules("services"):
        bad = {m for m in imported(path) if m.startswith("evalry.api.routers")}
        assert not bad, f"{path.name} imports {sorted(bad)}: a service must not know about a router"


def test_the_app_module_only_wires_and_defines_no_routes() -> None:
    source = (API / "app.py").read_text()
    functions = [n.name for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)]
    assert functions == ["create_app"] and "@app." not in source and len(source.splitlines()) < 100
