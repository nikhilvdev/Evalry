from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from evalry import datasets as ds

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def item(
    id: str,
    split: ds.Split = "dev",
    tags: tuple[str, ...] = (),
    sensitivity: ds.Sensitivity = "internal",
    content: dict[str, Any] | None = None,
) -> ds.DatasetItem:
    return ds.DatasetItem.model_validate({
        "id": id, "content": content or {"kind": "code_task", "prompt": f"task {id}"}, "split": split,
        "tags": list(tags),
        "provenance": {
            "source": "synthetic generator", "author": "tester", "licence": "MIT",
            "created": date(2026, 12, 1), "synthetic": True, "sensitivity": sensitivity,
        },
    })  # fmt: skip


def version(*items: ds.DatasetItem, name: str = "v1") -> ds.DatasetVersion:
    return ds.DatasetVersion(
        dataset_id="ds", version=name, items=list(items), created_by="alice", created_at=NOW
    )


def test_hash_ignores_item_order_and_changes_with_any_content() -> None:
    a, b = item("a"), item("b", "held_out")
    assert version(a, b).content_hash == version(b, a).content_hash
    assert (
        version(a, b).content_hash
        != version(a, item("b", "held_out", content={"kind": "code_task", "prompt": "other"})).content_hash
    )
    assert (
        version(a, b).content_hash != version(a, item("b", "dev")).content_hash
    )  # the split is part of the content


def test_a_version_needs_items_with_unique_ids() -> None:
    with pytest.raises(ValidationError, match="at least one"):
        version()
    with pytest.raises(ValidationError, match="unique"):
        version(item("a"), item("a"))


@pytest.mark.parametrize("bad", ["", "../x", "a b", "-lead", "x" * 129])
def test_bad_ids_are_refused(bad: str) -> None:
    with pytest.raises(ValidationError):
        item(bad)
    with pytest.raises(ValidationError):
        ds.DatasetVersion(dataset_id=bad, version="v1", items=[item("a")], created_by="a", created_at=NOW)


def test_tags_are_validated_sorted_and_deduplicated() -> None:
    assert item("a", tags=("risk:high", "language:python", "risk:high")).tags == [
        "language:python",
        "risk:high",
    ]
    with pytest.raises(ValidationError, match="lower case"):
        item("a", tags=("Risk High",))


def test_the_version_takes_the_most_sensitive_item() -> None:
    v = version(item("a"), item("b", sensitivity="restricted"), item("c", sensitivity="public"))
    assert v.sensitivity == "restricted"


def test_split_keeps_held_out_items_out_of_the_record() -> None:
    v = version(item("a"), item("b", "validation"), item("h1", "held_out"), item("h2", "held_out"))
    record, held = ds.split_version(v)
    assert [i.id for i in record.items] == ["a", "b"] and record.held_out_count == 2
    assert {i.id for i in held} == {"h1", "h2"} and record.content_hash == v.content_hash
    assert "h1" not in record.model_dump_json()
    assert ds.merge(record, held).content_hash == v.content_hash  # the runner side can rebuild it exactly


def test_merge_refuses_items_that_do_not_match_the_recorded_hash() -> None:
    record, held = ds.split_version(
        version(item("a"), item("h", "held_out", content={"kind": "code_task", "prompt": "secret"}))
    )
    tampered = [
        held[0].model_copy(update={"content": ds.CodeTaskContent(kind="code_task", prompt="changed")})
    ]
    with pytest.raises(ValueError, match="does not match its recorded hash"):
        ds.merge(record, tampered)
    with pytest.raises(ValueError, match="does not match its recorded hash"):
        ds.merge(record, [])  # held-out items missing


def test_lifecycle_allows_the_documented_moves_only() -> None:
    ok: list[tuple[ds.State, ds.State]] = [
        ("draft", "review"), ("review", "approved"), ("review", "draft"), ("approved", "deprecated"),
        ("draft", "deprecated"),
    ]  # fmt: skip
    for current, to in ok:
        ds.check_transition(current, to, actor="bob", creator="alice", sensitivity="internal")
    bad: list[tuple[ds.State, ds.State]] = [
        ("draft", "approved"), ("approved", "draft"), ("approved", "review"), ("deprecated", "approved"),
        ("deprecated", "draft"),
    ]  # fmt: skip
    for current, to in bad:
        with pytest.raises(ValueError, match="cannot move"):
            ds.check_transition(current, to, actor="bob", creator="alice", sensitivity="internal")
    with pytest.raises(ValueError, match="no lifecycle"):
        ds.check_transition(None, "review", actor="a", creator="a", sensitivity="internal")


@pytest.mark.parametrize("sensitivity", ["confidential", "restricted"])
def test_sensitive_versions_need_a_second_approver(sensitivity: ds.Sensitivity) -> None:
    with pytest.raises(ValueError, match="second approver"):
        ds.check_transition("review", "approved", actor="alice", creator="alice", sensitivity=sensitivity)
    ds.check_transition("review", "approved", actor="bob", creator="alice", sensitivity=sensitivity)


@pytest.mark.parametrize("sensitivity", ["public", "internal"])
def test_a_one_person_team_may_approve_its_own_non_sensitive_data(sensitivity: ds.Sensitivity) -> None:
    ds.check_transition("review", "approved", actor="alice", creator="alice", sensitivity=sensitivity)


