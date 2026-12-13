"""Dataset registry (plan §5 A): datasets as versioned, owned, checkable assets.

A version is immutable and identified by a content hash that does not depend on item order. Its lifecycle (draft, review,
approved, deprecated) is an append-only list of events, never an edited field, so history cannot be rewritten and only an
``approved`` version can gate. Held-out items exist to catch overfitting to the eval, so every human-facing view drops them.
"""

import hashlib
import json
import re
from collections import Counter
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

Split = Literal["dev", "validation", "held_out"]
Sensitivity = Literal["public", "internal", "confidential", "restricted"]
State = Literal["draft", "review", "approved", "deprecated"]

_SENSITIVITY_RANK: dict[str, int] = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"  # also used for the API path parameters
_ID = re.compile(ID_PATTERN)
TAG_PATTERN = r"^[a-z0-9][a-z0-9._:-]{0,63}$"  # also used to validate the tag filter of the items endpoint
_TAG = re.compile(TAG_PATTERN)
SECOND_APPROVER_FROM: Sensitivity = "confidential"  # plan §6: sensitive changes need a second approver

# Moving "backwards" is only allowed from review (a rejected version goes back to draft, as a new event).
ALLOWED: dict[State, frozenset[State]] = {
    "draft": frozenset({"review", "deprecated"}),
    "review": frozenset({"draft", "approved", "deprecated"}),
    "approved": frozenset({"deprecated"}),
    "deprecated": frozenset(),
}


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Provenance(_Frozen):
    """Where an item came from. Production data never enters a dataset: use synthetic or masked equivalents."""

    source: str = Field(min_length=1, max_length=500)
    author: str = Field(min_length=1, max_length=200)
    licence: str = Field(min_length=1, max_length=100, description="SPDX id, or 'proprietary' / 'unknown'.")
    created: date
    synthetic: bool = False
    sensitivity: Sensitivity = "internal"


class CodeTaskContent(_Frozen):
    """A programming task: the prompt, the hidden tests, and optionally a reference solution and a stub to validate them."""

    kind: Literal["code_task"]
    prompt: str = Field(min_length=1, max_length=100_000)
    language: str = Field(default="python", pattern=r"^[a-z][a-z0-9+#._-]{0,31}$")
    tests: str | None = Field(
        default=None, min_length=1, max_length=200_000, description="Hidden tests; never sent to a generator."
    )
    reference: str | None = Field(
        default=None, min_length=1, max_length=200_000, description="A solution that must pass the tests."
    )
    stub: str | None = Field(
        default=None, min_length=1, max_length=200_000, description="A solution that must fail the tests."
    )


class TextLabelContent(_Frozen):
    """Text with a human-assigned label: ground truth for a classification eval or for judge calibration."""

    kind: Literal["text_label"]
    prompt: str = Field(min_length=1, max_length=100_000)
    label: StrictStr | StrictInt | StrictFloat | StrictBool


class CustomContent(_Frozen):
    """Anything else. The shape of ``data`` belongs to the consuming eval; only size, secrets and PII are checked."""

    kind: Literal["custom"]
    data: dict[str, Any] = Field(min_length=1)


Content = Annotated[CodeTaskContent | TextLabelContent | CustomContent, Field(discriminator="kind")]


class DatasetItem(_Frozen):
    id: str
    content: Content = Field(description="The task or example. `kind` selects its shape.")
    split: Split
    tags: list[str] = Field(
        default_factory=list, max_length=32, description="For example language:python, risk:high."
    )
    provenance: Provenance

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID.fullmatch(v):
            raise ValueError("Item ids use letters, digits, '.', '_' and '-', up to 128 characters.")
        return v

    @field_validator("tags")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        bad = [t for t in v if not _TAG.fullmatch(t)]
        if bad:
            raise ValueError(
                f"Tags must be lower case letters, digits and . _ : - (up to 64 characters); {len(bad)} did not match."
            )
        return sorted(set(v))


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def item_hash(item: DatasetItem) -> str:
    return _digest(item.model_dump(mode="json"))


class DatasetVersion(_Frozen):
    dataset_id: str
    version: str
    items: list[DatasetItem]
    created_by: str
    created_at: datetime

    @field_validator("dataset_id", "version")
    @classmethod
    def _names(cls, v: str) -> str:
        if not _ID.fullmatch(v):
            raise ValueError("Dataset ids and versions use letters, digits, '.', '_' and '-'.")
        return v

    @model_validator(mode="after")
    def _items(self) -> "DatasetVersion":
        if not self.items:
            raise ValueError("A dataset version needs at least one item.")
        ids = [i.id for i in self.items]
        if len(set(ids)) != len(ids):
            dup = sorted(i for i, n in Counter(ids).items() if n > 1)
            raise ValueError(f"Item ids must be unique within a version; repeated: {dup[:5]}.")
        return self

    @property
    def content_hash(self) -> str:
        """Same items in any order give the same hash, so a gate can pin exactly what it ran against."""
        return _digest(sorted(item_hash(i) for i in self.items))

    @property
    def sensitivity(self) -> Sensitivity:
        """The most sensitive item sets the version's class (it decides who may approve and which providers may be used)."""
        top = max(self.items, key=lambda i: _SENSITIVITY_RANK[i.provenance.sensitivity])
        return top.provenance.sensitivity


class DatasetEvent(_Frozen):
    dataset_id: str
    version: str
    state: State
    actor: str
    at: datetime
    note: str = Field(default="", max_length=2000)


