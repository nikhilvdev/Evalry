"""Retention and legal hold (plan §8): how long a project keeps the raw code of its runs, and the hold that freezes it.

Only raw content is ever purged. Run records, scores, gate decisions and audit events stay, so aggregates and approvals
outlive the code they were computed from. Each change to the policy is a new immutable ``RetentionSetting``; the highest
version is the policy in force, and the list is its own history.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field, model_validator

from evalry.schemas import RunRecord


class RetentionSetting(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=1)
    code_days: int | None = Field(
        default=None, ge=1, description="Days a run's code is kept after the run started. None: keep forever."
    )
    hold: bool = Field(default=False, description="Legal hold: nothing is purged while it is on.")
    reason: str = Field(default="", max_length=2_000)
    set_by: str = Field(min_length=1)
    set_at: datetime

    @model_validator(mode="after")
    def _hold_needs_a_reason(self) -> "RetentionSetting":
        if self.hold and not self.reason.strip():
            raise ValueError("a legal hold needs a reason (for example the case or request it protects).")
        return self


def current(settings: list[RetentionSetting]) -> RetentionSetting | None:
    return max(settings, key=lambda s: s.version, default=None)


def expired(setting: RetentionSetting | None, started_at: datetime, now: datetime) -> bool:
    """Is a run's code past the window? Never under a hold or without a window."""
    if setting is None or setting.hold or setting.code_days is None:
        return False
    return started_at < now - timedelta(days=setting.code_days)


def purgeable_digests(setting: RetentionSetting | None, runs: Iterable[RunRecord], now: datetime) -> set[str]:
    """Code digests no kept run still needs. Objects are content-addressed, so identical code shared with a newer run stays."""
    drop: set[str] = set()
    keep: set[str] = set()
    for run in runs:
        target = drop if expired(setting, run.started_at, now) else keep
        target.update(r.code_digest for r in run.results if r.code_digest)
    return drop - keep


class ContentDeletion(BaseModel):
    """A run's stored code was deleted on request. Immutable proof it was deliberate, so a read or a restore check never mistakes
    it for lost data. The run record, its scores and the audit log stay."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1)
    requested_by: str = Field(min_length=1)
    requested_at: datetime
    reason: str = Field(
        min_length=1, max_length=2_000, description="Why: the request, ticket or case it answers."
    )
    objects: int = Field(ge=0, description="How many stored code objects this deletion removed.")


class DatasetErasure(BaseModel):
    """A dataset version's content was erased on request: its items, its held-out items and the task copies in every suite built
    from it. Immutable proof it was deliberate. The version's id and content hash stay, so a past run, baseline or gate decision
    that pinned it still says exactly what it measured, but nothing new can run on it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    version: str
    content_hash: str
    requested_by: str
    requested_at: datetime
    reason: str = Field(min_length=1, max_length=2000)
    items: int = Field(ge=0, description="Items erased, held-out ones included.")
    suites: list[str] = Field(
        default_factory=list, description="Suite versions whose task content was erased with it."
    )
