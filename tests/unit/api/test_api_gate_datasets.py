"""Gates that pin a dataset: the run must have declared exactly the approved version, and the registry must still hold it."""

from typing import Any

import pytest

from evalry.scheduler.jobs import Job
from evalry.scheduler.worker import work
from evalry.schemas import DatasetRef, GraderScore, SampleResult, Task
from tests.helpers.api import Env, run_json
from tests.helpers.dataset_api import BASE, item

BASEP = "/v1/projects/app"
V1 = f"{BASE}/ds/versions/v1"
SUITE = {"tasks": [{"id": "a", "language": "python", "prompt": "p", "tests": "assert True"}]}


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    return env


def approve(e: Env, version: str = "v1") -> str:
    """Create and approve a dataset version; returns its content hash."""
    url = f"{BASE}/ds/versions/{version}"
    made = e.client.put(url, json={"items": [item("a"), item(f"b{version}")]}, headers=e.h("acme-author"))
    assert made.status_code == 201
    e.client.post(f"{url}/state", json={"to": "review"}, headers=e.h("acme-author"))
    assert (
        e.client.post(f"{url}/state", json={"to": "approved"}, headers=e.h("acme-approver")).status_code
        == 200
    )
    return str(made.json()["content_hash"])


def ref(digest: str, version: str = "v1") -> dict[str, str]:
    return {"dataset_id": "ds", "version": version, "content_hash": digest}


def upload(e: Env, run_id: str, dataset: dict[str, str] | None) -> Any:
    body = run_json(run_id)
    if dataset:
        body["dataset"] = dataset
    return e.client.post(f"{BASEP}/runs", json=body, headers=e.h("acme-author"))


def gate(e: Env, run_id: str, dataset: dict[str, str] | None) -> Any:
    rule: dict[str, Any] = {"name": "smoke", "suite_version": "s1", "grader_version": "2"}
    if dataset:
        rule["dataset"] = dataset
    return e.client.post(f"{BASEP}/runs/{run_id}/gate", json={"rule": rule}, headers=e.h("acme-approver"))


def test_a_run_on_the_pinned_approved_dataset_passes_and_the_signed_decision_records_it(e: Env) -> None:
    digest = approve(e)
    assert upload(e, "good", ref(digest)).status_code == 201
    r = gate(e, "good", ref(digest))
    assert r.status_code == 200 and r.json()["outcome"] == "pass", r.text
    assert r.json()["dataset"] == ref(digest) and r.json()["signature"]


def test_a_run_that_declared_no_dataset_or_another_one_is_blocked_not_refused(e: Env) -> None:
    digest = approve(e)
    other = approve(e, "v2")
    assert (
        upload(e, "plain", None).status_code == 201
        and upload(e, "wrong", ref(other, "v2")).status_code == 201
    )
    for run_id, said in (("plain", "no dataset"), ("wrong", "ds@v2")):
        r = gate(e, run_id, ref(digest))
        assert r.status_code == 200 and r.json()["outcome"] == "block"
        assert any(f"run declared {said}" in reason for reason in r.json()["reasons"]), r.json()["reasons"]


def test_a_gate_without_a_dataset_pin_behaves_as_before(e: Env) -> None:
    digest = approve(e)
    upload(e, "plain", None)
    upload(e, "with", ref(digest))
    for run_id in ("plain", "with"):
        r = gate(e, run_id, None)
        assert r.json()["outcome"] == "pass" and "dataset" not in r.json()  # nothing pinned, nothing recorded


def test_a_dataset_that_is_not_approved_any_more_cannot_gate(e: Env) -> None:
    digest = approve(e)
    upload(e, "good", ref(digest))
    e.client.post(f"{V1}/state", json={"to": "deprecated"}, headers=e.h("acme-approver"))
    r = gate(e, "good", ref(digest))
    assert r.status_code == 409 and "only an approved version can gate" in r.json()["error"]
    draft = e.client.put(f"{BASE}/ds/versions/v3", json={"items": [item("z")]}, headers=e.h("acme-author"))
    r = gate(e, "good", ref(draft.json()["content_hash"], "v3"))
    assert r.status_code == 409 and "is draft" in r.json()["error"]
    assert all(ev.action != "gate.decided" for ev in e.audit.events())  # a refusal records no decision


