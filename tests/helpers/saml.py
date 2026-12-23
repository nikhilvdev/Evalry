"""A fake SAML identity provider for tests: builds and signs responses, with a knob for every defect a test needs."""

import base64
import datetime as dt
import urllib.parse
import zlib
from dataclasses import dataclass
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree  # type: ignore[import-untyped]
from signxml import methods
from signxml.signer import XMLSigner

ACS = "https://evalry.example.com/saml/acs"
SP = "https://evalry.example.com/saml/metadata"
IDP = "https://idp.example.com/entity"
SSO = "https://idp.example.com/sso"
NOW = dt.datetime.now(dt.UTC).replace(
    microsecond=0
)  # real time: minted tokens are checked by a verifier that uses it
SAMLP, SAML = "urn:oasis:names:tc:SAML:2.0:protocol", "urn:oasis:names:tc:SAML:2.0:assertion"


def fmt(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Idp:
    key: Any
    cert: x509.Certificate

    @property
    def cert_pem(self) -> bytes:
        return self.cert.public_bytes(serialization.Encoding.PEM)

    @property
    def key_pem(self) -> bytes:
        return bytes(
            self.key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )


def make_idp() -> Idp:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-idp")])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(NOW - dt.timedelta(days=30)).not_valid_after(NOW + dt.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )  # fmt: skip
    return Idp(key, cert)


def request_id_from(login_url: str) -> str:
    """The AuthnRequest ID inside the redirect the service sent, decoded the way an identity provider would."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)
    xml = zlib.decompress(base64.b64decode(query["SAMLRequest"][0]), -15)
    return str(etree.fromstring(xml).get("ID"))


def relay_state_from(login_url: str) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)["RelayState"][0]


def build_response(
    idp: Idp, request_id: str, *, subject: str = "alice@example.com", sign: str = "assertion", status: str = "Success",
    issuer: str = IDP, audience: str = SP, recipient: str = ACS, in_response_to: str | None = None, not_before: int = -5,
    not_on_or_after: int = 300, authn: bool = True, attributes: dict[str, str] | None = None, assertion_id: str = "_a1",
    destination: str = ACS, extra_assertion_first: bool = False, tamper: bool = False, signer: Idp | None = None,
) -> str:  # fmt: skip
    """A base64 SAML Response. ``sign`` is assertion, response, both or none."""
    irt = in_response_to or request_id
    attrs = "".join(
        f'<saml:Attribute Name="{k}"><saml:AttributeValue>{v}</saml:AttributeValue></saml:Attribute>'
        for k, v in (attributes or {}).items()
    )
    assertion = f"""<saml:Assertion xmlns:saml="{SAML}" ID="{assertion_id}" Version="2.0" IssueInstant="{fmt(NOW)}">
<saml:Issuer>{issuer}</saml:Issuer>
<saml:Subject><saml:NameID>{subject}</saml:NameID>
<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer"><saml:SubjectConfirmationData Recipient="{recipient}" InResponseTo="{irt}" NotOnOrAfter="{fmt(NOW + dt.timedelta(seconds=not_on_or_after))}"/></saml:SubjectConfirmation></saml:Subject>
<saml:Conditions NotBefore="{fmt(NOW + dt.timedelta(seconds=not_before))}" NotOnOrAfter="{fmt(NOW + dt.timedelta(seconds=not_on_or_after))}"><saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions>
{'<saml:AuthnStatement AuthnInstant="' + fmt(NOW) + '"/>' if authn else ""}
{"<saml:AttributeStatement>" + attrs + "</saml:AttributeStatement>" if attrs else ""}
</saml:Assertion>"""
    response = (
        f'<samlp:Response xmlns:samlp="{SAMLP}" xmlns:saml="{SAML}" ID="_resp1" Version="2.0" IssueInstant="{fmt(NOW)}" '
        f'Destination="{destination}" InResponseTo="{irt}"><saml:Issuer>{issuer}</saml:Issuer>'
        f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:{status}"/></samlp:Status>{assertion}</samlp:Response>'
    )
    root = etree.fromstring(response.encode())
    use = signer or idp

    def signer_for(ref: str) -> XMLSigner:
        return XMLSigner(
            method=methods.enveloped, signature_algorithm="rsa-sha256", digest_algorithm="sha256"
        )

    node = root.find(f"{{{SAML}}}Assertion")
    if sign in ("assertion", "both"):
        signed = signer_for("").sign(
            node, key=use.key_pem, cert=use.cert_pem.decode(), reference_uri=f"#{assertion_id}"
        )
        root.replace(node, signed)
    if sign in ("response", "both"):
        root = signer_for("").sign(root, key=use.key_pem, cert=use.cert_pem.decode(), reference_uri="#_resp1")
    if (
        extra_assertion_first
    ):  # signature wrapping: a forged, unsigned assertion placed before the genuine signed one
        forged = etree.fromstring(
            f'<saml:Assertion xmlns:saml="{SAML}" ID="_evil"><saml:Issuer>{IDP}</saml:Issuer>'
            f"<saml:Subject><saml:NameID>admin@example.com</saml:NameID></saml:Subject></saml:Assertion>".encode()
        )
        root.insert(2, forged)
    data = etree.tostring(root)
    if tamper:
        data = data.replace(subject.encode(), b"mallory@example.com")
    return base64.b64encode(data).decode()
