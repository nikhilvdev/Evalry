"""Retention and legal hold API: tenant admins set the window and hold; any reader sees the policy (plan §8)."""

import pytest

from tests.helpers.api import Env

URL = "/v1/projects/app/retention"


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    return env


def test_admin_sets_a_window_and_a_hold_and_a_repeat_is_not_a_new_version(e: Env) -> None:
    admin = e.h("acme-admin", "acme")
    assert e.client.get(URL, headers=admin).json() == {"policy": None}
    first = e.client.put(URL, json={"code_days": 30}, headers=admin)
    assert first.status_code == 200 and first.json()["version"] == 1
    assert e.client.put(URL, json={"code_days": 30}, headers=admin).json()["version"] == 1
    held = e.client.put(URL, json={"code_days": 30, "hold": True, "reason": "case 42"}, headers=admin)
    assert held.json()["version"] == 2 and held.json()["hold"] is True
    assert e.client.post(f"{URL}/purge", headers=admin).json() == {"removed": 0}  # held


def test_a_hold_without_a_reason_is_refused(e: Env) -> None:
    r = e.client.put(URL, json={"code_days": 30, "hold": True}, headers=e.h("acme-admin", "acme"))
    assert r.status_code == 400 and "reason" in r.text


def test_non_admins_cannot_change_retention_but_can_read_it(e: Env) -> None:
    viewer = e.h("acme-viewer")
    assert e.client.put(URL, json={"code_days": 1}, headers=viewer).status_code == 403
    assert e.client.post(f"{URL}/purge", headers=viewer).status_code == 403
    assert e.client.get(URL, headers=viewer).status_code == 200


def test_another_tenant_cannot_see_the_project(e: Env) -> None:
    assert e.client.get(URL, headers=e.h("globex-admin", "globex")).status_code == 404
