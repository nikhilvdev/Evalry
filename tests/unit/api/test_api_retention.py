"""Retention and legal hold API: tenant admins set the window and hold; any reader sees the policy (plan §8)."""

from pathlib import Path

import pytest

from evalry.storage.objects import FileObjectStore
from tests.helpers.api import Env, run_json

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


# -- deletion on request ------------------------------------------------------------------------------------------------------

DEL = "/v1/projects/app/runs/{}/content-deletion"


@pytest.fixture
def d(e: Env, tmp_path: Path) -> Env:
    e.store._objects = FileObjectStore(tmp_path / "objects")  # runs keep their code in object storage
    for run_id, score in (("r1", 1.0), ("r2", 0.0)):
        body = run_json(run_id, score=score)
        body["results"][0]["code"] = f"code of {run_id}"
        assert (
            e.client.post("/v1/projects/app/runs", json=body, headers=e.h("acme-author")).status_code == 201
        )
    return e


def code_of(e: Env, run_id: str) -> str:
    return str(
        e.client.get(f"/v1/projects/app/runs/{run_id}", headers=e.h("acme-viewer")).json()["results"][0][
            "code"
        ]
    )


def test_admin_deletes_a_runs_code_and_the_score_and_a_record_stay(d: Env) -> None:
    admin = d.h("acme-admin", "acme")
    r = d.client.put(DEL.format("r1"), json={"reason": "ticket 77"}, headers=admin)
    assert r.status_code == 201 and r.json()["objects"] == 1 and r.json()["requested_by"] == "acme-admin"
    again = d.client.put(DEL.format("r1"), json={"reason": "other"}, headers=admin)
    assert again.status_code == 200 and again.json() == r.json()  # the first record stands
    assert code_of(d, "r1") == "" and code_of(d, "r2") == "code of r2"
    shown = d.client.get("/v1/projects/app/runs/r1", headers=d.h("acme-viewer")).json()["results"][0]
    assert shown["composite"] == 1.0
    assert d.client.get(DEL.format("r1"), headers=d.h("acme-viewer")).json() == r.json()
    assert d.client.get(DEL.format("r2"), headers=d.h("acme-viewer")).status_code == 404


def test_deletion_is_refused_under_a_hold_and_by_non_admins_and_without_a_reason(d: Env) -> None:
    admin = d.h("acme-admin", "acme")
    assert d.client.put(DEL.format("r1"), json={"reason": "x"}, headers=d.h("acme-author")).status_code == 403
    assert d.client.put(DEL.format("r1"), json={}, headers=admin).status_code == 422
    assert d.client.put(DEL.format("nope"), json={"reason": "x"}, headers=admin).status_code == 404
    d.client.put(URL, json={"hold": True, "reason": "case 42"}, headers=admin)
    held = d.client.put(DEL.format("r1"), json={"reason": "x"}, headers=admin)
    assert held.status_code == 409 and "legal hold" in held.json()["error"]
    assert code_of(d, "r1") == "code of r1"


def test_admin_deletes_a_whole_project_and_repeating_it_is_safe(d: Env) -> None:
    admin = d.h("acme-admin", "acme")
    r = d.client.put("/v1/projects/app/content-deletion", json={"reason": "offboarding"}, headers=admin)
    assert r.status_code == 200 and r.json() == {"runs": 2, "objects": 2}
    assert d.client.put("/v1/projects/app/content-deletion", json={"reason": "offboarding"}, headers=admin).json() == {
        "runs": 0, "objects": 0,
    }  # fmt: skip
    assert code_of(d, "r1") == code_of(d, "r2") == ""
