"""Paging over HTTP: complete pages, filters, bad cursors, limit bounds, stability and tenant scoping."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers.api import Env
from tests.helpers.dataset_api import BASE, SECRET, item

V1 = f"{BASE}/ds/versions/v1"


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    env.setup_project("globex")
    return env


def put_items(e: Env, items: list[dict[str, Any]], path: str = V1, tenant: str = "acme") -> None:
    r = e.client.put(path, json={"items": items}, headers=e.h(f"{tenant}-author", tenant))
    assert r.status_code == 201, r.text


def walk(c: TestClient, url: str, headers: dict[str, str], limit: int) -> list[list[Any]]:
    """Follow next_cursor to the end; returns the items of each page."""
    pages: list[list[Any]] = []
    cursor: str | None = None
    while True:
        query = f"limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        r = c.get(f"{url}{'&' if '?' in url else '?'}{query}", headers=headers)
        assert r.status_code == 200, r.text
        pages.append(r.json()["items"])
        cursor = r.json()["next_cursor"]
        if cursor is None:
            return pages


def five_items() -> list[dict[str, Any]]:
    return [
        item("a"), item("b", "validation"), item("c"), {**item("d"), "tags": ["risk:high"]}, item("e"),
        item("h", "held_out", prompt="hidden", answer=SECRET),
    ]  # fmt: skip


def test_items_are_returned_in_id_order_a_page_at_a_time_and_never_include_held_out(e: Env) -> None:
    put_items(e, five_items())
    pages = walk(e.client, f"{V1}/items", e.h("acme-viewer"), 2)
    assert [[i["id"] for i in p] for p in pages] == [["a", "b"], ["c", "d"], ["e"]]
    everything = e.client.get(
        f"{V1}/items", headers=e.h("acme-viewer")
    )  # the default page size covers all five
    assert [i["id"] for i in everything.json()["items"]] == ["a", "b", "c", "d", "e"]
    assert everything.json()["next_cursor"] is None and SECRET not in everything.text


def test_items_can_be_filtered_by_split_and_tag_and_the_filters_page_too(e: Env) -> None:
    put_items(e, five_items())
    h, c = e.h("acme-viewer"), e.client
    assert [i["id"] for i in c.get(f"{V1}/items?split=validation", headers=h).json()["items"]] == ["b"]
    assert [i["id"] for i in c.get(f"{V1}/items?tag=risk:high", headers=h).json()["items"]] == ["d"]
    assert [i["id"] for i in c.get(f"{V1}/items?split=dev&tag=language:python", headers=h).json()["items"]] == [
        "a", "c", "e",
    ]  # fmt: skip
    filtered = walk(c, f"{V1}/items?split=dev", h, 2)
    assert [[i["id"] for i in p] for p in filtered] == [["a", "c"], ["d", "e"]]
    assert (
        c.get(f"{V1}/items?split=held_out", headers=h).status_code == 422
    )  # held-out items cannot be asked for
    assert c.get(f"{V1}/items?tag=Bad Tag", headers=h).status_code == 422
    assert c.get(f"{V1}/items?tag=nothing:here", headers=h).json() == {"items": [], "next_cursor": None}


def test_limits_are_bounded_and_a_bad_cursor_is_a_clear_400(e: Env) -> None:
    put_items(e, five_items())
    h, c = e.h("acme-viewer"), e.client
    for bad in ("0", "201", "-1", "abc", ""):
        r = c.get(f"{V1}/items?limit={bad}", headers=h)
        assert r.status_code == 422 and "problems" in r.json(), bad
    assert c.get(f"{V1}/items?limit=200", headers=h).status_code == 200
    r = c.get(f"{V1}/items?cursor=not-a-cursor", headers=h)
    assert r.status_code == 400 and "cursor" in r.json()["error"] and set(r.json()) == {"error"}
    assert c.get(f"{V1}/items?cursor={'x' * 600}", headers=h).status_code == 422


def test_the_version_is_a_summary_and_never_carries_the_items(e: Env) -> None:
    put_items(e, five_items())
    summary = e.client.get(V1, headers=e.h("acme-viewer")).json()
    assert set(summary) == {"dataset_id", "version", "content_hash", "state", "item_count", "held_out_count"}
    assert (summary["item_count"], summary["held_out_count"]) == (5, 1)


def test_lists_of_datasets_versions_and_history_are_paged(e: Env) -> None:
    for name in ("d1", "d2", "d3", "d4", "d5"):
        put_items(e, [item("a")], f"{BASE}/{name}/versions/v1")
    h, c = e.h("acme-viewer"), e.client
    assert walk(c, BASE, h, 2) == [["d1", "d2"], ["d3", "d4"], ["d5"]]
    for v in ("v2", "v3"):
        put_items(e, [item("a"), item(v)], f"{BASE}/d1/versions/{v}")
    assert walk(c, f"{BASE}/d1/versions", h, 2) == [["v1", "v2"], ["v3"]]
    move = f"{BASE}/d1/versions/v1/state"
    for to in ("review", "draft", "review"):
        assert c.post(move, json={"to": to}, headers=e.h("acme-author")).status_code == 200
    states = [[ev["state"] for ev in p] for p in walk(c, f"{BASE}/d1/versions/v1/history", h, 3)]
    assert states == [["draft", "review", "draft"], ["review"]]


def test_a_keyset_walk_is_not_disturbed_by_datasets_created_between_pages(e: Env) -> None:
    for name in ("d1", "d2", "d3", "d4"):
        put_items(e, [item("a")], f"{BASE}/{name}/versions/v1")
    h, c = e.h("acme-viewer"), e.client
    first = c.get(f"{BASE}?limit=2", headers=h).json()
    assert first["items"] == ["d1", "d2"]
    put_items(e, [item("a")], f"{BASE}/d0/versions/v1")  # sorts before the cursor
    put_items(e, [item("a")], f"{BASE}/d25/versions/v1")  # sorts after it
    rest = c.get(f"{BASE}?limit=10&cursor={first['next_cursor']}", headers=h).json()
    assert rest["items"] == ["d25", "d3", "d4"] and rest["next_cursor"] is None


def test_a_cursor_never_crosses_tenants(e: Env) -> None:
    put_items(e, five_items())  # acme: a, b, c, d, e
    put_items(e, [item("x"), item("y"), item("z")], tenant="globex")
    c = e.client
    page = c.get(f"{V1}/items?limit=2", headers=e.h("acme-viewer"))
    mine = c.get(f"{V1}/items?cursor={page.json()['next_cursor']}", headers=e.h("globex-viewer", "globex"))
    assert mine.status_code == 200 and [i["id"] for i in mine.json()["items"]] == ["x", "y", "z"]
    assert c.get(f"{V1}/items", headers=e.h("globex-viewer", "globex")).json()["next_cursor"] is None
    other = c.get(f"{BASE}/ds/versions/v1/items", headers=e.h("acme-viewer")).json()
    assert {i["id"] for i in other["items"]} == {"a", "b", "c", "d", "e"}  # globex's items never appear


def test_unknown_versions_and_anonymous_callers_are_refused_on_the_items_route(e: Env) -> None:
    put_items(e, five_items())
    assert e.client.get(f"{BASE}/ds/versions/nope/items", headers=e.h("acme-viewer")).status_code == 404
    assert e.client.get(f"{V1}/items", headers=e.h("globex-viewer", "globex")).status_code == 404
    assert e.client.get(f"{V1}/items").status_code == 401
