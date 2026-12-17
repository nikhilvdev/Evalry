"""Recording a gate decision."""

from evalry.access import ScopedStore
from evalry.access.service import gate_regression, gate_run
from evalry.api.core.deps import AppContext
from evalry.api.schemas.gates import GateRequest, RegressionGateRequest
from evalry.gates.hard import GateDecision


def record_gate_decision(
    scope: ScopedStore, ctx: AppContext, project_id: str, run_id: str, body: GateRequest
) -> GateDecision:
    """Gate a stored run. The environment and the signing key come from server configuration, never from the request; the
    exceptions an approver granted when resolving a dispute are added to those in the request."""
    granted = (
        scope.dispute_exceptions(project_id, body.dispute_decision_id, run_id)
        if body.dispute_decision_id
        else []
    )
    return gate_run(
        scope, project_id, run_id, body.rule, environment=ctx.environment, key=ctx.gate_key, audit=ctx.audit,
        exceptions=[*body.exceptions, *granted], worker_keys=ctx.worker_keys,
    )  # fmt: skip


def record_regression_decision(
    scope: ScopedStore, ctx: AppContext, project_id: str, run_id: str, body: RegressionGateRequest
) -> GateDecision:
    """Gate a stored run against an approved baseline. The environment and the signing key come from server configuration."""
    return gate_regression(
        scope, project_id, run_id, body.rule, environment=ctx.environment, key=ctx.gate_key, audit=ctx.audit
    )
