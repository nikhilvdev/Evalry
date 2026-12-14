"""Baselines and the regression gate over HTTP: who may approve, which runs qualify, and what the gate refuses to decide."""

from typing import Any

import pytest

from evalry.access import Principal
from evalry.gates.baseline import Baseline
from evalry.schemas import RunRecord
from tests.helpers.api import Env, run_json
from tests.helpers.regression_runs import NOW, make_run, tasks

P = "/v1/projects/app"


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    return env


def store(e: Env, run: RunRecord) -> RunRecord:
    """Record a run the way the platform does for a queued run (an upload cannot set platform_graded)."""
    e.store.view(Principal("acme-author", "acme")).put_run("app", run)
    return run


def approve(e: Env, baseline_id: str, run_id: str, who: str = "acme-approver", note: str = "") -> Any:
    return e.client.put(
        f"{P}/baselines/{baseline_id}", json={"run_id": run_id, "note": note}, headers=e.h(who)
    )


def regress(e: Env, run_id: str, baseline_id: str = "b1", **rule: Any) -> Any:
    body = {
        "name": "nightly",
        "suite_version": "s1",
        "baseline_id": baseline_id,
        "grader_version": "2",
        "threshold": 0.05,
        **rule,
    }
    return e.client.post(
        f"{P}/runs/{run_id}/regression-gate", json={"rule": body}, headers=e.h("acme-approver")
    )


def test_an_approver_approves_a_platform_graded_run_and_the_baseline_never_changes(e: Env) -> None:
    store(e, make_run("base", tasks()))
    r = approve(e, "b1", "base", note="release 1.4")
    assert r.status_code == 201 and r.headers["Location"] == f"{P}/baselines/b1"
    b = r.json()
    assert (b["baseline_id"], b["run_id"], b["suite_version"], b["approved_by"], b["note"]) == (
        "b1", "base", "s1", "acme-approver", "release 1.4",
    )  # fmt: skip
    assert b["environment"] == "staging" and b["approved_at"]  # who, when and where
    again = approve(e, "b1", "base", note="release 1.4")
    assert again.status_code == 200 and again.json() == b  # a retry is safe and returns the original approval
    store(e, make_run("other", tasks()))
    assert approve(e, "b1", "other").status_code == 409  # a baseline id never points at another run
    assert approve(e, "b1", "base", note="different").status_code == 409
    assert e.client.get(f"{P}/baselines/b1", headers=e.h("acme-viewer")).json() == b
    assert e.client.get(f"{P}/baselines", headers=e.h("acme-viewer")).json() == {
        "items": [b],
        "next_cursor": None,
    }
    audit = [ev for ev in e.audit.events() if ev.action == "baseline.approved"]
    assert len(audit) == 1 and audit[0].actor == "acme-approver" and audit[0].details["run_id"] == "base"


def test_only_approvers_approve_and_other_tenants_see_nothing(e: Env) -> None:
    store(e, make_run("base", tasks()))
    for who in ("acme-viewer", "acme-author"):
        assert approve(e, "b1", "base", who).status_code == 403
    assert approve(e, "b1", "nope").status_code == 404
    assert approve(e, "b1", "base").status_code == 201
    e.setup_project("globex")
    other = e.h("globex-viewer", "globex")
    assert e.client.get(f"{P}/baselines/b1", headers=other).status_code == 404
    assert e.client.get(f"{P}/baselines", headers=other).json()["items"] == []
    assert e.client.get(f"{P}/baselines").status_code == 401


def test_an_uploaded_run_can_never_be_a_baseline_whatever_its_body_says(e: Env) -> None:
    body = {**run_json("uploaded"), "platform_graded": True}  # a client claiming to be platform graded
    assert e.client.post(f"{P}/runs", json=body, headers=e.h("acme-author")).status_code == 201
    assert "platform_graded" not in e.client.get(f"{P}/runs/uploaded", headers=e.h("acme-viewer")).json()
    r = approve(e, "b1", "uploaded")
    assert r.status_code == 409 and "not graded by the platform" in r.json()["error"]
    assert e.client.get(f"{P}/baselines", headers=e.h("acme-viewer")).json()["items"] == []


