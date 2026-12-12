"""Dataset versions: what a client sends and what it gets back."""

from pydantic import Field

from evalry import datasets
from evalry.api.schemas.common import NEXT, Body


class EventPage(Body):
    items: list[datasets.DatasetEvent]
    next_cursor: str | None = Field(default=None, description=NEXT)


class DatasetItemPage(Body):
    items: list[datasets.DatasetItem]
    next_cursor: str | None = Field(default=None, description=NEXT)


class DatasetBody(Body):
    items: list[datasets.DatasetItem] = Field(min_length=1, max_length=10_000)


class DatasetCreated(Body):
    dataset_id: str
    version: str
    content_hash: str
    state: datasets.State
    errors: int = Field(description="Error findings from the quality checks; see the check report.")
    blockers: list[str] = Field(description="Why this version cannot be approved yet (empty when it can).")


class DatasetSummary(Body):
    """A dataset version without its items (read those from the items endpoint, a page at a time)."""

    dataset_id: str
    version: str
    content_hash: str
    state: datasets.State
    item_count: int = Field(description="Items you can read. Held-out items are not counted here.")
    held_out_count: int = Field(description="Held-out items exist but are never returned by any endpoint.")

    @classmethod
    def of(cls, v: datasets.DatasetView) -> "DatasetSummary":
        return cls(
            dataset_id=v.dataset_id, version=v.version, content_hash=v.content_hash, state=v.state,
            item_count=len(v.items), held_out_count=v.held_out_count,
        )  # fmt: skip


class MoveDataset(Body):
    to: datasets.State
    note: str = Field(default="", max_length=2000)
