"""The dataset routes over HTTP: roles, tenant isolation, the lifecycle, the quality checks and held-out secrecy."""

from typing import Any

import pytest

from tests.helpers.api import Env
from tests.helpers.dataset_api import BASE, SECRET, item

KEY = "AKIA" + "IOSFODNN7EXAMPLE"
V1 = f"{BASE}/ds/versions/v1"


def good() -> dict[str, Any]:
    return {
        "items": [item("a"), item("b", "validation"), item("h", "held_out", prompt="hidden", answer=SECRET)]
    }


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    return env


def test_the_whole_lifecycle_over_http(e: Env) -> None:
    c = e.client
    r = c.put(V1, json=good(), headers=e.h("acme-author"))
    assert r.status_code == 201
    created = r.json()
    assert len(created["content_hash"]) == 64 and created["state"] == "draft"
    assert (created["errors"], created["blockers"]) == (0, [])
    assert r.headers["Location"] == V1
    again = c.put(V1, json=good(), headers=e.h("acme-author"))  # the same version again: a safe retry
    assert again.status_code == 200 and again.json() == created
    different = c.put(V1, json={"items": [item("z")]}, headers=e.h("acme-author"))
    assert (
        different.status_code == 409 and "different content" in different.json()["error"]
    )  # versions are immutable

    view = c.get(V1, headers=e.h("acme-viewer"))
    assert view.status_code == 200 and "items" not in view.json()  # the version is a summary: items are paged
    assert (view.json()["item_count"], view.json()["held_out_count"]) == (2, 1)
    listed = c.get(f"{V1}/items", headers=e.h("acme-viewer")).json()
    assert [i["id"] for i in listed["items"]] == ["a", "b"] and listed["next_cursor"] is None
    assert c.get(BASE, headers=e.h("acme-viewer")).json() == {"items": ["ds"], "next_cursor": None}
    assert c.get(f"{BASE}/ds/versions", headers=e.h("acme-viewer")).json() == {
        "items": ["v1"],
        "next_cursor": None,
    }
    assert c.get(f"{V1}/coverage", headers=e.h("acme-viewer")).json()["by_split"] == {
        "dev": 1, "validation": 1, "held_out": 1,
    }  # fmt: skip
    checks = c.get(f"{V1}/checks", headers=e.h("acme-viewer")).json()
    assert checks["content_hash"] == created["content_hash"] and checks["results"][0]["check"] == "schema"

    move = f"{V1}/state"
    assert c.post(move, json={"to": "review"}, headers=e.h("acme-viewer")).status_code == 403
    review = c.post(move, json={"to": "review", "note": "ready"}, headers=e.h("acme-author"))
    assert review.json()["state"] == "review"
    assert (
        c.post(move, json={"to": "approved"}, headers=e.h("acme-author")).status_code == 403
    )  # needs an approver
    assert c.post(move, json={"to": "approved"}, headers=e.h("acme-approver")).json()["state"] == "approved"
    assert c.post(move, json={"to": "draft"}, headers=e.h("acme-approver")).status_code == 409  # no way back
    history = c.get(f"{V1}/history", headers=e.h("acme-viewer")).json()
    assert [(h["state"], h["actor"]) for h in history["items"]] == [
        ("draft", "acme-author"), ("review", "acme-author"), ("approved", "acme-approver"),
    ]  # fmt: skip


def test_a_dataset_with_tests_waits_for_a_worker_and_can_be_approved_after_it_has_run(e: Env) -> None:
    from evalry.datasets.validation import validate_pending

    c, author, approver = e.client, e.h("acme-author"), e.h("acme-approver")
    body = {
        "items": [item("a", prompt="p", tests="assert True", reference="return 1", stub="BUG"), item("b")]
    }
    created = c.put(V1, json=body, headers=author)
    assert created.status_code == 201
    assert created.json()["blockers"] == [
        (
            "reference_validation did not run: a worker with the sandbox runs it (evalry dataset-validate); "
            "the version cannot be approved until it has"
        )
    ]
    first = c.get(f"{V1}/checks", headers=author).json()
    assert first["ran_by"] == "api"
    assert next(r for r in first["results"] if r["check"] == "reference_validation")["status"] == "not_run"
    c.post(f"{V1}/state", json={"to": "review"}, headers=author)
    blocked = c.post(f"{V1}/state", json={"to": "approved"}, headers=approver)
    assert blocked.status_code == 409 and "evalry dataset-validate" in blocked.json()["error"]
    why = [ev.details["why"] for ev in e.audit.events() if ev.action == "access.denied"][-1]
    assert (
        why == "approval blocked by: reference_validation"
    )  # the audit log names the check, it does not hold the text

    # A worker (here with a fake sandbox) finds the version, runs it and files the result.
    assert validate_pending(e.store._b, lambda code, tests: "BUG" not in code, ran_by="test-worker") == 1
    checks = c.get(f"{V1}/checks", headers=author).json()
    assert checks["ran_by"] == "test-worker"
    assert next(r for r in checks["results"] if r["check"] == "reference_validation")["status"] == "passed"
    assert c.post(f"{V1}/state", json={"to": "approved"}, headers=approver).json()["state"] == "approved"