def test_a_run_without_rpc_isolation_cannot_be_a_baseline(e: Env) -> None:
    store(e, make_run("weak", tasks(3), isolation="inprocess"))
    r = approve(e, "b1", "weak")
    assert r.status_code == 409 and "isolation 'rpc'" in r.json()["error"]


def test_a_regression_gate_passes_a_run_no_worse_and_records_a_signed_decision(e: Env) -> None:
    store(e, make_run("base", tasks()))
    store(e, make_run("good", tasks()))
    approve(e, "b1", "base")
    r = regress(e, "good")
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["outcome"], d["baseline_id"], d["reasons"]) == ("pass", "b1", [])
    assert d["delta"]["n_tasks"] == 100 and d["delta"]["min_samples"] == 5 and d["signature"]
    assert e.client.get(f"{P}/decisions/{d['decision_id']}", headers=e.h("acme-viewer")).json() == d
    assert (
        e.client.post(
            f"{P}/runs/good/regression-gate", json={"rule": {}}, headers=e.h("acme-approver")
        ).status_code
        == 422
    )


def test_a_regression_gate_blocks_a_real_drop_and_needs_an_approver(e: Env) -> None:
    store(e, make_run("base", tasks()))
    store(e, make_run("bad", tasks(value=0.8)))
    approve(e, "b1", "base")
    d = regress(e, "bad").json()
    assert d["outcome"] == "block" and "dropped by -0.200" in d["reasons"][0] and d["delta"]["hi"] < -0.05
    author = e.client.post(
        f"{P}/runs/bad/regression-gate",
        json={
            "rule": {
                "name": "n",
                "suite_version": "s1",
                "baseline_id": "b1",
                "grader_version": "2",
                "threshold": 0.05,
            }
        },
        headers=e.h("acme-author"),
    )
    assert author.status_code == 403


def test_a_run_too_small_to_decide_is_refused_and_nothing_is_recorded(e: Env) -> None:
    store(e, make_run("base", tasks(40)))
    store(e, make_run("small", tasks(40)))
    approve(e, "b1", "base")
    r = regress(e, "small")
    assert (
        r.status_code == 409
        and "100 tasks" in r.json()["error"]
        and "nothing was recorded" in r.json()["error"]
    )
    assert all(ev.action not in ("gate.decided", "gate.rehearsed") for ev in e.audit.events())


def test_an_unknown_baseline_or_one_approved_in_another_environment_is_refused(e: Env) -> None:
    store(e, make_run("base", tasks()))
    store(e, make_run("cand", tasks()))
    assert regress(e, "cand", baseline_id="nope").status_code == 404
    foreign = Baseline(
        baseline_id="prod", run_id="base", suite_version="s1", environment="production", approved_by="boss", approved_at=NOW
    )  # fmt: skip
    assert e.store._b.put_baseline(
        "acme", "app", foreign
    )  # this server is staging: a production baseline cannot gate here
    r = regress(e, "cand", baseline_id="prod")
    assert (
        r.status_code == 409 and "approved in production, so it cannot gate in staging" in r.json()["error"]
    )


# --- retirement ---------------------------------------------------------------------------------------------------------------


def retire(
    e: Env, baseline_id: str = "b1", reason: str = "the model changed", who: str = "acme-approver"
) -> Any:
    return e.client.put(f"{P}/baselines/{baseline_id}/retirement", json={"reason": reason}, headers=e.h(who))


def approved(e: Env) -> None:
    store(e, make_run("base", tasks()))
    assert approve(e, "b1", "base").status_code == 201


