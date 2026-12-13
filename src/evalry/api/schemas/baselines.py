"""Baselines."""

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.gates.baseline import Baseline


class BaselineRequest(Body):
    run_id: str = Field(
        min_length=1, description="A run the platform graded itself; an uploaded run cannot be a baseline."
    )
    note: str = Field(default="", max_length=2_000, description="Why this run is the comparison point.")


class BaselinePage(Body):
    items: list[Baseline]
    next_cursor: str | None = Field(default=None, description=NEXT)