def test_a_rule_pinning_the_wrong_hash_is_refused(e: Env) -> None:
    digest = approve(e)
    upload(e, "good", ref(digest))
    r = gate(e, "good", ref("0" * 64))
    assert r.status_code == 409 and "different content hash" in r.json()["error"]


def test_an_uploaded_run_cannot_claim_a_dataset_that_is_not_approved_with_that_hash(e: Env) -> None:
    digest = approve(e)
    assert upload(e, "forged", ref("1" * 64)).status_code == 409
    assert upload(e, "ghost", ref(digest, "v9")).status_code == 404
    assert (
        e.client.get(f"{BASEP}/runs/forged", headers=e.h("acme-viewer")).status_code == 404
    )  # nothing stored


def approve_gradable(e: Env, version: str = "v1", extra: list[dict[str, Any]] | None = None) -> str:
    """An approved version whose items have tests (so the worker validates them first); returns its content hash."""
    from evalry.datasets.validation import validate_pending

    url = f"{BASE}/ds/versions/{version}"
    items = [
        item("a", prompt="p", tests="assert True", reference="return 1", stub="BUG"),
        item("b", "validation", prompt="q", tests="assert True", reference="return 2", stub="BUG"),
        item("n", prompt="no tests here"),
        item("h", "held_out", prompt="hidden", tests="assert True", reference="return 3", stub="BUG"),
        *(extra or []),
    ]
    made = e.client.put(url, json={"items": items}, headers=e.h("acme-author"))
    assert made.status_code == 201
    e.client.post(f"{url}/state", json={"to": "review"}, headers=e.h("acme-author"))
    assert validate_pending(e.store._b, lambda code, tests: "BUG" not in code, ran_by="t") == 1
    assert (
        e.client.post(f"{url}/state", json={"to": "approved"}, headers=e.h("acme-approver")).status_code
        == 200
    )
    return str(made.json()["content_hash"])


FROM = f"{BASEP}/suites/s1/from-dataset"
SOURCE = {"dataset_id": "ds", "version": "v1"}


def test_a_suite_is_built_from_an_approved_dataset_without_its_held_out_items(e: Env) -> None:
    digest = approve_gradable(e)
    author = e.h("acme-author")
    r = e.client.put(FROM, json=SOURCE, headers=author)
    assert r.status_code == 201, r.text
    assert r.json()["source"] == {**ref(digest), "held_out": False} and r.json()["tasks"] == 2
    assert (r.json()["held_out_tasks"], r.json()["held_out_skipped"]) == (0, 0)  # held-out was not asked for
    assert r.json()["skipped"] == [{"item_id": "n", "why": "the item has no tests to grade with"}]
    assert r.headers["Location"] == f"{BASEP}/suites/s1"
    tasks = e.client.get(f"{BASEP}/suites/s1", headers=author).json()["tasks"]
    assert sorted(t["id"] for t in tasks) == ["a", "b"] and "hidden" not in str(
        tasks
    )  # the held-out item never appears
    again = e.client.put(FROM, json=SOURCE, headers=author)
    assert again.status_code == 200 and again.json() == r.json()  # the same request again is a no-op
    other = e.client.put(FROM, json={**SOURCE, "splits": ["dev"]}, headers=author)
    assert other.status_code == 409  # a suite version is immutable: other content needs a new version
    assert e.client.put(FROM, json={**SOURCE, "splits": ["other"]}, headers=author).status_code == 422
    assert e.client.put(FROM, json=SOURCE, headers=e.h("acme-viewer")).status_code == 403
    audit = [ev for ev in e.audit.events() if ev.action == "suite.created"]
    assert audit and audit[-1].details["dataset"] == "ds@v1"


def test_a_suite_cannot_be_built_from_a_dataset_that_is_not_approved_or_has_no_tasks(e: Env) -> None:
    author = e.h("acme-author")
    e.client.put(V1, json={"items": [item("a")]}, headers=author)  # a draft, and its only item has no tests
    r = e.client.put(FROM, json=SOURCE, headers=author)
    assert r.status_code == 409 and "only an approved version can gate" in r.json()["error"]
    assert e.client.put(FROM, json={**SOURCE, "version": "v9"}, headers=author).status_code == 404
    approve(e, "v2")  # approved, but nothing in it can be graded
    r = e.client.put(FROM, json={**SOURCE, "version": "v2"}, headers=author)
    assert r.status_code == 409 and "no gradable code task" in r.json()["error"]
    assert e.client.get(f"{BASEP}/suites", headers=author).json()["items"] == []


