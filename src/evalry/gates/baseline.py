"""Baselines: a run approved as the comparison point for regression gates (plan §6, §8)."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from evalry.gates.hard import Environment
from evalry.schemas import DatasetRef, OmitsWhenEmpty


class Baseline(OmitsWhenEmpty, BaseModel):
    """An approved, immutable pointer to one stored run, with who approved it, when, and in which environment.

    A regression gate names a baseline by id and never "the latest run". The baseline is valid for its own suite version only,
    and only in the environment it was approved in (a staging baseline cannot gate production).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    baseline_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    suite_version: str = Field(min_length=1)
    dataset: DatasetRef | None = Field(
        default=None, description="The approved dataset the run declared, if any."
    )
    environment: Environment
    approved_by: str = Field(min_length=1)
    approved_at: datetime
    note: str = Field(default="", max_length=2_000)


class Retirement(BaseModel):
    """The end of a baseline's use: who retired it, when and why. Immutable like the baseline it points at, which it never edits.

    A retired baseline can no longer back a regression gate. Decisions already made against it stay as signed; they are not
    undone. There is no un-retiring: approve a new baseline from a recent run instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    baseline_id: str = Field(min_length=1)
    retired_by: str = Field(min_length=1)
    retired_at: datetime
    reason: str = Field(min_length=1, max_length=2_000)
