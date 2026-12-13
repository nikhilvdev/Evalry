"""The seed suite as a dataset, through every step a person takes: upload, validation, review, approval, a suite and a run."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from evalry.datasets.convert import tasks_to_items
from evalry.datasets.validation import validate_pending
from evalry.scheduler.suite import load_suite
from tests.helpers.api import Env

SEED = Path(__file__).resolve().parents[3] / "suites" / "seed-python"
P = "/v1/projects/app"
V1 = f"{P}/datasets/seed/versions/v1"


def run_in_process(code: str, tests: str) -> bool:
    """Stands in for the sandbox: the seed tasks are this repository's own trusted code."""
    ns: dict[str, Any] = {}
    try:
        exec(code, ns)  # noqa: S102 (trusted repository code)
        exec(tests, ns)  # noqa: S102
    except Exception:  # noqa: BLE001 (any failure is a failing solution)
        return False
    return True


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    return env


def test_the_seed_dataset_goes_from_upload_to_approval_to_a_suite_and_a_run(e: Env) -> None:
    items = tasks_to_items(
        load_suite(SEED),
        source="seed",
        author="maintainers",
        licence="Apache-2.0",
        created=date(2026, 12, 13),
        synthetic=True,
    )
    held = sum(i.split == "held_out" for i in items)
    author, approver = e.h("acme-author"), e.h("acme-approver")

    made = e.client.put(V1, json={"items": [i.model_dump(mode="json") for i in items]}, headers=author)
    assert made.status_code == 201 and made.json()["errors"] == 0, made.text
    assert [b.split(":")[0] for b in made.json()["blockers"]] == [
        "reference_validation did not run"
    ]  # only the sandbox is owed
    summary = e.client.get(V1, headers=author).json()
    assert (summary["item_count"], summary["held_out_count"]) == (len(items) - held, held)
    visible = {i["id"] for i in e.client.get(f"{V1}/items?limit=200", headers=author).json()["items"]}
    assert visible == {i.id for i in items if i.split != "held_out"}  # held-out ids are never listed

    e.client.post(f"{V1}/state", json={"to": "review"}, headers=author)
    early = e.client.post(f"{V1}/state", json={"to": "approved"}, headers=approver)
    assert early.status_code == 409 and "evalry dataset-validate" in early.json()["error"]

    assert (
        validate_pending(e.store._b, run_in_process, ran_by="test-worker") == 1
    )  # every reference passes, every stub fails
    checks = e.client.get(f"{V1}/checks", headers=author).json()
    assert checks["ran_by"] == "test-worker"
    assert next(r for r in checks["results"] if r["check"] == "reference_validation")["status"] == "passed"
    assert (
        e.client.post(f"{V1}/state", json={"to": "approved"}, headers=approver).json()["state"] == "approved"
    )

    suite = e.client.put(
        f"{P}/suites/s1/from-dataset",
        json={"dataset_id": "seed", "version": "v1", "splits": ["dev", "validation", "held_out"]},
        headers=author,
    )
    assert suite.status_code == 201, suite.text
    assert (suite.json()["tasks"], suite.json()["held_out_tasks"], suite.json()["skipped"]) == (
        len(items) - held,
        held,
        [],
    )
    run = e.client.post(f"{P}/run-requests", json={"suite_version": "s1", "samples": 1}, headers=author)
    assert run.status_code == 202 and run.json()["jobs"] == len(items)
    assert sum(j.held_out for j in e.queue.jobs()) == held


def test_a_seed_dataset_whose_test_does_nothing_is_stopped_by_validation(e: Env) -> None:
    items = tasks_to_items(
        load_suite(SEED)[:6],
        source="seed",
        author="m",
        licence="Apache-2.0",
        created=date(2026, 12, 13),
        synthetic=True,
    )
    weak = items[0].model_copy(
        update={"content": items[0].content.model_copy(update={"tests": "assert True"})}
    )
    body = {"items": [i.model_dump(mode="json") for i in [weak, *items[1:]]]}
    assert e.client.put(V1, json=body, headers=e.h("acme-author")).status_code == 201
    validate_pending(e.store._b, run_in_process, ran_by="w")
    report = e.client.get(f"{V1}/checks", headers=e.h("acme-author")).json()
    reference = next(r for r in report["results"] if r["check"] == "reference_validation")
    assert reference["status"] == "failed"
    assert [(f["item_id"], f["message"]) for f in reference["findings"]] == [
        (weak.id, "the stub passes the tests, so the tests do not check anything")
    ]
    e.client.post(f"{V1}/state", json={"to": "review"}, headers=e.h("acme-author"))
    assert (
        e.client.post(f"{V1}/state", json={"to": "approved"}, headers=e.h("acme-approver")).status_code == 409
    )