def test_a_queued_run_of_such_a_suite_declares_its_dataset_and_a_gate_can_require_it(e: Env) -> None:
    digest = approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json=SOURCE, headers=author)
    e.client.put(f"{BASEP}/suites/hand", json=SUITE, headers=author)  # a hand-written suite, for comparison
    run_id = e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author).json()[
        "run_id"
    ]
    assert {j.dataset for j in e.queue.jobs()} == {DatasetRef(**ref(digest))}  # declared without being asked
    asked = {"suite_version": "s1", "dataset": SOURCE}
    assert (
        e.client.post(f"{BASEP}/run-requests", json=asked, headers=author).json()["run_id"] == run_id
    )  # same run

    def done(job: Job, task: Task) -> SampleResult:
        return SampleResult(
            task_id=job.task_id, task_hash="h", sample=job.sample, generator_model="m", code="c", composite=1.0,
            scores=[GraderScore(grader="tests", grader_version="2", score=1.0)], isolation="rpc",
        )  # fmt: skip

    tasks = {
        t["id"]: Task.model_validate(t)
        for t in e.client.get(f"{BASEP}/suites/s1", headers=author).json()["tasks"]
    }
    assert work(e.queue, lambda job: tasks[job.task_id], done) == 2
    assert e.client.get(f"{BASEP}/run-requests/{run_id}", headers=author).json()["recorded"] is True
    assert e.client.get(f"{BASEP}/runs/{run_id}", headers=e.h("acme-viewer")).json()["dataset"] == ref(digest)
    rule = {"name": "g", "suite_version": "s1", "grader_version": "2", "dataset": ref(digest)}
    r = e.client.post(f"{BASEP}/runs/{run_id}/gate", json={"rule": rule}, headers=e.h("acme-approver"))
    assert r.json()["outcome"] == "pass" and r.json()["dataset"] == ref(digest), r.text


def test_a_run_cannot_declare_a_dataset_its_suite_was_not_built_from(e: Env) -> None:
    approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(f"{BASEP}/suites/hand", json=SUITE, headers=author)
    r = e.client.post(
        f"{BASEP}/run-requests", json={"suite_version": "hand", "dataset": SOURCE}, headers=author
    )
    assert r.status_code == 409 and "was not built from dataset" in r.json()["error"]
    approve(e, "v2")
    e.client.put(FROM, json=SOURCE, headers=author)
    other = {"suite_version": "s1", "dataset": {"dataset_id": "ds", "version": "v2"}}
    assert e.client.post(f"{BASEP}/run-requests", json=other, headers=author).status_code == 409
    assert e.queue.jobs() == []


def test_a_run_request_is_refused_once_the_suites_dataset_is_no_longer_approved(e: Env) -> None:
    approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json=SOURCE, headers=author)
    e.client.post(f"{V1}/state", json={"to": "deprecated"}, headers=e.h("acme-approver"))
    r = e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author)
    assert r.status_code == 409 and "only an approved version can gate" in r.json()["error"]
    assert e.queue.jobs() == []


# --- held-out items, read by the worker at run time ---------------------------------------------------------------------

HELD_OUT = {**SOURCE, "splits": ["dev", "validation", "held_out"]}
LEAK = "assert solve(41) == 424242"  # stands for a hidden test: it must never reach a run record


def finish(
    e: Env, run_id: str, *, evidence: str, fail: bool = False, score: float = 0.0, signer: Any = None
) -> None:
    """Run every queued job like a worker does: held-out tasks come from the dataset (the worker's own read), the rest from
    the suite. The fake executor reports failing-test output that quotes the hidden test, as the real grader would."""
    from evalry.datasets.heldout import HeldOutTasks

    held = HeldOutTasks(e.store._b)
    suite = {
        t["id"]: Task.model_validate(t)
        for t in e.client.get(f"{BASEP}/suites/s1", headers=e.h("acme-author")).json()["tasks"]
    }

    def task_for(job: Job) -> Task:
        if job.held_out:
            assert job.dataset
            return held.get(job.tenant_id, job.project_id, job.dataset, job.task_id)
        return suite[job.task_id]

    def execute(job: Job, task: Task) -> SampleResult:
        if fail and job.held_out:
            raise RuntimeError(f"{LEAK} failed")
        return SampleResult(
            task_id=task.id, task_hash="h", sample=job.sample, generator_model="m", code="c", composite=score,
            scores=[GraderScore(grader="tests", grader_version="2", score=score, evidence=evidence)], isolation="rpc",
        )  # fmt: skip

    work(e.queue, task_for, execute, signer=signer)


