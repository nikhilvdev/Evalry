"""SAML 2.0 sign-in (plan §2): Evalry as a service provider (SP-initiated, HTTP-Redirect request, HTTP-POST response).

After a valid assertion, Evalry mints a short-lived bearer token that the normal token verifier accepts, so nothing else in the
API changes. Every rule below closes a known SAML attack:

* Only XML that the identity provider's pinned certificate signed is read (``signed_xml``), never the document around it, so
  a signed assertion wrapped inside forged content cannot smuggle a different identity (XML signature wrapping).
* Documents with a DTD are refused before parsing, and the parser resolves no entities and opens no network (XXE).
* SHA-1 signatures are not accepted (signxml refuses them), and the signing certificate is pinned, not taken from the message.
* The response must answer a request this server started (``InResponseTo`` in a signed, expiring state), and each request and
  assertion id works once, so an unsolicited, stolen or replayed response is refused.
* Issuer, audience, recipient, validity window and an authentication statement are all checked.

Failures give the client one generic message; the reason goes to the log, never the assertion's contents.

shortcut: with a PostgreSQL database the one-time ids are shared by every API instance (``PostgresReplayCache``); in dev
they live in this process. Encrypted assertions, signed
AuthnRequests, single logout and IdP-initiated sign-in are not supported.
"""

import base64
import hashlib
import hmac
import json
import re
import threading
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import quoteattr

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from lxml import etree  # type: ignore[import-untyped]
from signxml.exceptions import SignXMLException
from signxml.verifier import XMLVerifier

from evalry.audit.chain import AuditLog
from evalry.log import get_logger

log = get_logger("saml")

NS = {
    "samlp": "urn:oasis:names:tc:SAML:2.0:protocol",
    "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
}
MAX_RESPONSE_BYTES = 256 * 1024
_TENANT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_REQUEST_ID = re.compile(r"_[0-9a-f]{32}")
_STATE_TTL_S = 600
_PARSER = etree.XMLParser(
    resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False, huge_tree=False
)


class SamlError(Exception):
    """The response cannot be trusted. ``reason`` is for the log; it is never shown to the client."""


def _require_url(url: str, name: str) -> str:
    parts = urlsplit(url)
    loopback = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError(f"{name} must be an https:// URL (http is allowed only for localhost), got {url!r}.")
    return url


@dataclass(frozen=True)
class SamlConfig:
    idp_entity_id: str
    idp_sso_url: str
    idp_certs: tuple[x509.Certificate, ...]
    sp_entity_id: str
    acs_url: str
    token_issuer: str
    token_audience: str
    tenant: str | None = None
    tenant_attribute: str | None = None
    tenant_claim: str = "tenant_id"
    token_ttl_s: int = 900
    skew_s: int = 60

    def __post_init__(self) -> None:
        _require_url(self.idp_sso_url, "The identity provider's sign-on URL")
        _require_url(self.acs_url, "The assertion consumer URL")
        if bool(self.tenant) == bool(self.tenant_attribute):
            raise ValueError(
                "Set exactly one of tenant (every user belongs to it) or tenant_attribute (the SAML attribute that names it)."
            )
        if self.tenant and not _TENANT.fullmatch(self.tenant):
            raise ValueError(
                "The tenant id must use lowercase letters, digits and hyphens, up to 63 characters."
            )
        if not self.idp_certs:
            raise ValueError("At least one identity provider signing certificate is required.")
        if not 60 <= self.token_ttl_s <= 3600:
            raise ValueError("The sign-in token lifetime must be between 60 and 3600 seconds.")
        now = datetime.now(UTC)
        if all(c.not_valid_after_utc < now for c in self.idp_certs):
            raise ValueError(
                "Every identity provider certificate has expired. Ask the identity provider's admin for the current one."
            )


def load_certs(pem: bytes) -> tuple[x509.Certificate, ...]:
    """Every certificate in a PEM file; more than one lets an identity provider roll its signing key without downtime."""
    return tuple(x509.load_pem_x509_certificates(pem))


@dataclass(frozen=True)
class IssuedToken:
    access_token: str
    expires_in: int
    subject: str
    tenant_id: str


class ReplayCache(Protocol):
    def claim(self, keys: dict[str, float], now: float) -> bool:
        """Remember every id until its time (epoch seconds), or none and False if any was already used."""
        ...


@dataclass
class MemoryReplayCache:
    """One-time ids kept in this process: right for one instance and for tests; use ``PostgresReplayCache`` for several."""

    ids: dict[str, float] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def claim(self, keys: dict[str, float], now: float) -> bool:
        with self.lock:
            for k in [k for k, exp in self.ids.items() if exp < now]:
                del self.ids[k]
            if any(k in self.ids for k in keys):
                return False
            self.ids.update(keys)
            return True