class DatasetRecord(_Frozen):
    """What the registry stores for a version and hands out: every item except the held-out ones, plus the hash of all of them.

    The held-out items are kept apart (and only the runner side can read them), so a record cannot leak them by accident.
    """

    dataset_id: str
    version: str
    content_hash: str
    sensitivity: Sensitivity
    items: list[DatasetItem]
    held_out_count: int
    held_out_gradable: list[str] = Field(
        default=[],
        description="Ids of the held-out code tasks that have tests. Ids only, never content: the API needs them to queue "
        "grading jobs, a worker reads the items themselves. They appear in run results anyway.",
    )
    held_out_tags: dict[str, list[str]] = Field(
        default={},
        description="The tags of each id in held_out_gradable, so a gate can require held-out tasks by tag without the API ever "
        "reading an item. Tags are labels the author chose; they say nothing of the item's content.",
    )
    created_by: str
    created_at: datetime


def is_gradable(item: DatasetItem) -> bool:
    """A code task with tests: the only kind a suite or a run can grade."""
    return item.content.kind == "code_task" and item.content.tests is not None


def split_version(v: DatasetVersion) -> tuple[DatasetRecord, list[DatasetItem]]:
    """Separate a new version into its shareable record and its held-out items."""
    shown = [i for i in v.items if i.split != "held_out"]
    held = [i for i in v.items if i.split == "held_out"]
    record = DatasetRecord(
        dataset_id=v.dataset_id, version=v.version, content_hash=v.content_hash, sensitivity=v.sensitivity,
        items=shown, held_out_count=len(held), held_out_gradable=[i.id for i in held if is_gradable(i)],
        held_out_tags={i.id: list(i.tags) for i in held if is_gradable(i)},
        created_by=v.created_by, created_at=v.created_at,
    )  # fmt: skip
    return record, held


def merge(record: DatasetRecord, held_out: list[DatasetItem]) -> DatasetVersion:
    """Runner side: rebuild the full version and check it still matches the hash recorded when it was created."""
    full = DatasetVersion(
        dataset_id=record.dataset_id, version=record.version, items=[*record.items, *held_out],
        created_by=record.created_by, created_at=record.created_at,
    )  # fmt: skip
    if full.content_hash != record.content_hash or len(held_out) != record.held_out_count:
        raise ValueError(
            f"Dataset {record.dataset_id!r} version {record.version!r} does not match its recorded hash: the stored items "
            "were changed or are incomplete. Do not run against it; restore it from backup and report this."
        )
    return full


class DatasetView(_Frozen):
    """What a person sees: no held-out items, only how many there are."""

    dataset_id: str
    version: str
    content_hash: str
    state: State
    items: list[DatasetItem]
    held_out_count: int


def current_state(events: list[DatasetEvent]) -> State | None:
    """The state after the last event (events are listed oldest first); None if the version has none."""
    return events[-1].state if events else None


def check_transition(
    current: State | None, to: State, *, actor: str, creator: str, sensitivity: Sensitivity
) -> None:
    """Refuse a move the lifecycle does not allow. Role checks belong to the caller; this is the data-side rule."""
    if current is None:
        raise ValueError("This version has no lifecycle yet.")
    if to not in ALLOWED[current]:
        allowed = ", ".join(sorted(ALLOWED[current])) or "nothing (deprecated is final)"
        raise ValueError(f"A {current} dataset version cannot move to {to}; it can move to: {allowed}.")
    needs_second = _SENSITIVITY_RANK[sensitivity] >= _SENSITIVITY_RANK[SECOND_APPROVER_FROM]
    if to == "approved" and needs_second and actor == creator:
        raise ValueError(
            f"This version is {sensitivity}: someone other than its creator must approve it (a second approver)."
        )


def view(record: DatasetRecord, state: State) -> DatasetView:
    return DatasetView(
        dataset_id=record.dataset_id, version=record.version, content_hash=record.content_hash, state=state,
        items=record.items, held_out_count=record.held_out_count,
    )  # fmt: skip


class Diff(_Frozen):
    added: list[str]
    removed: list[str]
    changed: list[str]
    held_out_changed: bool | None = Field(
        description="Whether the held-out items differ (their content is never shown). None when it cannot be told: the "
        "visible items changed too and the held-out count is the same, so the hashes alone do not say which part moved."
    )


def diff(old: DatasetRecord, new: DatasetRecord) -> Diff:
    """What changed between two versions, by item id; an item counts as changed when its hash differs.

    Held-out items are never shown, so they are compared only through the version hash: if the visible items are identical but
    the hashes differ, the held-out set changed.
    """
    a = {i.id: item_hash(i) for i in old.items}
    b = {i.id: item_hash(i) for i in new.items}
    return Diff(
        added=sorted(b.keys() - a.keys()),
        removed=sorted(a.keys() - b.keys()),
        changed=sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
        held_out_changed=True
        if old.held_out_count != new.held_out_count
        else (old.content_hash != new.content_hash if a == b else None),
    )


class DatasetCoverage(_Frozen):
    by_split: dict[str, int]
    by_tag: dict[str, int]
    empty_splits: list[str]
    thin_tags: list[str]


def coverage(record: DatasetRecord, *, min_per_tag: int = 3) -> DatasetCoverage:
    """Counts per split and tag, and what is missing or thin, so gaps are visible before a score is trusted.

    Tag counts cover visible items only: a held-out item's tags are part of what is hidden.
    """
    splits = Counter(i.split for i in record.items)
    by_split = {
        "dev": splits.get("dev", 0),
        "validation": splits.get("validation", 0),
        "held_out": record.held_out_count,
    }
    tags = Counter(t for i in record.items for t in i.tags)
    return DatasetCoverage(
        by_split=by_split,
        by_tag=dict(sorted(tags.items())),
        empty_splits=[s for s, n in by_split.items() if n == 0],
        thin_tags=sorted(t for t, n in tags.items() if n < min_per_tag),
    )