def test_a_suite_can_include_the_held_out_tasks_without_storing_any_of_their_content(e: Env) -> None:
    approve_gradable(e)
    author = e.h("acme-author")
    r = e.client.put(FROM, json=HELD_OUT, headers=author)
    assert r.status_code == 201 and r.json()["source"]["held_out"] is True, r.text
    assert (r.json()["tasks"], r.json()["held_out_tasks"], r.json()["held_out_skipped"]) == (2, 1, 0)
    stored = e.client.get(f"{BASEP}/suites/s1", headers=author).text
    assert "hidden" not in stored and '"h"' not in stored  # the suite names no held-out item
    assert (
        e.client.put(FROM, json=SOURCE, headers=author).status_code == 409
    )  # the same suite name, other content
    only = e.client.put(
        f"{BASEP}/suites/s2/from-dataset", json={**SOURCE, "splits": ["held_out"]}, headers=author
    )
    assert only.status_code == 201 and only.json()["tasks"] == 0 and only.json()["held_out_tasks"] == 1


def test_a_run_queues_a_job_per_held_out_task_and_a_worker_grades_it_with_evidence_withheld(e: Env) -> None:
    digest = approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json=HELD_OUT, headers=author)
    run_id = e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author).json()[
        "run_id"
    ]
    jobs = e.queue.jobs()
    assert sorted((j.task_id, j.held_out) for j in jobs) == [("a", False), ("b", False), ("h", True)]
    assert {j.dataset for j in jobs} == {DatasetRef(**ref(digest))} and len({j.key for j in jobs}) == 3
    finish(e, run_id, evidence=f"AssertionError: {LEAK}")
    assert e.client.get(f"{BASEP}/run-requests/{run_id}", headers=author).json()["recorded"] is True
    run = e.client.get(f"{BASEP}/runs/{run_id}", headers=e.h("acme-viewer")).json()
    evidence = {r["task_id"]: r["scores"][0]["evidence"] for r in run["results"]}
    assert evidence == {
        "a": f"AssertionError: {LEAK}",
        "b": f"AssertionError: {LEAK}",
        "h": "withheld: held-out item",
    }
    assert run["dataset"] == ref(digest) and sorted(r["task_id"] for r in run["results"]) == ["a", "b", "h"]
    assert "424242" not in str([r for r in run["results"] if r["task_id"] == "h"])


def test_a_held_out_failure_shows_only_its_kind_to_the_project(e: Env) -> None:
    approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json=HELD_OUT, headers=author)
    run_id = e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author).json()[
        "run_id"
    ]
    finish(e, run_id, evidence="", fail=True)
    status = e.client.get(f"{BASEP}/run-requests/{run_id}", headers=author)
    assert status.json()["state"] == "failed" and status.json()["error"] == "h#0: RuntimeError"
    assert "424242" not in status.text and LEAK not in status.text


def test_a_run_of_a_suite_with_no_held_out_flag_queues_none(e: Env) -> None:
    approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json=SOURCE, headers=author)
    e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author)
    assert [j.held_out for j in e.queue.jobs()] == [False, False]


# --- gates that require held-out coverage -------------------------------------------------------------------------------


def covered_run(e: Env, splits: list[str], samples: int = 1, signer: Any = None) -> tuple[str, str]:
    """An approved dataset, a suite built with ``splits``, and a finished passing run of it; returns (run id, dataset hash)."""
    digest = approve_gradable(e)
    author = e.h("acme-author")
    e.client.put(FROM, json={**SOURCE, "splits": splits}, headers=author)
    request = {"suite_version": "s1", "samples": samples}
    run_id = e.client.post(f"{BASEP}/run-requests", json=request, headers=author).json()["run_id"]
    finish(e, run_id, evidence="", score=1.0, signer=signer)
    assert e.client.get(f"{BASEP}/run-requests/{run_id}", headers=author).json()["recorded"] is True
    return run_id, digest


