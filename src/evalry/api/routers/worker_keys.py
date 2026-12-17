"""Worker keys: the public keys of the workers a tenant trusts to vouch for held-out results."""

from fastapi import APIRouter, Response

from evalry.access import NotFound
from evalry.api.core.deps import Scope
from evalry.api.core.paging import DEFAULT_LIMIT, Cursor, Limit, page_by_offset
from evalry.api.core.params import WorkerId
from evalry.api.core.responses import IDEMPOTENT, created
from evalry.api.schemas.worker_keys import (
    RevokeWorkerKeyRequest,
    WorkerKeyPage,
    WorkerKeyRequest,
    WorkerKeyView,
)

router = APIRouter(prefix="/v1/worker-keys")


@router.put("/{worker_id}", status_code=201, responses=IDEMPOTENT)
def register_worker_key(
    worker_id: WorkerId, body: WorkerKeyRequest, scope: Scope, response: Response
) -> WorkerKeyView:
    """Register a worker's public key (tenant admin). From then on a held-out result counts for this tenant's gates only if a
    registered, unrevoked worker signed it, and a gate that requires held-out tasks can run in production. A worker id is
    used once: the same key again is a safe retry, and a different key under a used id is a conflict (rotate with a new id)."""
    key, is_new = scope.register_worker_key(worker_id, body.public_key, note=body.note)
    created(response, is_new, f"/v1/worker-keys/{worker_id}")
    return WorkerKeyView(**key.model_dump())


@router.put("/{worker_id}/revocation", status_code=201, responses=IDEMPOTENT)
def revoke_worker_key(
    worker_id: WorkerId, body: RevokeWorkerKeyRequest, scope: Scope, response: Response
) -> WorkerKeyView:
    """Revoke a worker key (tenant admin): results it signed stop counting at the next gate decision. This cannot be undone;
    register a new key under a new worker id instead. The same request again is a safe retry; a different reason is a conflict."""
    revocation, is_new = scope.revoke_worker_key(worker_id, body.reason)
    created(response, is_new, f"/v1/worker-keys/{worker_id}")
    keys, _ = scope.list_worker_keys()
    key = next(k for k in keys if k.worker_id == worker_id)
    return WorkerKeyView(**key.model_dump(), revocation=revocation)


@router.get("")
def list_worker_keys(scope: Scope, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None) -> WorkerKeyPage:
    """Every key the tenant registered, revoked ones included (tenant admin)."""
    keys, revoked = scope.list_worker_keys()
    items, nxt = page_by_offset(keys, limit, cursor)
    return WorkerKeyPage(
        items=[WorkerKeyView(**k.model_dump(), revocation=revoked.get(k.worker_id)) for k in items],
        next_cursor=nxt,
    )


@router.get("/{worker_id}")
def get_worker_key(worker_id: WorkerId, scope: Scope) -> WorkerKeyView:
    keys, revoked = scope.list_worker_keys()
    key = next((k for k in keys if k.worker_id == worker_id), None)
    if key is None:
        raise NotFound(f"Worker key {worker_id!r} was not found in your tenant.")
    return WorkerKeyView(**key.model_dump(), revocation=revoked.get(worker_id))
