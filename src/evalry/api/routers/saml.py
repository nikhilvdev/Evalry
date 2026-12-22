"""SAML browser sign-in routes. Public by nature (the caller has no token yet) and outside the versioned JSON contract. When
SAML is not configured they answer 404, as if they did not exist."""

from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from evalry.api.core.auth import AuthError
from evalry.api.core.deps import get_context
from evalry.api.core.saml import MAX_RESPONSE_BYTES, SamlError, SamlService
from evalry.log import get_logger

log = get_logger("saml")
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

router = APIRouter(prefix="/saml", include_in_schema=False)


def _service(request: Request) -> SamlService:
    service = get_context(request).saml
    if service is None:
        raise HTTPException(status_code=404, detail="SAML sign-in is not enabled on this server.")
    return service


@router.get("/login")
def login(request: Request) -> RedirectResponse:
    """Send the browser to the identity provider."""
    return RedirectResponse(_service(request).login_url(), status_code=302, headers=_NO_STORE)


@router.get("/metadata")
def metadata(request: Request) -> Response:
    """Service-provider metadata for the identity provider's administrator."""
    return Response(_service(request).metadata(), media_type="application/samlmetadata+xml")


@router.post("/acs")
async def acs(request: Request) -> JSONResponse:
    """Assertion consumer: validate the identity provider's response and return a short-lived bearer token."""
    service = _service(request)
    body = b""
    async for chunk in request.stream():  # stop reading at the cap instead of buffering whatever is sent
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES * 3:
            raise AuthError("SAML sign-in failed. Start again at /saml/login.")
    form = parse_qs(body.decode("utf-8", errors="replace"))
    try:
        issued = service.consume((form.get("SAMLResponse") or [""])[0], (form.get("RelayState") or [""])[0])
    except SamlError as e:
        # the reason is ours (never assertion contents); G010 is LogQuill's method name
        log.warn("saml sign-in refused", reason=str(e))  # noqa: G010
        raise AuthError(
            "SAML sign-in failed. Start again at /saml/login; if it keeps failing, ask your administrator."
        ) from e
    return JSONResponse(
        {"access_token": issued.access_token, "token_type": "Bearer", "expires_in": issued.expires_in},
        headers=_NO_STORE,
    )