def covering_gate(e: Env, run_id: str, digest: str, **rule: Any) -> Any:
    body = {"name": "g", "suite_version": "s1", "grader_version": "2", "dataset": ref(digest), **rule}
    return e.client.post(f"{BASEP}/runs/{run_id}/gate", json={"rule": body}, headers=e.h("acme-approver"))


def test_a_gate_passes_a_run_that_graded_every_held_out_task_and_records_the_coverage(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])
    run = e.client.get(f"{BASEP}/runs/{run_id}", headers=e.h("acme-viewer")).json()
    assert run["held_out"] == ["h"]
    r = covering_gate(e, run_id, digest, require_held_out=True)
    assert r.status_code == 200 and r.json()["outcome"] == "pass", r.text
    assert r.json()["held_out_graded"] == 1 and r.json()["signature"]


def test_a_gate_blocks_a_run_whose_suite_left_the_held_out_tasks_out(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation"])
    assert (
        covering_gate(e, run_id, digest).json()["outcome"] == "pass"
    )  # without the requirement it still passes
    r = covering_gate(e, run_id, digest, require_held_out=True)
    assert r.status_code == 200 and r.json()["outcome"] == "block"
    assert r.json()["reasons"] == ["held-out tasks required by the gate were not graded in this run: ['h']"]


def test_a_held_out_failure_fails_the_gate_like_any_other_task(e: Env) -> None:
    digest = approve_gradable(e)
    e.client.put(FROM, json=HELD_OUT, headers=e.h("acme-author"))
    run_id = e.client.post(
        f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=e.h("acme-author")
    ).json()["run_id"]
    from evalry.datasets.heldout import HeldOutTasks

    held = HeldOutTasks(e.store._b)
    suite = {
        t["id"]: Task.model_validate(t)
        for t in e.client.get(f"{BASEP}/suites/s1", headers=e.h("acme-author")).json()["tasks"]
    }

    def execute(job: Job, task: Task) -> SampleResult:
        score = (
            0.0 if job.held_out else 1.0
        )  # the candidate passes the visible tasks and fails the held-out one
        return SampleResult(
            task_id=task.id, task_hash="h", sample=0, generator_model="m", code="c", composite=score,
            scores=[GraderScore(grader="tests", grader_version="2", score=score)], isolation="rpc",
        )  # fmt: skip

    def task_for(job: Job) -> Task:
        assert job.dataset
        return (
            held.get(job.tenant_id, job.project_id, job.dataset, job.task_id)
            if job.held_out
            else suite[job.task_id]
        )

    work(e.queue, task_for, execute)
    e.client.get(f"{BASEP}/run-requests/{run_id}", headers=e.h("acme-author"))
    r = covering_gate(e, run_id, digest, require_held_out=True)
    assert r.json()["outcome"] == "block" and "failing tasks: ['h']" in r.json()["reasons"][0]


def test_the_requirement_needs_a_dataset_and_a_version_that_has_held_out_tasks(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])
    rule = {"name": "g", "suite_version": "s1", "grader_version": "2", "require_held_out": True}
    no_pin = e.client.post(f"{BASEP}/runs/{run_id}/gate", json={"rule": rule}, headers=e.h("acme-approver"))
    assert no_pin.status_code == 422 and "needs `dataset`" in str(no_pin.json())
    plain = approve(e, "v2")  # approved, but it has no held-out items at all
    r = covering_gate(e, run_id, plain, require_held_out=True, dataset=ref(plain, "v2"))
    assert r.status_code == 409 and "lists no gradable held-out task" in r.json()["error"]
    assert digest and all(ev.action != "gate.decided" for ev in e.audit.events())


def test_an_uploaded_run_cannot_claim_held_out_coverage(e: Env) -> None:
    digest = approve_gradable(e)
    forged = {**run_json("forged"), "dataset": ref(digest), "held_out": ["h"]}
    r = e.client.post(f"{BASEP}/runs", json=forged, headers=e.h("acme-author"))
    assert r.status_code == 409 and "only a worker" in r.json()["error"]
    assert e.client.get(f"{BASEP}/runs/forged", headers=e.h("acme-viewer")).status_code == 404


