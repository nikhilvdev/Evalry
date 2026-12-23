"""Retention and legal hold."""

from pydantic import Field

from evalry.api.schemas.common import Body
from evalry.retention import RetentionSetting


class RetentionRequest(Body):
    code_days: int | None = Field(
        default=None,
        ge=1,
        description="Days a run's stored code is kept after the run started. Omit to keep it forever.",
    )
    hold: bool = Field(
        default=False, description="Legal hold: nothing is purged while it is on. Send false to release it."
    )
    reason: str = Field(
        default="", max_length=2_000, description="Required with a hold: the case or request it protects."
    )


class RetentionView(Body):
    policy: RetentionSetting | None = Field(
        description="The policy in force; null if none was ever set (everything is kept)."
    )


class PurgeView(Body):
    removed: int = Field(
        description="How many stored code objects were deleted. Run records and scores are never deleted."
    )


class DeletionRequest(Body):
    reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="The request, ticket or case this answers; recorded in the audit log.",
    )


class ProjectDeletionView(Body):
    runs: int = Field(
        description="Runs whose stored code was deleted by this request (runs already deleted are not counted)."
    )
    objects: int = Field(description="Stored code objects removed. Run records and scores are never deleted.")