class SamlService:
    def __init__(
        self, config: SamlConfig, signing_key: Any, *, audit: AuditLog | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC), replay: ReplayCache | None = None,
    ) -> None:  # fmt: skip
        if isinstance(signing_key, ec.EllipticCurvePrivateKey):
            self._alg = "ES256"
        elif isinstance(signing_key, rsa.RSAPrivateKey):
            self._alg = "RS256"
        else:
            raise TypeError("The token signing key must be an EC (P-256) or RSA private key.")
        self.config, self._key, self._audit, self._clock = config, signing_key, audit, clock
        self._state_key = hashlib.sha256(
            b"evalry-saml-state" + signing_key.private_bytes(
                serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        ).digest()  # fmt: skip
        self._seen = replay or MemoryReplayCache()

    @property
    def public_key(self) -> Any:
        """What the token verifier uses to accept tokens this service mints."""
        return self._key.public_key()

    # -- request ---------------------------------------------------------------------------------------------------------

    def login_url(self) -> str:
        """Where to send the browser: the identity provider with a new AuthnRequest."""
        cfg, now = self.config, self._clock()
        request_id = "_" + uuid.uuid4().hex
        xml = (
            f'<samlp:AuthnRequest xmlns:samlp="{NS["samlp"]}" xmlns:saml="{NS["saml"]}" ID="{request_id}" Version="2.0" '
            f'IssueInstant="{now.strftime("%Y-%m-%dT%H:%M:%SZ")}" Destination={quoteattr(cfg.idp_sso_url)} '
            f'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
            f"AssertionConsumerServiceURL={quoteattr(cfg.acs_url)}>"
            f"<saml:Issuer>{_text(cfg.sp_entity_id)}</saml:Issuer></samlp:AuthnRequest>"
        )
        deflate = zlib.compressobj(wbits=-15)
        payload = base64.b64encode(deflate.compress(xml.encode()) + deflate.flush()).decode()
        query = urlencode({"SAMLRequest": payload, "RelayState": self._state(request_id, now)})
        return cfg.idp_sso_url + ("&" if "?" in cfg.idp_sso_url else "?") + query

    def metadata(self) -> str:
        """SP metadata to give the identity provider's administrator."""
        cfg = self.config
        return (
            f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID={quoteattr(cfg.sp_entity_id)}>'
            '<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" '
            'protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
            f'Location={quoteattr(cfg.acs_url)} index="0" isDefault="true"/>'
            "</md:SPSSODescriptor></md:EntityDescriptor>"
        )

    def _state(self, request_id: str, now: datetime) -> str:
        body = base64.urlsafe_b64encode(
            json.dumps({"r": request_id, "e": int(now.timestamp()) + _STATE_TTL_S}).encode()
        ).decode()
        return f"{body}.{hmac.new(self._state_key, body.encode(), hashlib.sha256).hexdigest()}"

    def _request_id(self, state: str, now: datetime) -> tuple[str, float]:
        body, _, mac = state.partition(".")
        if not hmac.compare_digest(mac, hmac.new(self._state_key, body.encode(), hashlib.sha256).hexdigest()):
            raise SamlError("the relay state was not issued by this server (unsolicited or forged response)")
        try:
            data = json.loads(base64.urlsafe_b64decode(body))
            request_id, expires = str(data["r"]), float(data["e"])
        except (ValueError, KeyError, TypeError) as e:
            raise SamlError("the relay state is malformed") from e
        if expires < now.timestamp() or not _REQUEST_ID.fullmatch(request_id):
            raise SamlError("the sign-in request expired or is malformed")
        return request_id, expires

    # -- response --------------------------------------------------------------------------------------------------------

    def consume(self, saml_response: str, relay_state: str) -> IssuedToken:
        """Validate a posted SAML response and mint a token. Raises ``SamlError`` (log the reason, show nothing of it)."""
        now = self._clock()
        request_id, state_expires = self._request_id(relay_state, now)
        assertion = self._signed_assertion(self._parse(saml_response))
        cfg = self.config
        if _one(assertion, "saml:Issuer") != cfg.idp_entity_id:
            raise SamlError("the assertion was issued by a different identity provider")
        subject = _one(assertion, "saml:Subject/saml:NameID")
        if not subject or len(subject) > 256:
            raise SamlError("the assertion has no usable NameID")
        self._check_confirmation(assertion, request_id, now)
        self._check_conditions(assertion, now)
        if not assertion.xpath("saml:AuthnStatement", namespaces=NS):
            raise SamlError("the assertion has no authentication statement")
        tenant = cfg.tenant or self._tenant_attribute(assertion)
        if not _TENANT.fullmatch(tenant):
            raise SamlError("the tenant is missing or not a valid tenant id")
        assertion_id, ts = assertion.get("ID") or "", now.timestamp()
        if not assertion_id:
            raise SamlError("the assertion has no ID")
        # claim only after everything else passed, so a bad response cannot burn a legitimate request
        if not self._seen.claim(
            {"req:" + request_id: state_expires, "asr:" + assertion_id: ts + cfg.token_ttl_s + _STATE_TTL_S},
            ts,
        ):
            raise SamlError("this response was already used (replay)")
        token = jwt.encode(
            {
                "iss": cfg.token_issuer, "aud": cfg.token_audience, "sub": subject, cfg.tenant_claim: tenant,
                "iat": int(ts), "exp": int(ts) + cfg.token_ttl_s, "jti": uuid.uuid4().hex, "amr": ["saml"],
            },
            self._key, algorithm=self._alg,
        )  # fmt: skip
        log.info("saml sign-in", tenant_id=tenant)  # never the subject: it is usually an email address
        if self._audit is not None:
            self._audit.append(
                subject,
                "auth.signed_in",
                subject,
                source="saml",
                tenant_id=tenant,
                details={"method": "saml"},
            )
        return IssuedToken(token, cfg.token_ttl_s, subject, tenant)

    def _parse(self, saml_response: str) -> Any:
        if len(saml_response) > MAX_RESPONSE_BYTES * 2:
            raise SamlError("the response is too large")
        try:
            raw = base64.b64decode(saml_response, validate=True)
        except ValueError as e:
            raise SamlError("the response is not valid base64") from e
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SamlError("the response is too large")
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise SamlError("the response contains a DTD or entity declaration")
        try:
            root = etree.fromstring(raw, _PARSER)
        except etree.XMLSyntaxError as e:
            raise SamlError("the response is not well-formed XML") from e
        if root.tag != f"{{{NS['samlp']}}}Response":
            raise SamlError("the document is not a SAML Response")
        return root

    def _signed_assertion(self, root: Any) -> Any:
        """The assertion the identity provider signed (directly, or inside a signed Response), and nothing else."""
        signed = None
        for cert in self.config.idp_certs:
            try:
                result = XMLVerifier().verify(etree.tostring(root), x509_cert=cert, id_attribute="ID")
                if isinstance(result, list):
                    raise SamlError("the response carries several signatures; expected one")
                signed = result.signed_xml
                break
            except SignXMLException:
                continue
        if signed is None:
            raise SamlError("no signature from a pinned identity provider certificate verified")
        if signed.tag == f"{{{NS['saml']}}}Assertion":
            return signed
        found = (
            signed.xpath("saml:Assertion", namespaces=NS)
            if signed.tag == f"{{{NS['samlp']}}}Response"
            else []
        )
        if len(found) != 1:
            raise SamlError("the signed part does not contain exactly one assertion")
        status = signed.xpath("samlp:Status/samlp:StatusCode/@Value", namespaces=NS)
        if status != ["urn:oasis:names:tc:SAML:2.0:status:Success"]:
            raise SamlError("the response status is not Success")
        return found[0]

    def _check_confirmation(self, assertion: Any, request_id: str, now: datetime) -> None:
        for conf in assertion.xpath("saml:Subject/saml:SubjectConfirmation", namespaces=NS):
            data = conf.find("saml:SubjectConfirmationData", NS)
            if (
                conf.get("Method") == "urn:oasis:names:tc:SAML:2.0:cm:bearer" and data is not None
                and data.get("Recipient") == self.config.acs_url and data.get("InResponseTo") == request_id
                and _before(data.get("NotOnOrAfter"), now, self.config.skew_s, required=True)
            ):  # fmt: skip
                return
        raise SamlError("no bearer confirmation matches this server's ACS URL, request and time")

    def _check_conditions(self, assertion: Any, now: datetime) -> None:
        cond = assertion.find("saml:Conditions", NS)
        if cond is None:
            raise SamlError("the assertion has no conditions")
        if not _before(cond.get("NotOnOrAfter"), now, self.config.skew_s, required=True):
            raise SamlError("the assertion has expired")
        if (nb := cond.get("NotBefore")) and _parse_time(nb) > now + timedelta(seconds=self.config.skew_s):
            raise SamlError("the assertion is not valid yet")
        restrictions = cond.findall("saml:AudienceRestriction", NS)
        if not restrictions or any(
            self.config.sp_entity_id not in [a.text for a in r.findall("saml:Audience", NS)]
            for r in restrictions
        ):
            raise SamlError("the assertion is not addressed to this service provider")

    def _tenant_attribute(self, assertion: Any) -> str:
        values = assertion.xpath(
            "saml:AttributeStatement/saml:Attribute[@Name=$n]/saml:AttributeValue/text()",
            namespaces=NS, n=self.config.tenant_attribute,
        )  # fmt: skip
        if len(values) != 1:
            raise SamlError(
                f"the assertion must carry exactly one {self.config.tenant_attribute!r} attribute value"
            )
        return str(values[0]).strip()


def _text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _one(node: Any, path: str) -> str:
    found = node.xpath(f"{path}/text()", namespaces=NS)
    return str(found[0]).strip() if len(found) == 1 else ""


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise SamlError("a timestamp in the assertion is malformed") from e
    if parsed.tzinfo is None:
        raise SamlError("a timestamp in the assertion has no time zone")
    return parsed


def _before(value: str | None, now: datetime, skew_s: int, *, required: bool) -> bool:
    """Is ``now`` still before ``value`` (with skew)? A missing required time is a failure, never a pass."""
    if not value:
        return not required
    return now - timedelta(seconds=skew_s) < _parse_time(value)