def test_a_gate_can_require_several_samples_of_every_held_out_task(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], samples=3)
    ok = covering_gate(e, run_id, digest, require_held_out=True, min_held_out_samples=3)
    assert ok.json()["outcome"] == "pass", ok.text
    more = covering_gate(e, run_id, digest, require_held_out=True, min_held_out_samples=5)
    assert more.json()["outcome"] == "block"
    assert more.json()["reasons"] == [
        "held-out tasks graded fewer times than the gate requires (graded/required): {'h': '3/5'}"
    ]
    alone = covering_gate(
        e, run_id, digest, min_held_out_samples=2
    )  # without require_held_out the number means nothing
    assert alone.status_code == 422 and "need require_held_out" in str(alone.json())


def test_the_api_applies_per_task_minimums_and_refuses_a_task_that_is_not_held_out(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], samples=3)
    ok = covering_gate(e, run_id, digest, require_held_out=True, held_out_samples_by_task={"h": 3})
    assert ok.json()["outcome"] == "pass", ok.text
    thin = covering_gate(
        e, run_id, digest, require_held_out=True, min_held_out_samples=1, held_out_samples_by_task={"h": 4}
    )
    assert thin.json()["outcome"] == "block" and thin.json()["reasons"] == [
        "held-out tasks graded fewer times than the gate requires (graded/required): {'h': '3/4'}"
    ]
    typo = covering_gate(
        e, run_id, digest, require_held_out=True, held_out_samples_by_task={"a": 2}
    )  # "a" is a dev task
    assert (
        typo.status_code == 409 and "not among the held-out tasks this rule requires" in typo.json()["error"]
    )
    assert covering_gate(e, run_id, digest, held_out_samples_by_task={"h": 2}).status_code == 422


def tagged(id: str, *tags: str, tests: bool = True) -> dict[str, Any]:
    body = {"prompt": f"hidden {id}"}
    if tests:
        body |= {"tests": "assert True", "reference": "return 4", "stub": "BUG"}
    return {**item(id, "held_out", **body), "tags": list(tags)}


def tagged_run(e: Env) -> tuple[str, str]:
    """Held-out tasks: h (language:python), s1 and s2 (security), p1 (perf), and s3 (security, but with no tests)."""
    extra = [
        tagged("s1", "security"),
        tagged("s2", "security", "perf"),
        tagged("p1", "perf"),
        tagged("s3", "security", tests=False),
    ]
    digest = approve_gradable(e, extra=extra)
    author = e.h("acme-author")
    e.client.put(FROM, json=HELD_OUT, headers=author)
    run_id = e.client.post(f"{BASEP}/run-requests", json={"suite_version": "s1"}, headers=author).json()[
        "run_id"
    ]
    finish(e, run_id, evidence="", score=1.0)
    assert e.client.get(f"{BASEP}/run-requests/{run_id}", headers=author).json()["recorded"] is True
    return run_id, digest


def test_a_gate_requires_only_the_held_out_tasks_with_the_tag(e: Env) -> None:
    run_id, digest = tagged_run(e)
    everything = covering_gate(e, run_id, digest, require_held_out=True)
    graded = (everything.json()["outcome"], everything.json()["held_out_graded"])
    assert graded == ("pass", 4)  # h, s1, s2 and p1: s3 has no tests, so no run can grade it
    sec = covering_gate(e, run_id, digest, require_held_out=True, held_out_tags=["security"])
    assert (sec.json()["outcome"], sec.json()["held_out_graded"]) == ("pass", 2), (
        sec.text
    )  # s1, s2 (s3 has no tests)
    either = covering_gate(
        e, run_id, digest, require_held_out=True, held_out_tags=["perf", "language:python"]
    )
    assert either.json()["held_out_graded"] == 3  # any of the tags: p1, s2, h


def test_a_tag_nothing_carries_or_a_minimum_for_a_task_outside_it_is_refused(e: Env) -> None:
    run_id, digest = tagged_run(e)
    none = covering_gate(e, run_id, digest, require_held_out=True, held_out_tags=["nope"])
    assert none.status_code == 409 and "tagged ['nope']" in none.json()["error"]
    outside = covering_gate(
        e,
        run_id,
        digest,
        require_held_out=True,
        held_out_tags=["security"],
        held_out_samples_by_task={"p1": 2},
    )
    assert (
        outside.status_code == 409
        and "not among the held-out tasks this rule requires" in outside.json()["error"]
    )
    inside = covering_gate(
        e,
        run_id,
        digest,
        require_held_out=True,
        held_out_tags=["security"],
        held_out_samples_by_task={"s1": 1},
    )
    assert inside.json()["outcome"] == "pass"
    assert (
        covering_gate(e, run_id, digest, held_out_tags=["security"]).status_code == 422
    )  # needs require_held_out


