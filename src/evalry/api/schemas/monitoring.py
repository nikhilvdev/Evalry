"""Production signals and eval incidents."""

from typing import Literal

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.evalops import monitoring


class SignalBatch(Body):
    signals: list[monitoring.Signal] = Field(min_length=1, max_length=1000)


class IncidentRequest(Body):
    task_id: str = Field(min_length=1)
    kind: Literal["offline_pass_production_fail", "offline_fail_production_pass", "other"] = "other"
    note: str = Field(min_length=1, max_length=10_000)


class IncidentView(Body):
    incident: monitoring.Incident
    closure: monitoring.Closure | None
    state: Literal["open", "closed"]


class IncidentPage(Body):
    items: list[IncidentView]
    next_cursor: str | None = Field(default=None, description=NEXT)
