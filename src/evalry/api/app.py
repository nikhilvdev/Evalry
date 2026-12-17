"""FastAPI application factory: wiring only. State and configuration are injected so tests, dev and production share one code path.

Where things live: routes (the controllers) in ``evalry.api.routers``, request and response models in ``evalry.api.schemas``,
orchestration that is more than one store call in ``evalry.api.services``, the caller's identity and the app's collaborators in
``evalry.api.core.deps``, every error in ``evalry.api.core.errors``, request logging in ``evalry.api.core.middleware``, and the OpenAPI
document's wording in ``evalry.api.contract``. Roles and tenant scoping are not here: they live in ``evalry.access``.

Environment and the gate signing key are server configuration, never request fields: a caller cannot ask for a "production"
decision or supply their own key.
"""

from collections.abc import Callable

from fastapi import FastAPI

from evalry.access import Store
from evalry.api import contract
from evalry.api.core.auth import TokenVerifier
from evalry.api.core.deps import AppContext
from evalry.api.core.errors import install_error_handlers
from evalry.api.core.middleware import install_middleware
from evalry.api.routers import ROUTERS
from evalry.audit.chain import AuditLog
from evalry.gates.attestation import WorkerKeys
from evalry.gates.hard import Environment
from evalry.scheduler.jobs import JobQueue, JobStore


def create_app(
    *,
    store: Store,
    audit: AuditLog,
    verifier: TokenVerifier,
    environment: Environment,
    gate_key: bytes | None,
    queue_for: Callable[[str], JobStore] | None = None,
    worker_keys: WorkerKeys | None = None,
) -> FastAPI:
    """``queue_for(tenant_id)`` returns the job queue bound to that tenant. Default: one in-process queue, so a worker must
    share this process (tests); a real deployment passes the PostgreSQL queue and runs ``evalry worker`` separately."""
    if queue_for is None:
        local = JobQueue()
        queue_for = lambda tenant: local
    if environment == "production" and not gate_key:
        raise ValueError("A production API must have a gate signing key. Set EVALRY_GATE_KEY.")
    app = FastAPI(
        title="Evalry",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        generate_unique_id_function=contract.operation_name,
    )
    app.state.ctx = AppContext(
        store=store,
        audit=audit,
        verifier=verifier,
        environment=environment,
        gate_key=gate_key,
        queue_for=queue_for,
        worker_keys=worker_keys,
    )
    install_middleware(app)
    install_error_handlers(app)
    for router in ROUTERS:
        app.include_router(router)
    contract.install(app)  # tags, summaries, authentication and error responses in the OpenAPI document
    return app
