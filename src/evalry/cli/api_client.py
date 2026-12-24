"""Calling the Evalry API from the CLI: the token comes from the environment, https is required (except for localhost), and every
failure becomes a message a person can act on."""

import json
import os
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel

from evalry.generation.remote import require_https


class ApiError(Exception):
    """Why the call could not be made or answered, in words to print after ``error:``. The command exits 2."""


def get_json[T: BaseModel](api: str, path: str, model: type[T]) -> T:
    """GET ``path`` on the API at ``api`` and parse the answer as ``model``. The token is never a flag: it would end up in history."""
    token = os.environ.get("EVALRY_TOKEN", "")
    if not token:
        raise ApiError("set EVALRY_TOKEN to an access token for the API.")
    try:
        require_https(api)
        req = urllib.request.Request(f"{api.rstrip('/')}{path}", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return model.model_validate_json(resp.read())
    except urllib.error.HTTPError as e:
        raise ApiError(f"the API returned {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except (OSError, ValueError) as e:
        raise ApiError(str(e)) from e


def send_json[T: BaseModel](
    method: str, api: str, path: str, body: BaseModel, model: type[T]
) -> tuple[int, T]:
    """Send ``body`` as JSON with PUT or POST and return the HTTP status with the parsed answer (for an idempotent PUT: 201 new,
    200 the same content again). The token comes from the environment, never a flag, and https is required except for localhost."""
    token = os.environ.get("EVALRY_TOKEN", "")
    if not token:
        raise ApiError("set EVALRY_TOKEN to an access token for the API.")
    try:
        require_https(api)
        req = urllib.request.Request(
            f"{api.rstrip('/')}{path}", data=body.model_dump_json().encode(), method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )  # fmt: skip
        with urllib.request.urlopen(req, timeout=60) as resp:
            return int(resp.status), model.model_validate_json(resp.read())
    except urllib.error.HTTPError as e:
        raise ApiError(f"the API returned {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except (OSError, ValueError) as e:
        raise ApiError(str(e)) from e


def put_json[T: BaseModel](api: str, path: str, body: BaseModel, model: type[T]) -> tuple[int, T]:
    return send_json("PUT", api, path, body, model)


def post_json[T: BaseModel](api: str, path: str, body: BaseModel, model: type[T]) -> tuple[int, T]:
    return send_json("POST", api, path, body, model)


def call_json(
    method: str,
    api: str,
    path: str,
    *,
    body: Any = None,
    query: dict[str, str] | None = None,
    auth: bool = True,
) -> tuple[int, Any]:
    """Call any operation and return the HTTP status with the parsed JSON (None for an empty answer). This is the generic
    counterpart of the typed helpers above, for ``evalry api``; the token still comes from the environment and https is still
    required except for localhost. ``auth=False`` is for the few public operations (liveness)."""
    token = os.environ.get("EVALRY_TOKEN", "")
    if auth and not token:
        raise ApiError("set EVALRY_TOKEN to an access token for the API.")
    headers = {"Authorization": f"Bearer {token}"} if auth else {}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    url = f"{api.rstrip('/')}{path}" + (f"?{urlencode(query)}" if query else "")
    try:
        require_https(api)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return int(resp.status), (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        raise ApiError(f"the API returned {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except (OSError, ValueError) as e:
        raise ApiError(str(e)) from e
