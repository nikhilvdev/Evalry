"""Erasing a dataset version's content on request (plan §8): items, held-out items and the suites built from it go; the version's
id and hash, run records, scores and the audit trail stay; it can never gate again."""

from typing import Any

import pytest

from evalry.datasets.validation import validate_pending
from tests.helpers.api import Env, run_json
from tests.helpers.dataset_api import item

P = "/v1/projects/app"
V1 = f"{P}/datasets/ds/versions/v1"
ERASE = f"{V1}/erasure"


def passes(code: str, tests: str) -> bool:
    ns: dict[str, Any] = {}
    exec(code, ns)  # noqa: S102 (trusted test code)
    try:
        exec(tests, ns)  # noqa: S102
    except AssertionError:
        return False
    return True


def task(id: str, split: str = "dev") -> dict[str, Any]:
    return item(
        id, split, prompt=f"Write f for {id}", tests="assert f() == 1",
        reference="def f():\n    return 1", stub="def f():\n    return 0",
    )  # fmt: skip


@pytest.fixture
def e(env: Env) -> Env:
    """An approved dataset with a held-out item, a suite built from it, and a run of that suite."""
    env.setup_project()
    author, approver = env.h("acme-author"), env.h("acme-approver")
    items = [task("a"), task("b"), task("h1", "held_out")]
    assert env.client.put(V1, json={"items": items}, headers=author).status_code == 201
    env.client.post(f"{V1}/state", json={"to": "review"}, headers=author)
    assert validate_pending(env.store._b, passes, ran_by="test") == 1
    assert env.client.post(f"{V1}/state", json={"to": "approved"}, headers=approver).status_code == 200
    made = env.client.put(
        f"{P}/suites/s1/from-dataset",
        json={"dataset_id": "ds", "version": "v1", "splits": ["dev"]},
        headers=author,
    )
    assert made.status_code == 201, made.text
    assert env.client.post(f"{P}/runs", json=run_json("r1"), headers=author).status_code == 201
    return env


def test_an_admin_erases_a_dataset_and_the_suites_built_from_it(e: Env) -> None:
    admin = e.h("acme-admin", "acme")
    r = e.client.put(ERASE, json={"reason": "ticket 9"}, headers=admin)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["suites"], body["items"], body["requested_by"]) == (["s1"], 3, "acme-admin")
    assert len(body["content_hash"]) == 64

    assert e.client.get(V1, headers=e.h("acme-viewer")).json()["item_count"] == 0  # the items are gone
    assert e.client.get(f"{V1}/items", headers=e.h("acme-viewer")).json()["items"] == []
    assert e.store._b.get_held_out_items("acme", "app", "ds", "v1") in ([], None)
    assert (
        e.client.get(f"{P}/suites/s1", headers=e.h("acme-author")).status_code == 409
    )  # the suite's tasks are gone

    again = e.client.put(ERASE, json={"reason": "a different reason"}, headers=admin)
    assert again.status_code == 200 and again.json() == body  # the first record stands
    assert e.client.get(ERASE, headers=e.h("acme-viewer")).json() == body


def test_what_was_measured_stays_but_nothing_new_can_use_the_erased_version(e: Env) -> None:
    e.client.put(ERASE, json={"reason": "ticket 9"}, headers=e.h("acme-admin", "acme"))
    run = e.client.get(f"{P}/runs/r1", headers=e.h("acme-viewer"))
    assert run.status_code == 200 and run.json()["results"][0]["composite"] == 1.0  # scores survive
    assert (
        e.client.get(f"{V1}/history", headers=e.h("acme-viewer")).json()["items"][-1]["state"] == "deprecated"
    )
    request = e.client.post(
        f"{P}/run-requests",
        json={"suite_version": "s1", "samples": 1, "generator": "g"},
        headers=e.h("acme-author"),
    )
    assert request.status_code == 409 and "erased on request" in request.json()["error"]
    assert e.queue.queued("acme") == 0
    assert (
        e.client.post(f"{V1}/state", json={"to": "approved"}, headers=e.h("acme-approver")).status_code == 409
    )  # deprecated is final


def test_erasure_is_refused_under_a_hold_for_non_admins_without_a_reason_and_for_missing_versions(
    e: Env,
) -> None:
    admin = e.h("acme-admin", "acme")
    assert e.client.put(ERASE, json={"reason": "x"}, headers=e.h("acme-approver")).status_code == 403
    assert e.client.put(ERASE, json={}, headers=admin).status_code == 422
    assert (
        e.client.put(
            f"{P}/datasets/ds/versions/nope/erasure", json={"reason": "x"}, headers=admin
        ).status_code
        == 404
    )
    e.client.put(f"{P}/retention", json={"hold": True, "reason": "case 42"}, headers=admin)
    held = e.client.put(ERASE, json={"reason": "x"}, headers=admin)
    assert held.status_code == 409 and "legal hold" in held.json()["error"]
    assert e.client.get(V1, headers=e.h("acme-viewer")).json()["item_count"] == 2  # nothing was erased
    assert e.client.get(ERASE, headers=e.h("acme-viewer")).status_code == 404


def test_another_tenant_cannot_erase_or_see_it(e: Env) -> None:
    e.setup_project("globex")
    other = e.h("globex-admin", "globex")
    assert e.client.put(ERASE, json={"reason": "x"}, headers=other).status_code == 404
    assert e.client.get(V1, headers=e.h("acme-viewer")).json()["item_count"] == 2
