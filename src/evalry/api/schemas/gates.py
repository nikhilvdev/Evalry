"""Gate decisions and disputes."""

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.evalops import disputes
from evalry.gates.hard import GateException, HardGateRule
from evalry.gates.regression import RegressionGateRule


class GateRequest(Body):
    rule: HardGateRule
    exceptions: list[GateException] = Field(
        default=[]
    )  # pydantic copies it; default= keeps `default: []` in the spec
    dispute_decision_id: str | None = Field(
        default=None,
        description="Apply the exceptions an approver granted when resolving the dispute on this decision.",
    )


class RegressionGateRequest(Body):
    rule: RegressionGateRule


class DisputeRequest(Body):
    reason: str = Field(min_length=1, max_length=10_000)
    task_ids: list[str] = Field(min_length=1)


class DisputePage(Body):
    items: list[disputes.DisputeView]
    next_cursor: str | None = Field(default=None, description=NEXT)