def test_held_out_items_are_never_returned_by_any_route(e: Env) -> None:
    c = e.client
    c.put(V1, json=good(), headers=e.h("acme-author"))
    c.post(f"{V1}/state", json={"to": "review"}, headers=e.h("acme-author"))
    for path in ("", "/items", "/checks", "/history", "/coverage"):
        for who in ("acme-viewer", "acme-author", "acme-approver", "acme-admin"):
            r = c.get(V1 + path, headers=e.h(who))
            assert r.status_code == 200 and SECRET not in r.text and "hidden" not in r.text
    c.put(f"{BASE}/ds/versions/v2", json={"items": [item("a"), item("z")]}, headers=e.h("acme-author"))
    diff = c.get(f"{BASE}/ds/diff?old=v1&new=v2", headers=e.h("acme-viewer"))
    assert diff.status_code == 200 and SECRET not in diff.text
    assert diff.json()["held_out_changed"] is True and diff.json()["added"] == ["z"]


def test_a_secret_is_reported_by_location_blocks_approval_and_is_never_echoed(e: Env) -> None:
    c = e.client
    bad = {"items": [item("a"), item("h", "held_out", prompt="hidden", note=f"key {KEY}")]}
    r = c.put(V1, json=bad, headers=e.h("acme-author"))
    assert r.status_code == 201 and r.json()["errors"] == 1
    assert r.json()["blockers"] == ["secrets_pii failed with 1 error"]
    c.post(f"{V1}/state", json={"to": "review"}, headers=e.h("acme-author"))
    blocked = c.post(f"{V1}/state", json={"to": "approved"}, headers=e.h("acme-approver"))
    assert blocked.status_code == 409 and "secrets_pii failed" in blocked.json()["error"]
    report = c.get(f"{V1}/checks", headers=e.h("acme-viewer"))
    assert "AWS access key in content.data.note, line 1" in report.text
    assert all(KEY not in x.text for x in (r, blocked, report, c.get(V1, headers=e.h("acme-viewer"))))
    assert KEY not in "".join(ev.model_dump_json() for ev in e.audit.events())
    assert c.get(V1, headers=e.h("acme-viewer")).json()["state"] == "review"


def test_invalid_input_is_rejected_without_echoing_content(e: Env) -> None:
    c, h = e.client, e.h("acme-author")
    dup = c.put(V1, json={"items": [item("a", prompt=f"k {KEY}"), item("a")]}, headers=h)
    assert dup.status_code == 422 and KEY not in dup.text
    assert dup.json()["problems"] == [
        {
            "field": "body",
            "message": "Value error, Item ids must be unique within a version; repeated: ['a'].",
        }
    ]
    assert c.put(V1, json={"items": []}, headers=h).status_code == 422
    assert c.put(V1, json={"items": [{**item("a"), "tags": ["Bad Tag"]}]}, headers=h).status_code == 422
    assert c.put(V1, json={"items": [{**item("a"), "extra": 1}]}, headers=h).status_code == 422
    assert c.put(V1, json={**good(), "unknown": 1}, headers=h).status_code == 422
    for bad_name in ("has space", "-lead", "x" * 129):
        assert c.put(f"{BASE}/{bad_name}/versions/v1", json=good(), headers=h).status_code in (404, 422)
        assert c.put(f"{BASE}/ds/versions/{bad_name}", json=good(), headers=h).status_code in (404, 422)
    assert c.get(BASE, headers=e.h("acme-viewer")).json() == {
        "items": [],
        "next_cursor": None,
    }  # nothing was stored


def test_unknown_versions_and_other_tenants_get_404_and_anonymous_callers_401(e: Env) -> None:
    c = e.client
    c.put(V1, json=good(), headers=e.h("acme-author"))
    for path in ("", "/items", "/checks", "/history", "/coverage"):
        assert c.get(f"{BASE}/ds/versions/v9{path}", headers=e.h("acme-viewer")).status_code == 404
    e.setup_project("globex")
    other = e.h("globex-author", "globex")
    for path in ("", "/items", "/checks", "/history", "/coverage"):
        assert c.get(V1 + path, headers=other).status_code == 404
    assert c.post(f"{V1}/state", json={"to": "review"}, headers=other).status_code == 404
    assert c.get(BASE, headers=other).json() == {"items": [], "next_cursor": None}
    assert c.get(BASE).status_code == 401 and c.put(V1, json=good()).status_code == 401
    assert c.get("/v1/projects/nope/datasets", headers=e.h("acme-viewer")).status_code == 404
