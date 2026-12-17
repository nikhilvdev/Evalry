"""Audit: a tenant admin exports the tenant's hash-chained log as evidence for an auditor."""

from fastapi import APIRouter

from evalry.api.core.deps import Ctx, Scope
from evalry.audit.export import AuditExport

router = APIRouter(prefix="/v1/audit")


@router.get("/export")
def export_audit(scope: Scope, ctx: Ctx) -> AuditExport:
    """The tenant's whole audit chain from its first event (tenant admin), signed with the server's key when it has one.
    Check it offline with `evalry audit-verify`; keep the `head` somewhere the database's writers cannot reach to catch events
    cut off the end later. The export itself is recorded in the chain, so the next export shows who took this one."""
    return scope.export_audit(key=ctx.gate_key)
