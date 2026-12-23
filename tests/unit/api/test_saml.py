"""SAML sign-in (plan §2): a valid signed assertion mints a token; every known SAML attack is refused."""

import base64
import datetime as dt
import urllib.parse
from collections.abc import Callable
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from evalry.access import Store
from evalry.api.app import create_app
from evalry.api.core.auth import AuthError, StaticKeys, TokenVerifier, VerifierChain
from evalry.api.core.saml import SamlConfig, SamlError, SamlService, load_certs
from evalry.audit.chain import AuditLog
from tests.helpers.saml import (
    ACS,
    IDP,
    NOW,
    SP,
    SSO,
    Idp,
    build_response,
    make_idp,
    relay_state_from,
    request_id_from,
)

ISS, AUD = "https://evalry.example.com/saml/metadata", "evalry"


@pytest.fixture(scope="module")
def idp() -> Idp:
    return make_idp()


class Env:
    def __init__(self, idp: Idp, tmp_path: Path, **over: object) -> None:
        self.idp, self.now = idp, NOW
        self.audit = AuditLog(tmp_path / "audit.jsonl")
        cfg: dict[str, object] = {
            "idp_entity_id": IDP, "idp_sso_url": SSO, "idp_certs": load_certs(idp.cert_pem), "sp_entity_id": SP,
            "acs_url": ACS, "token_issuer": ISS, "token_audience": AUD, "tenant": "acme",
        }  # fmt: skip
        cfg.update(over)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.service = SamlService(SamlConfig(**cfg), self.key, audit=self.audit, clock=lambda: self.now)  # type: ignore[arg-type]

    def start(self) -> tuple[str, str]:
        """Begin a sign-in: returns the request id and the relay state, as the browser would carry them."""
        url = self.service.login_url()
        return request_id_from(url), relay_state_from(url)

    def verifier(self) -> TokenVerifier:
        return TokenVerifier(issuer=ISS, audience=AUD, keys=StaticKeys(self.service.public_key))


@pytest.fixture
def env(idp: Idp, tmp_path: Path) -> Env:
    return Env(idp, tmp_path)


def test_a_valid_signed_assertion_mints_a_token_the_verifier_accepts_and_audits_it(env: Env) -> None:
    rid, state = env.start()
    issued = env.service.consume(build_response(env.idp, rid), state)
    principal = env.verifier().verify(issued.access_token)
    assert (principal.subject, principal.tenant_id, issued.expires_in) == ("alice@example.com", "acme", 900)
    assert any(e.action == "auth.signed_in" and e.tenant_id == "acme" for e in env.audit.events("acme"))


