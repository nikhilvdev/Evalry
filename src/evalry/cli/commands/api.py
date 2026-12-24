"""Every API operation as a command: ``evalry api <operation> ...``, generated from the OpenAPI contract.

The contract is the one source of truth, so nothing here lists operations by hand: a new route appears as a command, with its
path parameters as arguments, its query parameters and the simple fields of its body as flags, and the whole body from
``--body`` or ``--body-file`` (``-`` reads stdin) when a field is a list or an object. A test fails if an operation has no
command. The older hand-written commands (``suite-push`` and others) stay, because they add local checks and readable output.

The contract is built only when ``evalry api`` runs, so every other command starts as fast as before. Output is the API's JSON on
stdout and the HTTP status on stderr; exit 0 on success, 2 on any refusal or bad input. The token comes from EVALRY_TOKEN, never a flag.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from evalry.cli.api_client import ApiError, call_json
from evalry.cli.common import Subparsers

_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")
_METHODS = ("get", "put", "post", "delete", "patch")
_SCALARS = ("string", "integer", "number", "boolean")


def command_name(operation_id: str) -> str:
    """``listDatasetItems`` becomes ``list-dataset-items``."""
    return _CAMEL.sub("-", operation_id).lower()


def _flag(name: str) -> str:
    return name.replace("_", "-")


def _resolve(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if not ref:
        return schema
    node: Any = spec
    for part in str(ref).removeprefix("#/").split("/"):
        node = node[part]
    return _resolve(spec, node)


def _scalar(spec: dict[str, Any], schema: dict[str, Any]) -> str | None:
    """The simple type a flag can carry (a nullable scalar counts), or None for a list or object."""
    s = _resolve(spec, schema)
    if s.get("type") in _SCALARS:
        return str(s["type"])
    options = [o for o in s.get("anyOf", []) if o.get("type") != "null"]
    if len(options) == 1:
        return _scalar(spec, options[0])
    return "string" if "enum" in s else None


def _typed(kind: str, text: str, flag: str) -> Any:
    if text == "null" and kind != "string":
        return None
    try:
        if kind == "integer":
            return int(text)
        if kind == "number":
            return float(text)
        if kind == "boolean":
            if text not in ("true", "false"):
                raise ValueError
            return text == "true"
    except ValueError:
        raise ApiError(f"--{flag} takes {kind} (or null to clear it), not {text!r}.") from None
    return text


def _body(args: argparse.Namespace, op: dict[str, Any]) -> Any:
    """The JSON body: ``--body`` or ``--body-file`` first, then the field flags on top."""
    body: dict[str, Any] | None = None
    if args.body_file:
        text = sys.stdin.read() if args.body_file == "-" else open(args.body_file, encoding="utf-8").read()  # noqa: SIM115
    else:
        text = args.body
    if text is not None:
        try:
            parsed = json.loads(text)
        except ValueError as e:
            raise ApiError(f"the body is not valid JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise ApiError("the body must be a JSON object.")
        body = parsed
    for name, kind in op["fields"].items():
        value = getattr(args, f"b_{name}")
        if value is not None:
            body = {**(body or {}), name: _typed(kind, value, _flag(name))}
    if body is None and op["body_required"]:
        body = {}  # let the API say which fields are missing, in its own words
    return body


def _invoke(args: argparse.Namespace) -> int:
    op = args.operation
    api = args.api or os.environ.get("EVALRY_API", "")
    try:
        if not api:
            raise ApiError("pass --api URL or set EVALRY_API (https; http only for localhost).")
        path = op["path"]
        for name in op["path_params"]:
            path = path.replace("{" + name + "}", quote(str(getattr(args, f"p_{name}")), safe=""))
        query = {
            name: str(getattr(args, f"q_{name}"))
            for name in op["query"]
            if getattr(args, f"q_{name}") is not None
        }
        status, data = call_json(op["method"], api, path, body=_body(args, op), query=query, auth=op["auth"])
    except (ApiError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"HTTP {status}", file=sys.stderr)
    if data is not None:
        print(json.dumps(data, indent=2))
    return 0


def build_parser(spec: dict[str, Any]) -> argparse.ArgumentParser:
    """One subcommand per operation in ``spec``."""
    ap = argparse.ArgumentParser(prog="evalry api", description=__doc__.split("\n\n")[0] if __doc__ else None)
    sub = ap.add_subparsers(dest="operation_name", required=True, metavar="OPERATION")
    for path, item in sorted(spec["paths"].items()):
        for method in _METHODS:
            raw = item.get(method)
            if raw is None:
                continue
            name = command_name(raw["operationId"])
            summary = raw.get("summary", "")
            p = sub.add_parser(
                name, help=f"{method.upper()} {path}: {summary}", description=f"{method.upper()} {path}\n\n{raw.get('description', summary)}",
                formatter_class=argparse.RawDescriptionHelpFormatter,
            )  # fmt: skip
            op: dict[str, Any] = {
                "method": method.upper(), "path": path, "path_params": [], "query": [], "fields": {},
                "body_required": False, "auth": bool(raw.get("security")),
            }  # fmt: skip
            for prm in raw.get("parameters", []):
                if prm["in"] == "path":
                    op["path_params"].append(prm["name"])
                    p.add_argument(
                        f"p_{prm['name']}", metavar=prm["name"], help=prm.get("description", "path parameter")
                    )
                elif prm["in"] == "query":
                    op["query"].append(prm["name"])
                    p.add_argument(
                        f"--{_flag(prm['name'])}",
                        dest=f"q_{prm['name']}",
                        metavar=prm["name"].upper(),
                        help=prm.get("description", "query parameter"),
                    )
            content = (raw.get("requestBody") or {}).get("content", {})
            if content:
                if "application/json" not in content:
                    raise ValueError(f"{name}: only JSON bodies are supported by evalry api.")
                op["body_required"] = bool(raw["requestBody"].get("required"))
                schema = _resolve(spec, content["application/json"]["schema"])
                for field, prop in schema.get("properties", {}).items():
                    if kind := _scalar(spec, prop):
                        op["fields"][field] = kind
                        p.add_argument(
                            f"--{_flag(field)}", dest=f"b_{field}", metavar=kind.upper(),
                            help=_resolve(spec, prop).get("description", f"body field {field}"),
                        )  # fmt: skip
                p.add_argument("--body", help="the JSON body (an object); field flags override it")
                p.add_argument("--body-file", help="read the JSON body from this file, or - for stdin")
            else:
                p.set_defaults(body=None, body_file=None)
            p.add_argument(
                "--api", default="", help="API base URL (https; http only for localhost); default EVALRY_API"
            )
            p.set_defaults(operation=op, handler=_invoke)
    return ap


def load_spec() -> dict[str, Any]:
    """The contract of this build. Imported here, not at the top, so other commands never pay for building the app."""
    from evalry.api.contract import openapi_spec

    return openapi_spec()


def api_command(args: argparse.Namespace, spec_loader: Callable[[], dict[str, Any]] | None = None) -> int:
    """Exit 0 = the API answered 2xx, 2 = refused, unreachable or bad input."""
    ap = build_parser((spec_loader or load_spec)())
    if not args.rest:
        ap.print_help(sys.stderr)
        return 2
    ns = ap.parse_args(args.rest)
    return int(ns.handler(ns))


def register(sub: Subparsers) -> None:
    p = sub.add_parser(
        "api",
        add_help=False,
        help="call any API operation, generated from the API contract: evalry api OPERATION ... (evalry api --help lists them)",
    )
    p.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    p.set_defaults(handler=lambda a: api_command(a))
