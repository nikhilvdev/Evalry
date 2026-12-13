"""Pagination (plan §18): every list endpoint takes ``limit`` and ``cursor`` and answers ``{"items": [...], "next_cursor": ...}``.

A cursor is opaque to clients (base64 JSON) and carries no authority: it only says where the last page ended, and every page is
still read through the caller's tenant and role. Two kinds, chosen by what the list can do between two requests:

* **keyset** for lists sorted by id: the cursor holds the last id, so an id added or sorted in meanwhile never makes a page
  repeat or skip an item;
* **offset** for append-only chronological lists (history, disputes, incidents, calibrations): rows are only ever added at the
  end, so an offset stays valid.

shortcut: the page is cut from the full list the store returns, which is cheap for ids and small records. A list that outgrows
memory needs the limit pushed into the query; the cursor format does not change when that happens.
"""

import base64
import binascii
import json
from bisect import bisect_right
from collections.abc import Callable, Sequence
from typing import Annotated

from fastapi import Query

from evalry.access import AccessError

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

Limit = Annotated[
    int, Query(ge=1, le=MAX_LIMIT, description=f"Items per page, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}).")
]
Cursor = Annotated[
    str | None,
    Query(max_length=512, description="The `next_cursor` of the previous page. Omit it for the first page."),
]


def _encode(field: str, value: str | int) -> str:
    raw = json.dumps({field: value}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str, field: str) -> str | int:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))[field]
    except (ValueError, KeyError, TypeError, binascii.Error):
        raise AccessError("The cursor is not valid. Start again without a cursor.") from None
    ok = (
        isinstance(value, str)
        if field == "k"
        else isinstance(value, int) and not isinstance(value, bool) and value >= 0
    )
    if not ok:
        raise AccessError("The cursor is not valid. Start again without a cursor.")
    return value  # type: ignore[no-any-return]


def page_by_key[T](
    rows: Sequence[T], key: Callable[[T], str], limit: int = DEFAULT_LIMIT, cursor: str | None = None
) -> tuple[list[T], str | None]:
    """One page of ``rows`` in ascending ``key`` order (keys are unique), and the cursor of the next page or None."""
    ordered = sorted(rows, key=key)
    keys = [key(r) for r in ordered]
    start = bisect_right(keys, str(_decode(cursor, "k"))) if cursor else 0
    page = ordered[start : start + limit]
    more = start + limit < len(ordered)
    return page, (_encode("k", key(page[-1])) if more and page else None)


def page_by_offset[T](
    rows: Sequence[T], limit: int = DEFAULT_LIMIT, cursor: str | None = None
) -> tuple[list[T], str | None]:
    """One page of an append-only list in its own order, and the cursor of the next page or None."""
    start = int(_decode(cursor, "o")) if cursor else 0
    page = list(rows[start : start + limit])
    return page, (_encode("o", start + limit) if start + limit < len(rows) else None)
