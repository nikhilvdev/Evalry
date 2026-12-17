"""GET /v1/audit/export: a tenant admin takes the tenant's chain out as a signed bundle; nobody else, and no other tenant's events."""

import json
from collections.abc import Callable

import pytest

from evalry.audit.chain import GENESIS, AuditEvent, AuditLog
from evalry.audit.export import AuditExport, verify_export
from evalry.gates.attestation import new_keypair
from tests.helpers.api import Env


class PerTenantSink:
    """One chain per tenant, as PostgreSQL keeps them (the file sink has a single shared chain)."""

    def __init__(self) -> None:
        self.chains: dict[str | None, list[AuditEvent]] = {}

    def append(self, tenant_id: str | None, make: Callable[[int, str], AuditEvent]) -> AuditEvent:
        chain = self.chains.setdefault(tenant_id, [])
        event = make(len(chain), chain[-1].hash if chain else GENESIS)
        chain.append(event)
        return event

    def events(self, tenant_id: str | None = None) -> list[AuditEvent]:
        return list(self.chains.get(tenant_id, []))


@pytest.fixture
def e(env: Env) -> Env:
    env.store._audit = AuditLog(PerTenantSink())  # the store writes here from now on
    env.setup_project()
    return env


def admin(e: Env, tenant: str = "acme") -> dict[str, str]:
    return e.h(f"{tenant}-admin", tenant)


def test_a_tenant_admin_exports_a_signed_chain_that_verifies_offline(e: Env) -> None:
    pem = new_keypair()[1].decode()
    assert e.client.put("/v1/worker-keys/w1", json={"public_key": pem}, headers=admin(e)).status_code == 201
    r = e.client.get("/v1/audit/export", headers=admin(e))
    assert r.status_code == 200, r.text
    bundle = AuditExport.model_validate_json(r.text)
    assert (bundle.tenant_id, bundle.exported_by, bundle.count) == ("acme", "acme-admin", len(bundle.events))
    actions = [x.action for x in bundle.events]
    assert "worker_key.registered" in actions and "project.created" in actions
    assert (
        verify_export(bundle, keys=[b"k"], expected_head=bundle.head) == []
    )  # the test server signs with b"k"


def test_the_export_is_recorded_so_the_next_export_shows_who_took_the_last(e: Env) -> None:
    first = AuditExport.model_validate_json(e.client.get("/v1/audit/export", headers=admin(e)).text)
    assert "audit.exported" not in [
        x.action for x in first.events
    ]  # a bundle never holds its own export event
    second = AuditExport.model_validate_json(e.client.get("/v1/audit/export", headers=admin(e)).text)
    [taken] = [x for x in second.events if x.action == "audit.exported"]
    assert taken.actor == "acme-admin" and taken.details == {"events": str(first.count), "head": first.head}
    assert second.events[: first.count] == first.events  # the chain only grows
    assert verify_export(second, keys=[b"k"]) == []


@pytest.mark.parametrize("who", ["acme-approver", "acme-author", "acme-viewer"])
def test_only_a_tenant_admin_exports_and_a_refusal_is_audited(e: Env, who: str) -> None:
    r = e.client.get("/v1/audit/export", headers=e.h(who))
    assert r.status_code == 403 and "Ask a tenant admin" in r.json()["error"]
    denied = [x for x in e.store._audit.events("acme") if x.action == "access.denied" and x.target == "audit"]
    assert [x.actor for x in denied] == [who]
    assert not any(x.action == "audit.exported" for x in e.store._audit.events("acme"))


def test_a_tenant_only_ever_gets_its_own_events(e: Env) -> None:
    other = e.client.post("/v1/projects", json={"project_id": "secret-globex"}, headers=admin(e, "globex"))
    assert other.status_code == 201
    mine = e.client.get("/v1/audit/export", headers=admin(e))
    assert "secret-globex" not in mine.text and "globex" not in mine.text
    theirs = AuditExport.model_validate_json(
        e.client.get("/v1/audit/export", headers=admin(e, "globex")).text
    )
    assert theirs.tenant_id == "globex" and {x.tenant_id for x in theirs.events} == {"globex"}
    assert "acme" not in json.dumps(theirs.model_dump(mode="json"))


def test_editing_the_downloaded_file_is_detected(e: Env) -> None:
    body = e.client.get("/v1/audit/export", headers=admin(e)).json()
    body["events"][0]["actor"] = "mallory"
    assert any("edited" in p for p in verify_export(AuditExport.model_validate(body), keys=[b"k"]))


def test_a_server_that_keeps_one_chain_for_every_tenant_refuses_rather_than_leak(env: Env) -> None:
    env.setup_project()  # the default test server uses the shared file chain, and globex is in it too
    r = env.client.get("/v1/audit/export", headers=admin(env))
    assert r.status_code == 409 and "PostgreSQL" in r.json()["error"]
    assert "globex" not in r.text
