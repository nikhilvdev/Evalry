"""What a handler is given: the app's collaborators, and the caller's identity bound to the store.

Routers never build these themselves. ``create_app`` puts one ``AppContext`` on the application and the two dependencies
below hand it out, so the same routers work with the in-process queue in tests and the PostgreSQL queue in production.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request

from evalry.access import ScopedStore, Store
from evalry.api.core.auth import AuthError, TokenVerifier
from evalry.audit.chain import AuditLog
from evalry.gates.attestation import WorkerKeys
from evalry.gates.hard import Environment
from evalry.log import get_logger
from evalry.scheduler.jobs import JobStore

log = get_logger("api")


@dataclass(frozen=True)
class AppContext:
    """Server configuration and collaborators. The environment and the signing key are never request fields."""

    store: Store
    audit: AuditLog
    verifier: TokenVerifier
    environment: Environment
    gate_key: bytes | None
    queue_for: Callable[[str], JobStore]  # the job queue bound to a tenant
    worker_keys: WorkerKeys | None = None  # public keys of the workers allowed to attest held-out results


def get_context(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


def get_scope(request: Request, authorization: Annotated[str | None, Header()] = None) -> ScopedStore:
    """Verify the bearer token and bind the store to that caller: every read and write goes through their tenant and role."""
    ctx = get_context(request)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthError("The access token is missing, invalid or expired. Sign in again.")
    try:
        principal = ctx.verifier.verify(token.strip())
    except AuthError:
        log.warn("token rejected")  # noqa: G010 (LogQuill API); the token itself is never logged
        raise
    request.state.principal = principal  # for the request log
    return ctx.store.view(principal)


Ctx = Annotated[AppContext, Depends(get_context)]
Scope = Annotated[ScopedStore, Depends(get_scope)]
