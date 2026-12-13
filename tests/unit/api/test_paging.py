import base64
import json

import pytest

from evalry.access import AccessError
from evalry.api.core.paging import MAX_LIMIT, page_by_key, page_by_offset


def walk_keys(rows: list[str], limit: int) -> list[list[str]]:
    pages, cursor = [], None
    while True:
        page, cursor = page_by_key(rows, str, limit, cursor)
        pages.append(page)
        if cursor is None:
            return pages


def test_keyset_pages_cover_every_item_once_in_order_whatever_the_input_order() -> None:
    rows = ["e", "c", "a", "d", "b"]
    assert walk_keys(rows, 2) == [["a", "b"], ["c", "d"], ["e"]]
    assert [x for page in walk_keys(rows, 1) for x in page] == sorted(rows)


def test_the_last_page_has_no_cursor_even_when_it_is_exactly_full() -> None:
    assert page_by_key(["a", "b"], str, 2, None) == (["a", "b"], None)
    assert page_by_key(["a", "b", "c"], str, 2, None)[1] is not None
    assert page_by_key([], str, 10, None) == ([], None)
    assert page_by_key(["a"], str, 200, None) == (["a"], None)


def test_a_keyset_cursor_survives_items_added_before_and_after_it() -> None:
    rows = ["b", "d", "f", "h"]
    first, cursor = page_by_key(rows, str, 2, None)
    assert first == ["b", "d"] and cursor is not None
    rows += ["a", "c", "g"]  # one sorts before the cursor, one lands inside the rest, one after
    rest, end = page_by_key(rows, str, 10, cursor)
    assert (
        rest == ["f", "g", "h"] and end is None
    )  # nothing repeated, nothing the first page covered, nothing skipped


def test_keyset_order_is_by_code_point_so_it_matches_the_database_collation() -> None:
    rows = ["Z", "a", "é", "10", "9"]
    assert [x for page in walk_keys(rows, 2) for x in page] == sorted(rows) == ["10", "9", "Z", "a", "é"]


def test_keyset_works_on_objects_through_their_key() -> None:
    rows = [{"id": "b"}, {"id": "a"}, {"id": "c"}]
    page, cursor = page_by_key(rows, lambda r: r["id"], 2, None)
    assert [r["id"] for r in page] == ["a", "b"]
    assert page_by_key(rows, lambda r: r["id"], 2, cursor) == ([{"id": "c"}], None)


def test_offset_pages_follow_the_list_order_and_new_rows_land_at_the_end() -> None:
    rows = [3, 1, 2]  # an append-only chronological list keeps its own order
    first, cursor = page_by_offset(rows, 2, None)
    assert first == [3, 1] and cursor is not None
    rows.append(9)
    assert page_by_offset(rows, 2, cursor) == ([2, 9], None)
    assert page_by_offset([], 5, None) == ([], None) and page_by_offset([1], 1, None) == ([1], None)


def cursor_of(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "bad",
    [
        "!!!",
        "not-base64-%%%",
        cursor_of("text"),
        cursor_of([1]),
        cursor_of({"x": 1}),
        cursor_of(None),
        "a" * 300,
    ],
)
def test_garbage_cursors_are_refused_with_advice(bad: str) -> None:
    with pytest.raises(AccessError, match="Start again without a cursor"):
        page_by_key(["a", "b"], str, 1, bad)
    with pytest.raises(AccessError, match="Start again without a cursor"):
        page_by_offset(["a", "b"], 1, bad)


def test_an_empty_cursor_means_the_first_page() -> None:
    assert page_by_key(["a", "b"], str, 1, "")[0] == ["a"] and page_by_offset(["a", "b"], 1, "")[0] == ["a"]


def test_a_cursor_of_the_wrong_kind_or_value_is_refused() -> None:
    with pytest.raises(AccessError):
        page_by_offset(["a", "b"], 1, cursor_of({"k": "a"}))  # a keyset cursor is not an offset
    with pytest.raises(AccessError):
        page_by_key(["a", "b"], str, 1, cursor_of({"o": 1}))
    for bad_offset in (-1, True, 1.5, "1"):
        with pytest.raises(AccessError):
            page_by_offset(["a", "b"], 1, cursor_of({"o": bad_offset}))
    with pytest.raises(AccessError):
        page_by_key(["a"], str, 1, cursor_of({"k": 5}))


def test_a_cursor_past_the_end_is_an_empty_last_page_not_an_error() -> None:
    assert page_by_offset(["a"], 5, cursor_of({"o": 99})) == ([], None)
    assert page_by_key(["a"], str, 5, cursor_of({"k": "zzz"})) == ([], None)


def test_the_maximum_page_size_is_two_hundred() -> None:
    assert MAX_LIMIT == 200
    assert len(page_by_key([f"{i:04}" for i in range(500)], str, MAX_LIMIT, None)[0]) == 200
