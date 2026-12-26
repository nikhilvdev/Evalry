"""SAML sign-in through the real server wiring: ``load_settings`` -> ``build_app`` on PostgreSQL, two instances, one database.

test_saml.py proves the protocol against a simulated IdP and test_server.py proves the settings on SQLite. Neither runs the
piece that matters once there is more than one API instance: the replay cache, the tokens and the audit chain in the database.
"""

import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient

from evalry.api.server import build_app, load_settings
from evalry.audit.chain import AuditLog
from evalry.storage.pgstore import PostgresAuditSink, PostgresBackend
from tests.conftest import PgDb
from tests.helpers.saml import (
    ACS,
    IDP,
    SP,
    SSO,
    Idp,
    build_response,
    make_idp,
    relay_state_from,
    request_id_from,
)

Instances = tuple[TestClient, TestClient, Idp]


@pytest.fixture
def instances(pg_db: PgDb, tmp_path: Path) -> Instances:
    """Two API instances started from the same environment, the way two replicas behind a load balancer would be."""
    idp = make_idp()
    (tmp_path / "idp.pem").write_bytes(idp.cert_pem)
    (tmp_path / "oidc.pem").write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    (tmp_path / "token-key.pem").write_bytes(
        ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    env = {
        "EVALRY_ENV": "dev", "EVALRY_OIDC_ISSUER": "https://oidc.example.com", "EVALRY_OIDC_AUDIENCE": "evalry",
        "EVALRY_OIDC_PUBLIC_KEY_FILE": str(tmp_path / "oidc.pem"),
        "EVALRY_DB_APP_DSN": pg_db.app_dsn, "EVALRY_DB_ADMIN_DSN": pg_db.admin_dsn,
        "EVALRY_DEV_TENANTS": "acme:alice@example.com",
        "EVALRY_SAML_IDP_ENTITY_ID": IDP, "EVALRY_SAML_IDP_SSO_URL": SSO,
        "EVALRY_SAML_IDP_CERT_FILE": str(tmp_path / "idp.pem"), "EVALRY_SAML_SP_ENTITY_ID": SP,
        "EVALRY_SAML_ACS_URL": ACS, "EVALRY_SAML_TOKEN_KEY_FILE": str(tmp_path / "token-key.pem"),
        "EVALRY_SAML_TENANT": "acme",
    }  # fmt: skip
    a = TestClient(build_app(load_settings(env)), follow_redirects=False)
    b = TestClient(
        build_app(load_settings(env)), follow_redirects=False
    )  # a second start finds acme already there
    return a, b, idp


def start(client: TestClient) -> tuple[str, str]:
    login = client.get("/saml/login")
    assert login.status_code == 302
    return request_id_from(login.headers["location"]), relay_state_from(login.headers["location"])


def acs(client: TestClient, response: str, state: str) -> Any:
    body = urllib.parse.urlencode({"SAMLResponse": response, "RelayState": state})
    return client.post(
        "/saml/acs", content=body, headers={"content-type": "application/x-www-form-urlencoded"}
    )


def test_a_user_signs_in_on_one_instance_and_the_token_works_on_the_other(instances: Instances) -> None:
    a, b, idp = instances
    rid, state = start(a)
    r = acs(a, build_response(idp, rid), state)
    assert r.status_code == 200, r.text
    auth = {"Authorization": "Bearer " + r.json()["access_token"]}
    assert b.post("/v1/projects", json={"project_id": "app"}, headers=auth).status_code == 201
    assert (
        a.get("/v1/projects/app/runs", headers=auth).status_code == 200
    )  # the project the other instance made
    assert b.get("/v1/projects/app/runs", headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_a_response_replayed_on_either_instance_is_refused_because_the_database_remembers_it(
    instances: Instances,
) -> None:
    a, b, idp = instances
    rid, state = start(a)
    response = build_response(idp, rid)
    assert acs(a, response, state).status_code == 200
    assert acs(b, response, state).status_code == 401  # the other replica
    assert acs(a, response, state).status_code == 401  # the same one


def test_a_refused_response_on_one_instance_does_not_burn_the_request_on_the_other(
    instances: Instances,
) -> None:
    a, b, idp = instances
    rid, state = start(a)
    assert acs(a, build_response(idp, rid, sign="none"), state).status_code == 401
    assert acs(b, build_response(idp, rid), state).status_code == 200


def test_the_sign_in_is_in_the_database_audit_chain_and_the_chain_verifies(
    pg_db: PgDb, instances: Instances
) -> None:
    a, _, idp = instances
    rid, state = start(a)
    assert acs(a, build_response(idp, rid), state).status_code == 200
    pg = PostgresBackend(pg_db.app_dsn, admin_dsn=pg_db.admin_dsn)
    try:
        log = AuditLog(PostgresAuditSink(pg))
        signed_in = [e for e in log.events("acme") if e.action == "auth.signed_in"]
        assert len(signed_in) == 1 and signed_in[0].source == "saml"
        assert log.verify(tenant_id="acme") == []  # the chain, including the sign-in, is intact
    finally:
        pg.close()
