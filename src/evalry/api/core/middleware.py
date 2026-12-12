"""Request context: a request id on every response, a body size limit, and one request log line without tokens or raw ids.

shortcut: the body limit only checks Content-Length, so chunked uploads bypass it; put a proxy limit in front in deployment.
"""

import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from logquill import bind_context

from evalry.access import Principal
from evalry.log import get_logger

log = get_logger("api")
MAX_BODY = 5 * 1024 * 1024


def install_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid.uuid4().hex
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": f"Request body is over {MAX_BODY} bytes."}, status_code=413)
        start = time.perf_counter()
        with bind_context(request_id=request_id):
            response = await call_next(request)
            principal: Principal | None = getattr(request.state, "principal", None)
            route = request.scope.get("route")
            log.info(
                "request",
                method=request.method,
                route=getattr(route, "path", "unmatched"),  # the template, never the raw path with ids
                status=response.status_code,
                duration_ms=round((time.perf_counter() - start) * 1000, 1),
                tenant_id=principal.tenant_id if principal else None,
                actor=principal.subject if principal else None,
            )
        response.headers["X-Request-ID"] = request_id
        return response
