"""The public API contract (plan §18): the OpenAPI document people read, and the rules that keep it honest.

* ``operations``: the wording (description, tags, a summary per operation), kept in one table so nothing ships undocumented;
* ``builder``: completes FastAPI's spec with authentication and the error responses, and renders it;
* ``models``: the one error shape.

Run ``uv run python -m evalry.api.contract > schemas/openapi.json`` to regenerate the committed document.
"""

from evalry.api.contract.builder import (
    SPEC_PATH,
    build_openapi,
    install,
    openapi_spec,
    operation_id,
    operation_name,
    render,
)
from evalry.api.contract.models import Error, Problem
from evalry.api.contract.operations import DESCRIPTION, ERROR_TEXT, OPERATIONS, TAGS

__all__ = [
    "DESCRIPTION", "ERROR_TEXT", "OPERATIONS", "SPEC_PATH", "TAGS", "Error", "Problem", "build_openapi", "install",
    "openapi_spec", "operation_id", "operation_name", "render",
]  # fmt: skip