def test_an_approver_retires_a_baseline_and_every_read_shows_it(e: Env) -> None:
    approved(e)
    r = retire(e)
    assert r.status_code == 201 and r.headers["Location"] == f"{P}/baselines/b1"
    body = r.json()
    assert body["baseline_id"] == "b1" and body["run_id"] == "base"  # the approval itself is untouched
    assert (body["retirement"]["retired_by"], body["retirement"]["reason"]) == (
        "acme-approver",
        "the model changed",
    )
    assert body["retirement"]["retired_at"]
    again = retire(e)
    assert (
        again.status_code == 200 and again.json() == body
    )  # a retry is safe and returns the original retirement
    assert e.client.get(f"{P}/baselines/b1", headers=e.h("acme-viewer")).json() == body
    assert e.client.get(f"{P}/baselines", headers=e.h("acme-viewer")).json()["items"] == [body]
    audit = [ev for ev in e.audit.events() if ev.action == "baseline.retired"]
    assert (
        len(audit) == 1
        and audit[0].actor == "acme-approver"
        and audit[0].details["reason"] == "the model changed"
    )


def test_a_baseline_in_use_shows_no_retirement_and_keeps_its_old_shape(e: Env) -> None:
    approved(e)
    assert "retirement" not in e.client.get(f"{P}/baselines/b1", headers=e.h("acme-viewer")).json()


def test_a_retirement_cannot_change_cannot_be_undone_and_needs_an_approver(e: Env) -> None:
    approved(e)
    for who in ("acme-viewer", "acme-author"):
        assert retire(e, who=who).status_code == 403
    assert retire(e, baseline_id="nope").status_code == 404
    assert retire(e, reason="").status_code == 422
    assert retire(e).status_code == 201
    other = retire(e, reason="a different reason")
    assert other.status_code == 409 and "cannot change" in other.json()["error"]
    assert (
        e.client.get(f"{P}/baselines/b1", headers=e.h("acme-viewer")).json()["retirement"]["reason"]
        == "the model changed"
    )
    assert (
        e.client.put(f"{P}/baselines/b1", json={"run_id": "base"}, headers=e.h("acme-approver"))
        .json()
        .get("retirement")
    )  # approving again shows it, never reverses it


def test_other_tenants_cannot_see_or_retire_a_baseline(e: Env) -> None:
    approved(e)
    e.setup_project("globex")
    assert retire(e, who="globex-approver").status_code == 404
    assert e.client.get(f"{P}/baselines/b1", headers=e.h("globex-viewer", "globex")).status_code == 404


def test_a_retired_baseline_no_longer_gates_and_the_old_decision_stands(e: Env) -> None:
    approved(e)
    store(e, make_run("cand", tasks()))
    before = regress(e, "cand")
    assert before.status_code == 200 and before.json()["outcome"] == "pass"
    decisions = [ev for ev in e.audit.events() if ev.action in ("gate.decided", "gate.rehearsed")]
    assert retire(e).status_code == 201

    refused = regress(e, "cand")
    assert refused.status_code == 409
    msg = refused.json()["error"]
    assert (
        "was retired on" in msg
        and "by acme-approver: the model changed" in msg
        and "approve a new baseline" in msg.lower()
    )
    assert [
        ev for ev in e.audit.events() if ev.action in ("gate.decided", "gate.rehearsed")
    ] == decisions  # nothing recorded
    old = e.client.get(f"{P}/decisions/{before.json()['decision_id']}", headers=e.h("acme-viewer"))
    assert old.json() == before.json() and old.json()["signature"]  # the earlier decision is untouched


def test_a_new_baseline_takes_over_after_a_retirement(e: Env) -> None:
    approved(e)
    store(e, make_run("fresh", tasks()))
    store(e, make_run("cand", tasks()))
    retire(e)
    assert approve(e, "b2", "fresh").status_code == 201
    assert regress(e, "cand", baseline_id="b1").status_code == 409
    assert regress(e, "cand", baseline_id="b2").json()["outcome"] == "pass"


def test_eval_health_counts_a_retired_baseline_as_gone(e: Env) -> None:
    approved(e)
    health = e.client.get(f"{P}/eval-health", headers=e.h("acme-viewer")).json()["baselines"]
    assert (health["total"], health["retired"], health["for_latest_suite"]) == (1, 0, 1)
    retire(e)
    health = e.client.get(f"{P}/eval-health", headers=e.h("acme-viewer")).json()
    assert (
        health["baselines"]["total"],
        health["baselines"]["retired"],
        health["baselines"]["for_latest_suite"],
    ) == (1, 1, 0)
    assert health["baselines"]["items"][0]["retired"] is True
