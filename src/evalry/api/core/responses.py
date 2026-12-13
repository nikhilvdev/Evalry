"""Response conventions shared by the routers."""

from typing import Any

from fastapi import Response

IDEMPOTENT: dict[int | str, dict[str, Any]] = {
    200: {"description": "The identical version already existed: nothing changed. Safe to retry a PUT."}
}


def created(response: Response, created: bool, location: str) -> None:
    """201 with a Location for a new version; 200 when the identical content was sent again (PUT is idempotent)."""
    response.status_code = 201 if created else 200
    response.headers["Location"] = location