def test_the_login_redirect_carries_an_authn_request_for_this_service(env: Env) -> None:
    url = env.service.login_url()
    assert url.startswith(SSO + "?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert set(query) == {"SAMLRequest", "RelayState"}
    assert request_id_from(url).startswith("_")
    assert f'entityID="{SP}"' in env.service.metadata() and f'Location="{ACS}"' in env.service.metadata()


@pytest.mark.parametrize("sign", ["assertion", "response", "both"])
def test_a_signature_on_the_assertion_the_response_or_both_is_accepted(env: Env, sign: str) -> None:
    rid, state = env.start()
    assert env.service.consume(build_response(env.idp, rid, sign=sign), state).subject == "alice@example.com"


def test_the_tenant_can_come_from_a_saml_attribute(idp: Idp, tmp_path: Path) -> None:
    e = Env(idp, tmp_path, tenant=None, tenant_attribute="tenant")
    rid, state = e.start()
    issued = e.service.consume(build_response(idp, rid, attributes={"tenant": "globex"}), state)
    assert issued.tenant_id == "globex"
    rid, state = e.start()
    with pytest.raises(SamlError, match="exactly one 'tenant' attribute"):
        e.service.consume(build_response(idp, rid, assertion_id="_a2"), state)
    rid, state = e.start()
    with pytest.raises(SamlError, match="not a valid tenant id"):
        e.service.consume(
            build_response(idp, rid, attributes={"tenant": "A/../B"}, assertion_id="_a3"), state
        )


def test_a_key_rollover_works_when_both_certificates_are_configured(idp: Idp, tmp_path: Path) -> None:
    new = make_idp()
    e = Env(idp, tmp_path, idp_certs=load_certs(idp.cert_pem) + load_certs(new.cert_pem))
    rid, state = e.start()
    assert (
        e.service.consume(build_response(new, rid), state).tenant_id == "acme"
    )  # signed by the second certificate


Defect = Callable[[Env, str], str]
ATTACKS: dict[str, tuple[Defect, str]] = {
    "unsigned": (lambda e, r: build_response(e.idp, r, sign="none"), "no signature"),
    "signed by another key": (lambda e, r: build_response(e.idp, r, signer=make_idp()), "no signature"),
    "edited after signing": (lambda e, r: build_response(e.idp, r, tamper=True), "no signature"),
    "expired": (lambda e, r: build_response(e.idp, r, not_on_or_after=-600), "expired|bearer confirmation"),
    "not yet valid": (lambda e, r: build_response(e.idp, r, not_before=3600), "not valid yet"),
    "other audience": (
        lambda e, r: build_response(e.idp, r, audience="https://other.example.com"),
        "not addressed",
    ),
    "other recipient": (
        lambda e, r: build_response(e.idp, r, recipient="https://evil.example.com/acs"),
        "bearer confirmation",
    ),
    "answers another request": (
        lambda e, r: build_response(e.idp, r, in_response_to="_" + "0" * 32),
        "bearer confirmation",
    ),
    "other issuer": (
        lambda e, r: build_response(e.idp, r, issuer="https://evil.example.com"),
        "different identity provider",
    ),
    "no authentication statement": (
        lambda e, r: build_response(e.idp, r, authn=False),
        "authentication statement",
    ),
    "failed status": (
        lambda e, r: build_response(e.idp, r, sign="response", status="Requester"),
        "not Success",
    ),
    "not base64": (lambda e, r: "%%%not base64%%%", "base64"),
    "not xml": (lambda e, r: base64.b64encode(b"<<<").decode(), "well-formed"),
    "not a response": (lambda e, r: base64.b64encode(b"<a/>").decode(), "not a SAML Response"),
    "dtd with an external entity": (
        lambda e, r: base64.b64encode(
            b'<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'
        ).decode(),
        "DTD",
    ),
    "oversized": (lambda e, r: base64.b64encode(b"A" * 300_000).decode(), "too large"),
}


@pytest.mark.parametrize("name", list(ATTACKS))
def test_a_response_with_a_defect_is_refused_and_mints_nothing(env: Env, name: str) -> None:
    make, reason = ATTACKS[name]
    rid, state = env.start()
    with pytest.raises(SamlError, match=reason):
        env.service.consume(make(env, rid), state)
    assert not [e for e in env.audit.events("acme") if e.action == "auth.signed_in"]


def test_a_forged_assertion_wrapped_around_a_signed_one_never_decides_the_identity(env: Env) -> None:
    rid, state = env.start()
    issued = env.service.consume(build_response(env.idp, rid, extra_assertion_first=True), state)
    assert issued.subject == "alice@example.com"  # the signed one, not admin@example.com


def test_a_response_nobody_asked_for_is_refused(env: Env) -> None:
    rid, _ = env.start()
    for state in ("", "garbage", "e30=.deadbeef"):
        with pytest.raises(SamlError, match="relay state"):
            env.service.consume(build_response(env.idp, rid), state)


def test_a_state_from_another_server_key_is_refused(env: Env, idp: Idp, tmp_path: Path) -> None:
    other = Env(idp, tmp_path)  # a different token key, so a different state key
    rid, state = other.start()
    with pytest.raises(SamlError, match="not issued by this server"):
        env.service.consume(build_response(idp, rid), state)


def test_a_response_works_once_and_a_replay_is_refused(env: Env) -> None:
    rid, state = env.start()
    response = build_response(env.idp, rid)
    env.service.consume(response, state)
    with pytest.raises(SamlError, match="already used"):
        env.service.consume(response, state)


def test_a_sign_in_that_took_too_long_is_refused(env: Env) -> None:
    rid, state = env.start()
    env.now = NOW + dt.timedelta(minutes=11)
    with pytest.raises(SamlError, match="expired"):
        env.service.consume(build_response(env.idp, rid, not_on_or_after=3600), state)


def test_a_failed_attempt_does_not_burn_the_request(env: Env) -> None:
    rid, state = env.start()
    with pytest.raises(SamlError):
        env.service.consume(build_response(env.idp, rid, audience="https://other.example.com"), state)
    assert env.service.consume(build_response(env.idp, rid), state).tenant_id == "acme"


def test_configuration_mistakes_are_refused_at_startup(idp: Idp, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        Env(idp, tmp_path, tenant=None)
    with pytest.raises(ValueError, match="exactly one"):
        Env(idp, tmp_path, tenant_attribute="t")
    with pytest.raises(ValueError, match="https"):
        Env(idp, tmp_path, idp_sso_url="http://idp.example.com/sso")
    Env(
        idp, tmp_path, acs_url="http://localhost:8000/saml/acs"
    )  # loopback http is fine for local development
    with pytest.raises(ValueError, match="between 60 and 3600"):
        Env(idp, tmp_path, token_ttl_s=5)
    with pytest.raises(TypeError, match="EC"):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        SamlService(Env(idp, tmp_path).service.config, ed25519.Ed25519PrivateKey.generate())


def test_the_sign_in_logs_never_carry_the_subject(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    rid, state = env.start()
    env.service.consume(build_response(env.idp, rid), state)
    rid, state = env.start()
    with pytest.raises(SamlError):
        env.service.consume(
            build_response(env.idp, rid, sign="none", subject="secret.person@example.com"), state
        )
    saml_lines = [line for line in capsys.readouterr().out.splitlines() if '"logger":"evalry.saml"' in line]
    assert saml_lines and not any("@example.com" in line for line in saml_lines)


# -- through the HTTP API -----------------------------------------------------------------------------------------------


@pytest.fixture
def web(env: Env) -> TestClient:
    store = Store(env.audit)
    store.bootstrap_tenant("acme", "alice@example.com", operator="ops")
    never = TokenVerifier(
        issuer="https://oidc.example.com", audience=AUD, keys=StaticKeys(make_idp().cert.public_key())
    )
    app = create_app(
        store=store, audit=env.audit, verifier=VerifierChain(never, env.verifier()), environment="staging", gate_key=b"k",
        saml=env.service,
    )  # fmt: skip
    return TestClient(app, follow_redirects=False)


def post_acs(web: TestClient, response: str, state: str) -> object:
    body = urllib.parse.urlencode({"SAMLResponse": response, "RelayState": state})
    return web.post("/saml/acs", content=body, headers={"content-type": "application/x-www-form-urlencoded"})


def test_the_whole_browser_flow_ends_with_a_token_that_works_on_the_api(env: Env, web: TestClient) -> None:
    login = web.get("/saml/login")
    assert login.status_code == 302 and login.headers["location"].startswith(SSO)
    rid, state = request_id_from(login.headers["location"]), relay_state_from(login.headers["location"])
    r = post_acs(web, build_response(env.idp, rid), state)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]
    token = r.json()["access_token"]  # type: ignore[attr-defined]
    made = web.post("/v1/projects", json={"project_id": "app"}, headers={"Authorization": f"Bearer {token}"})
    assert made.status_code == 201, made.text  # alice@example.com is acme's admin, signed in through SAML


def test_a_refused_response_gives_the_client_a_generic_401_and_no_reason(env: Env, web: TestClient) -> None:
    rid, state = env.start()
    r = post_acs(web, build_response(env.idp, rid, sign="none"), state)
    assert r.status_code == 401  # type: ignore[attr-defined]
    text = r.text  # type: ignore[attr-defined]
    assert "signature" not in text and "Start again at /saml/login" in text
    assert post_acs(web, "", "").status_code == 401  # type: ignore[attr-defined]


def test_a_token_minted_here_is_not_accepted_for_another_audience_or_key(env: Env, web: TestClient) -> None:
    rid, state = env.start()
    token = env.service.consume(build_response(env.idp, rid), state).access_token
    other = TokenVerifier(issuer=ISS, audience="someone-else", keys=StaticKeys(env.service.public_key))
    with pytest.raises(AuthError):
        other.verify(token)
    assert (
        web.get("/v1/projects/app/runs", headers={"Authorization": "Bearer " + token + "x"}).status_code
        == 401
    )


def test_the_saml_pages_are_not_part_of_the_json_contract_and_metadata_is_served(web: TestClient) -> None:
    assert not [p for p in web.get("/openapi.json").json()["paths"] if p.startswith("/saml")]
    meta = web.get("/saml/metadata")
    assert meta.status_code == 200 and SP in meta.text


def test_a_token_whose_algorithm_does_not_fit_the_verifiers_key_is_a_401_not_a_crash(env: Env) -> None:
    rid, state = env.start()
    es256_token = env.service.consume(build_response(env.idp, rid), state).access_token
    rsa_verifier = TokenVerifier(issuer=ISS, audience=AUD, keys=StaticKeys(make_idp().cert.public_key()))
    with pytest.raises(AuthError):  # used to escape as TypeError and surface as a 500
        rsa_verifier.verify(es256_token)


def test_a_response_cannot_be_replayed_against_a_second_instance_sharing_the_replay_cache(env: Env) -> None:
    from evalry.api.core.saml import MemoryReplayCache

    shared = MemoryReplayCache()  # stands in for the database both instances use
    cfg = env.service.config
    a = SamlService(cfg, env.key, clock=lambda: env.now, replay=shared)
    b = SamlService(
        cfg, env.key, clock=lambda: env.now, replay=shared
    )  # same token key: the relay state verifies on both
    url = a.login_url()
    response = build_response(env.idp, request_id_from(url))
    a.consume(response, relay_state_from(url))
    with pytest.raises(SamlError, match="already used"):
        b.consume(response, relay_state_from(url))
