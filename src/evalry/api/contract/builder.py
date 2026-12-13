"""Builds the OpenAPI document: FastAPI's spec completed from ``operations``, with authentication and the error responses.

``schemas/openapi.json`` is the committed copy. A test compares it with what this build generates, so an API change is always
visible in review. Regenerate it with ``uv run python -m evalry.api.contract > schemas/openapi.json``.
"""

import json
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from evalry.api.contract.models import Error, Problem
from evalry.api.contract.operations import DESCRIPTION, ERROR_TEXT, OPERATIONS, TAGS

SPEC_PATH = Path(__file__).resolve().parents[4] / "schemas" / "openapi.json"


def operation_id(name: str) -> str:
    """The public operation id of a route function: ``list_dataset_items`` becomes ``listDatasetItems``."""
    head, *rest = name.split("_")
    return head + "".join(p.capitalize() for p in rest)


def operation_name(route: APIRoute) -> str:
    """Passed to FastAPI as ``generate_unique_id_function``: while the spec is built each operation carries its route function's
    name, which ``build_openapi`` then looks up in ``OPERATIONS``. Public API, so it works however routers are nested."""
    return route.name


def build_openapi(app: FastAPI) -> dict[str, Any]:
    """FastAPI's spec, completed: tags, summaries, readable operation ids, authentication and the error responses."""
    spec = get_openapi(
        title="Evalry API", version=app.version, description=DESCRIPTION, routes=app.routes, tags=TAGS
    )
    for path, item in spec["paths"].items():
        for method, op in item.items():
            name = op["operationId"]  # the route function's name (see operation_name)
            if name not in OPERATIONS:
                raise KeyError(
                    f"Route {name!r} ({method.upper()} {path}) has no entry in evalry.api.contract.OPERATIONS. "
                    "Add a tag and a summary so it is documented."
                )
            tag, summary = OPERATIONS[name]
            op["tags"], op["summary"], op["operationId"] = [tag], summary, operation_id(name)
            public = path == "/healthz"
            codes: list[str] = [] if public else ["401", "403"]
            if "{project_id}" in path:
                codes.append("404")
            if method != "get" and not public:
                codes.append("409")
            if any(p.get("name") == "cursor" for p in op.get("parameters", [])):
                codes.append("400")
            if op.get("parameters") or op.get("requestBody"):
                codes.append("422")
            op["responses"].pop("422", None)  # FastAPI's own, in a shape we do not return
            if not public:
                op["security"] = [{"bearerAuth": []}]
            for code in codes:
                op["responses"].setdefault(
                    code,
                    {
                        "description": ERROR_TEXT[code],
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                    },
                )
    components = spec.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    for dropped in ("HTTPValidationError", "ValidationError"):
        schemas.pop(dropped, None)
    for model in (Problem, Error):
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        schema.pop("$defs", None)
        schemas[model.__name__] = schema
    components["securitySchemes"] = {
        "bearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": "An OIDC access token. The tenant comes from its tenant_id claim.",
        }
    }
    return spec


def install(app: FastAPI) -> None:
    """Make ``app.openapi()`` (and so /openapi.json) return the completed spec."""

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = build_openapi(app)
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def openapi_spec() -> dict[str, Any]:
    """The spec of this build. It does not depend on configuration, so a throwaway app with throwaway keys is enough."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    from evalry.access import Store
    from evalry.api.app import create_app
    from evalry.api.core.auth import StaticKeys, TokenVerifier
    from evalry.audit.chain import AuditLog

    with tempfile.TemporaryDirectory() as tmp:
        audit = AuditLog(Path(tmp) / "audit.jsonl")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        verifier = TokenVerifier(issuer="spec", audience="spec", keys=StaticKeys(key))
        app = create_app(store=Store(audit), audit=audit, verifier=verifier, environment="dev", gate_key=None)
        return app.openapi()


def render(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, ensure_ascii=False) + "\n"
