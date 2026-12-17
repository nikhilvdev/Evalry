"""The worker-key registry API: tenant admins register and revoke the public keys of workers their gates trust (plan §5, §9)."""

from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from evalry.gates.attestation import new_keypair
from tests.helpers.api import Env


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()  # gives acme an approver and a viewer besides its tenant admin
    return env


def admin(e: Env, tenant: str = "acme") -> dict[str, str]:
    return e.h(f"{tenant}-admin", tenant)


def put_key(e: Env, worker_id: str = "w1", pem: str | None = None, **kw: Any) -> Any:
    pem = pem if pem is not None else new_keypair()[1].decode()
    return e.client.put(f"/v1/worker-keys/{worker_id}", json={"public_key": pem, **kw}, headers=admin(e))


def revoke(e: Env, worker_id: str = "w1", reason: str = "key lost") -> Any:
    return e.client.put(f"/v1/worker-keys/{worker_id}/revocation", json={"reason": reason}, headers=admin(e))


def test_a_tenant_admin_registers_a_key_and_the_same_request_again_is_a_safe_retry(e: Env) -> None:
    pem = new_keypair()[1].decode()
    r = put_key(e, "w1", pem, note="runner node 3")
    assert r.status_code == 201 and r.headers["Location"] == "/v1/worker-keys/w1", r.text
    body = r.json()
    assert (body["worker_id"], body["registered_by"], body["note"]) == ("w1", "acme-admin", "runner node 3")
    assert body["revocation"] is None and body["public_key"] == pem
    again = put_key(e, "w1", pem, note="runner node 3")
    assert (
        again.status_code == 200 and again.json()["registered_at"] == body["registered_at"]
    )  # nothing changed


def test_the_same_key_with_different_whitespace_is_the_same_key(e: Env) -> None:
    pem = new_keypair()[1].decode()
    assert put_key(e, "w1", pem).status_code == 201
    assert put_key(e, "w1", "\n" + pem.strip() + "\n\n").status_code == 200


def test_a_used_worker_id_cannot_be_given_a_different_key(e: Env) -> None:
    assert put_key(e, "w1").status_code == 201
    r = put_key(e, "w1")  # a different key under the same id
    assert r.status_code == 409 and "new worker id" in r.json()["error"]


@pytest.mark.parametrize("who", ["acme-approver", "acme-viewer"])
def test_only_a_tenant_admin_manages_worker_keys_and_a_refusal_is_audited(e: Env, who: str) -> None:
    pem = new_keypair()[1].decode()
    headers = e.h(who)
    assert e.client.put("/v1/worker-keys/w1", json={"public_key": pem}, headers=headers).status_code == 403
    assert put_key(e, "w1", pem).status_code == 201
    assert (
        e.client.put("/v1/worker-keys/w1/revocation", json={"reason": "x"}, headers=headers).status_code
        == 403
    )
    assert e.client.get("/v1/worker-keys", headers=headers).status_code == 403
    assert e.client.get("/v1/worker-keys/w1", headers=headers).status_code == 403
    denied = [x for x in e.audit.events("acme") if x.action == "access.denied" and x.target == "worker-keys"]
    assert len(denied) == 4 and all(x.actor == who for x in denied)


def test_what_is_not_a_public_ed25519_pem_is_refused_and_never_echoed(e: Env) -> None:
    private, _ = new_keypair()
    rsa_pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    for bad in ("not a key", private.decode(), rsa_pem):
        r = put_key(e, "w1", bad)
        assert r.status_code == 422, r.text
        assert (
            "PRIVATE KEY" not in r.text and "not a key" not in r.text
        )  # the submitted value is never echoed
    assert e.client.get("/v1/worker-keys", headers=admin(e)).json()["items"] == []


@pytest.mark.parametrize("bad", ["a b", "x" * 65, "w%2F1"])
def test_a_worker_id_must_be_plain(e: Env, bad: str) -> None:
    assert put_key(e, bad).status_code in (404, 422)


def test_revoking_is_final_and_a_retry_with_the_same_reason_is_safe(e: Env) -> None:
    assert put_key(e, "w1").status_code == 201
    r = revoke(e, "w1", "key lost")
    assert r.status_code == 201 and r.json()["revocation"]["revoked_by"] == "acme-admin"
    assert r.json()["revocation"]["reason"] == "key lost"
    assert revoke(e, "w1", "key lost").status_code == 200
    different = revoke(e, "w1", "another reason")
    assert different.status_code == 409 and "cannot change" in different.json()["error"]
    got = e.client.get("/v1/worker-keys/w1", headers=admin(e)).json()
    assert got["revocation"]["reason"] == "key lost"


def test_revoking_a_key_that_was_never_registered_is_not_found(e: Env) -> None:
    r = revoke(e, "nope")
    assert r.status_code == 404 and "not found" in r.json()["error"]
    assert e.client.get("/v1/worker-keys/nope", headers=admin(e)).status_code == 404


def test_the_list_shows_every_key_with_its_revocation_and_is_paged(e: Env) -> None:
    for w in ("w1", "w2", "w3"):
        assert put_key(e, w).status_code == 201
    assert revoke(e, "w2").status_code == 201
    page = e.client.get("/v1/worker-keys?limit=2", headers=admin(e)).json()
    assert [i["worker_id"] for i in page["items"]] == ["w1", "w2"] and page["next_cursor"]
    assert page["items"][1]["revocation"]["reason"] == "key lost" and page["items"][0]["revocation"] is None
    rest = e.client.get(f"/v1/worker-keys?limit=2&cursor={page['next_cursor']}", headers=admin(e)).json()
    assert [i["worker_id"] for i in rest["items"]] == ["w3"] and rest["next_cursor"] is None


def test_every_change_is_in_the_tenants_audit_chain_and_the_chain_verifies(e: Env) -> None:
    assert put_key(e, "w1", note="node 3").status_code == 201
    same = e.client.get("/v1/worker-keys/w1", headers=admin(e)).json()["public_key"]
    assert put_key(e, "w1", same, note="node 3").status_code == 200
    assert revoke(e, "w1", "key lost").status_code == 201
    events = [x for x in e.audit.events("acme") if x.action.startswith("worker_key.")]
    assert [(x.action, x.target, x.actor) for x in events] == [
        ("worker_key.registered", "w1", "acme-admin"),
        ("worker_key.revoked", "w1", "acme-admin"),
    ]  # the retry changed nothing, so it recorded nothing
    assert e.audit.verify() == []


def test_one_tenants_keys_are_invisible_and_untouchable_to_another(e: Env) -> None:
    assert put_key(e, "w1").status_code == 201
    other = e.h("globex-admin", "globex")
    assert e.client.get("/v1/worker-keys", headers=other).json()["items"] == []
    assert e.client.get("/v1/worker-keys/w1", headers=other).status_code == 404
    assert (
        e.client.put("/v1/worker-keys/w1/revocation", json={"reason": "x"}, headers=other).status_code == 404
    )
    own = e.client.put("/v1/worker-keys/w1", json={"public_key": new_keypair()[1].decode()}, headers=other)
    assert own.status_code == 201  # the id is free in globex's own registry
    assert e.client.get("/v1/worker-keys/w1", headers=admin(e)).json()["revocation"] is None