# --- eval health sees all of it -------------------------------------------------------------------------------------------


def approve_baseline(e: Env, baseline_id: str, run_id: str) -> Any:
    return e.client.put(
        f"{BASEP}/baselines/{baseline_id}", json={"run_id": run_id}, headers=e.h("acme-approver")
    )


def health_of(e: Env) -> dict[str, Any]:
    r = e.client.get(f"{BASEP}/eval-health", headers=e.h("acme-viewer"))
    assert r.status_code == 200, r.text
    return dict(r.json())


def test_eval_health_shows_a_version_waiting_for_the_validation_worker(e: Env) -> None:
    body = {"items": [item("a", prompt="p", tests="assert True", reference="return 1", stub="BUG")]}
    e.client.put(V1, json=body, headers=e.h("acme-author"))
    h = health_of(e)
    assert (
        h["datasets"]["versions"] == 1
        and h["datasets"]["waiting_validation"] == 1
        and h["datasets"]["approved"] == 0
    )
    assert (
        h["datasets"]["items"][0]["state"] == "draft"
        and h["datasets"]["items"][0]["waiting_validation"] is True
    )
    assert not [
        i for i in h["issues"] if "waited over a day" in i["message"]
    ]  # it has only just been created


def test_eval_health_reports_the_dataset_baseline_and_held_out_coverage_of_a_real_run(e: Env) -> None:
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])
    assert covering_gate(e, run_id, digest, require_held_out=True).json()["outcome"] == "pass"
    assert approve_baseline(e, "b1", run_id).status_code == 201
    h = health_of(e)
    assert (h["datasets"]["approved"], h["datasets"]["waiting_validation"]) == (1, 0)
    assert h["held_out"] == {
        "dataset": "ds@v1",
        "gradable": 1,
        "graded_in_latest_run": 1,
        "gates_requiring": 1,
    }
    assert [(b["baseline_id"], b["for_latest_suite"]) for b in h["baselines"]["items"]] == [("b1", True)]
    assert not [i for i in h["issues"] if i["area"] in ("held-out", "datasets")]
    suite_issue = [i for i in h["issues"] if i["area"] == "baselines"]
    assert suite_issue == []  # the latest suite has a fresh baseline
    assert any(
        "regression gates need at least 100" in i["message"] for i in h["issues"]
    )  # and the suite is still small


def test_a_run_that_left_held_out_out_is_flagged_by_eval_health(e: Env) -> None:
    covered_run(e, ["dev", "validation"])  # a suite with no held_out split
    h = health_of(e)
    assert (h["held_out"]["gradable"], h["held_out"]["graded_in_latest_run"]) == (1, 0)
    flagged = [i for i in h["issues"] if i["area"] == "held-out"]
    assert len(flagged) == 1 and "graded 0 of the 1 gradable held-out tasks" in flagged[0]["message"]


# --- worker attestation of held-out results -----------------------------------------------------------------------------


def register_workers(e: Env, *worker_ids: str) -> dict[str, Any]:
    """Register one worker key per id as the tenant admin, through the API; returns the signer each worker would hold."""
    from evalry.gates.attestation import WorkerSigner, new_keypair

    signers = {}
    for w in worker_ids:
        private, public = new_keypair()
        r = e.client.put(
            f"/v1/worker-keys/{w}", json={"public_key": public.decode()}, headers=e.h("acme-admin")
        )
        assert r.status_code == 201, r.text
        signers[w] = WorkerSigner(w, private)
    return signers


def revoke_worker(e: Env, worker_id: str) -> None:
    r = e.client.put(
        f"/v1/worker-keys/{worker_id}/revocation", json={"reason": "key lost"}, headers=e.h("acme-admin")
    )
    assert r.status_code == 201, r.text