def event(state: ds.State) -> ds.DatasetEvent:
    return ds.DatasetEvent(dataset_id="ds", version="v1", state=state, actor="a", at=NOW)


def test_current_state_is_the_last_event() -> None:
    assert ds.current_state([]) is None
    assert ds.current_state([event("draft"), event("review"), event("draft")]) == "draft"


def test_diff_reports_added_removed_changed_and_a_changed_held_out_set() -> None:
    old = ds.split_version(version(item("a"), item("b"), item("c"), item("h", "held_out"), name="v1"))[0]
    new = ds.split_version(
        version(
            item("a"),
            item("b", content={"kind": "code_task", "prompt": "edited"}),
            item("d"),
            item("h", "held_out"),
            name="v2",
        )
    )[0]
    d = ds.diff(old, new)
    assert (d.added, d.removed, d.changed) == (["d"], ["c"], ["b"])
    assert d.held_out_changed is None  # visible items changed too, so the hashes cannot say which part moved
    same = ds.split_version(
        version(
            item("a"),
            item("b"),
            item("c"),
            item("h", "held_out", content={"kind": "custom", "data": {"p": 1}}),
            name="v3",
        )
    )[0]
    d2 = ds.diff(old, same)
    assert (d2.added, d2.removed, d2.changed) == (
        [],
        [],
        [],
    ) and d2.held_out_changed is True  # visible equal, hashes differ
    fewer = ds.split_version(version(item("a"), item("b"), item("c"), name="v4"))[0]
    assert ds.diff(old, fewer).held_out_changed is True
    assert ds.diff(old, old).held_out_changed is False


PROV = {"source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01"}


def parse(content: dict[str, Any]) -> ds.DatasetItem:
    return ds.DatasetItem.model_validate({"id": "a", "content": content, "split": "dev", "provenance": PROV})


def test_content_kinds_have_typed_fields_and_defaults() -> None:
    task = parse({"kind": "code_task", "prompt": "p", "tests": "assert 1"})
    assert isinstance(task.content, ds.CodeTaskContent) and task.content.language == "python"
    assert task.content.reference is None and task.content.stub is None
    label = parse({"kind": "text_label", "prompt": "p", "label": "safe"})
    assert isinstance(label.content, ds.TextLabelContent) and label.content.label == "safe"
    custom = parse({"kind": "custom", "data": {"anything": [1, {"x": None}]}})
    assert isinstance(custom.content, ds.CustomContent) and custom.content.data["anything"][0] == 1


def test_a_typo_in_a_field_name_is_an_error_not_silently_ignored() -> None:
    with pytest.raises(ValidationError, match="refrence"):
        parse({"kind": "code_task", "prompt": "p", "tests": "t", "refrence": "return 1"})
    with pytest.raises(ValidationError):
        parse({"kind": "custom", "data": {"a": 1}, "extra": 1})  # only `data` is free-form


@pytest.mark.parametrize(
    "content",
    [
        {"prompt": "no kind"},
        {"kind": "mystery", "prompt": "p"},
        {"kind": "code_task"},
        {"kind": "code_task", "prompt": ""},
        {"kind": "code_task", "prompt": "p", "tests": ""},
        {"kind": "code_task", "prompt": "p", "language": "Not Valid"},
        {"kind": "code_task", "prompt": "p", "tests": 5},
        {"kind": "text_label", "prompt": "p"},
        {"kind": "text_label", "prompt": "p", "label": ["a"]},
        {"kind": "text_label", "prompt": "p", "label": None},
        {"kind": "custom"},
        {"kind": "custom", "data": {}},
    ],
)
def test_invalid_content_is_rejected(content: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        parse(content)


def test_labels_keep_their_type_and_are_never_coerced() -> None:
    for label in ("1", 1, 1.5, True, False):
        got = parse({"kind": "text_label", "prompt": "p", "label": label}).content
        assert isinstance(got, ds.TextLabelContent) and got.label == label and type(got.label) is type(label)


def test_the_kind_is_part_of_the_content_and_an_item_survives_a_json_round_trip() -> None:
    as_task = parse({"kind": "code_task", "prompt": "same"})
    as_custom = parse({"kind": "custom", "data": {"prompt": "same"}})
    assert ds.item_hash(as_task) != ds.item_hash(as_custom)
    for it in (as_task, as_custom, parse({"kind": "text_label", "prompt": "p", "label": 2})):
        assert ds.DatasetItem.model_validate(it.model_dump(mode="json")) == it


def test_coverage_shows_empty_splits_and_thin_tags() -> None:
    v = version(
        item("a", tags=("language:python",)), item("b", tags=("language:python",)),
        item("c", tags=("language:python",)), item("d", "validation", tags=("risk:high",)),
    )  # fmt: skip
    c = ds.coverage(ds.split_version(v)[0], min_per_tag=3)
    assert c.by_split == {"dev": 3, "validation": 1, "held_out": 0}
    assert c.empty_splits == ["held_out"] and c.thin_tags == ["risk:high"]
    assert c.by_tag == {"language:python": 3, "risk:high": 1}
