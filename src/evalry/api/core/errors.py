"""Every error the API can return, in one place and in one shape: ``{"error": "...", "problems": [...]}``.

A client needs one parser (see ``evalry.api.contract``). No response ever contains a value the caller submitted, a token or a
connection string: a rejected item can hold the very secret it was rejected for.
"""

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from evalry.access import AccessError, Conflict, NotFound, PermissionDenied, QuotaExceeded
from evalry.api.core.auth import AuthError
from evalry.log import get_logger

log = get_logger("api")


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AuthError)
    async def _auth(request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=401, headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(psycopg.OperationalError)
    @app.exception_handler(PoolTimeout)
    async def _db_down(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "database unavailable", error=type(exc).__name__
        )  # the message can hold the DSN; log the type only
        return JSONResponse(
            {"error": "The database is unavailable. Try again shortly."},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(AccessError)
    async def _access(request: Request, exc: AccessError) -> JSONResponse:
        code = {NotFound: 404, PermissionDenied: 403, Conflict: 409, QuotaExceeded: 429}.get(type(exc), 400)
        return JSONResponse({"error": str(exc)}, status_code=code)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Field and message only, never the submitted value.
        problems = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()]
        return JSONResponse(
            {
                "error": "The request is not valid. Fix the problems listed and send it again.",
                "problems": problems,
            },
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        known = {
            404: "No such endpoint. Check the URL and that it starts with /v1.",
            405: "That method is not allowed on this endpoint.",
        }
        return JSONResponse(
            {"error": known.get(exc.status_code, str(exc.detail))},
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "unhandled error", error=type(exc).__name__
        )  # the type only: a message can hold request content
        return JSONResponse(
            {
                "error": "Something went wrong on the server. Try again; if it keeps happening, report it to the "
                "operator with the time of the request."
            },
            status_code=500,
        )