def test_a_registered_workers_signature_makes_the_held_out_task_count(e: Env) -> None:
    signers = register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], signer=signers["w1"])
    r = covering_gate(e, run_id, digest, require_held_out=True)
    assert (r.json()["outcome"], r.json()["held_out_graded"]) == ("pass", 1), r.text


def test_an_unsigned_held_out_result_does_not_count_once_the_tenant_has_worker_keys(e: Env) -> None:
    register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])  # the worker had no key
    r = covering_gate(e, run_id, digest, require_held_out=True)
    [reason] = r.json()["reasons"]
    assert r.json()["outcome"] == "block"
    assert "have results without a valid worker signature" in reason and "['h']" in reason
    assert "EVALRY_WORKER_KEY_FILE" in reason and "GET /v1/worker-keys" in reason
    assert "were not graded" not in reason  # graded, but not vouched for


def test_a_signature_from_a_key_nobody_registered_does_not_count(e: Env) -> None:
    from evalry.gates.attestation import WorkerSigner, new_keypair

    register_workers(e, "w1")
    rogue = WorkerSigner("w1", new_keypair()[0])  # claims to be w1 with a key the tenant never registered
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], signer=rogue)
    r = covering_gate(e, run_id, digest, require_held_out=True).json()
    assert r["outcome"] == "block" and "without a valid worker signature" in r["reasons"][0]


def test_revoking_a_workers_key_stops_its_past_results_counting_at_the_next_decision(e: Env) -> None:
    signers = register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], signer=signers["w1"])
    assert covering_gate(e, run_id, digest, require_held_out=True).json()["outcome"] == "pass"
    revoke_worker(e, "w1")
    r = covering_gate(e, run_id, digest, require_held_out=True).json()
    assert r["outcome"] == "block" and "without a valid worker signature" in r["reasons"][0]


def test_revoking_every_key_does_not_switch_attestation_off(e: Env) -> None:
    register_workers(e, "w1")
    revoke_worker(e, "w1")
    run_id, digest = covered_run(
        e, ["dev", "validation", "held_out"]
    )  # unsigned: would pass if the tenant went back to trust
    assert covering_gate(e, run_id, digest, require_held_out=True).json()["outcome"] == "block"


def test_a_held_out_task_the_run_never_graded_is_still_reported_as_not_graded_when_the_tenant_has_keys(
    e: Env,
) -> None:
    register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation"])  # the suite left the held-out tasks out
    reasons = covering_gate(e, run_id, digest, require_held_out=True).json()["reasons"]
    assert reasons == ["held-out tasks required by the gate were not graded in this run: ['h']"]


def test_a_gate_that_does_not_require_held_out_tasks_ignores_attestation(e: Env) -> None:
    register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])
    assert covering_gate(e, run_id, digest).json()["outcome"] == "pass"


def test_a_key_another_tenant_registered_does_not_count_here(e: Env) -> None:
    from evalry.gates.attestation import WorkerSigner, new_keypair

    register_workers(e, "w1")  # acme trusts w1 only
    private, public = new_keypair()
    r = e.client.put(
        "/v1/worker-keys/w2", json={"public_key": public.decode()}, headers=e.h("globex-admin", "globex")
    )
    assert r.status_code == 201  # globex trusts a different worker, w2
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], signer=WorkerSigner("w2", private))
    r2 = covering_gate(e, run_id, digest, require_held_out=True).json()
    assert r2["outcome"] == "block" and "without a valid worker signature" in r2["reasons"][0]


def test_production_refuses_a_held_out_gate_when_the_tenant_has_no_worker_keys(e: Env) -> None:
    import dataclasses

    run_id, digest = covered_run(e, ["dev", "validation", "held_out"])
    e.app.state.ctx = dataclasses.replace(e.app.state.ctx, environment="production")
    r = covering_gate(e, run_id, digest, require_held_out=True)
    assert r.status_code == 409 and "needs worker attestation" in r.text and "worker-key-add" in r.text


def test_production_accepts_a_held_out_gate_once_a_worker_key_is_registered(e: Env) -> None:
    import dataclasses

    signers = register_workers(e, "w1")
    run_id, digest = covered_run(e, ["dev", "validation", "held_out"], signer=signers["w1"])
    e.app.state.ctx = dataclasses.replace(e.app.state.ctx, environment="production")
    assert covering_gate(e, run_id, digest, require_held_out=True).json()["outcome"] == "pass"
