"""Baselines."""

from typing import ClassVar, Self

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.gates.baseline import Baseline, Retirement


class BaselineRequest(Body):
    run_id: str = Field(
        min_length=1, description="A run the platform graded itself; an uploaded run cannot be a baseline."
    )
    note: str = Field(default="", max_length=2_000, description="Why this run is the comparison point.")


class RetireRequest(Body):
    reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="Why it stops being the comparison point; recorded with who and when.",
    )


class BaselineView(Baseline):
    """A baseline as the API shows it: the approval, and the retirement once there is one (absent while it is in use)."""

    OMIT_WHEN_EMPTY: ClassVar[tuple[str, ...]] = ("dataset", "retirement")

    retirement: Retirement | None = Field(
        default=None,
        description="Set once a baseline is retired; a retired baseline can no longer back a regression gate.",
    )

    @classmethod
    def of(cls, baseline: Baseline, retirement: Retirement | None = None) -> Self:
        return cls(**{name: getattr(baseline, name) for name in Baseline.model_fields}, retirement=retirement)


class BaselinePage(Body):
    items: list[BaselineView]
    next_cursor: str | None = Field(default=None, description=NEXT)
