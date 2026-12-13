"""A regression gate on the real seed suite, end to end: API, queue, workers, the sandbox, a baseline and three candidates.

107 tasks at 5 samples each is the smallest run a regression gate will decide on, so this is the proof that phase 3's
statistical gate works on a real suite and not only on synthetic numbers. The generators are scripted (the tasks' own
references, or a do-nothing stub for the tasks a candidate "breaks"), so it needs Docker but no network and no model.
Opt-in because it takes about a minute: set EVALRY_SEED_FULL=1.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from evalry.generation.base import FakeGenerator
from evalry.graders.cache import GradeCache
from evalry.scheduler.worker import sandbox_executor, work
from evalry.schemas import Task, load_task
from tests.helpers.api import Env

pytestmark = [
    pytest.mark.skipif(
        shutil.which("docker") is None
        or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0,
        reason="Docker is not available",
    ),
    pytest.mark.skipif(
        os.environ.get("EVALRY_SEED_FULL") != "1", reason="set EVALRY_SEED_FULL=1 (takes about a minute)"
    ),
]

SUITE = Path(__file__).resolve().parents[2] / "suites" / "seed-python"
TASKS = [load_task(p) for p in sorted(SUITE.glob("*.yaml"))]
BASE = "/v1/projects/app"
STUB = "def {name}(*args, **kwargs):\n    return None"


def run_candidate(e: Env, name: str, broken: set[str], cache: GradeCache) -> str:
    """Request a 5-sample run named ``name`` and grade it in the sandbox; ``broken`` tasks get a do-nothing answer."""
    import ast

    author = e.h("acme-author")
    run_id = e.client.post(
        f"{BASE}/run-requests",
        json={"suite_version": "seed", "samples": 5, "generator": name},
        headers=author,
    ).json()["run_id"]
    by_id = {t.id: t for t in TASKS}

    def answer(task: Task) -> str:
        assert task.reference
        if task.id not in broken:
            return task.reference
        names = [n.name for n in ast.parse(task.reference).body if isinstance(n, ast.FunctionDef)]
        return "\n".join(STUB.format(name=n) for n in names)

    execute = sandbox_executor(lambda t, i: FakeGenerator([answer(t)]), timeout_s=20, cache=cache)
    done = work(e.queue, lambda job: by_id[job.task_id], execute, workers=4)
    assert done >= len(TASKS) * 5 or e.queue.running() == 0
    status = e.client.get(f"{BASE}/run-requests/{run_id}", headers=author).json()
    assert status["state"] == "done" and status["recorded"] is True, status
    run = e.client.get(f"{BASE}/runs/{run_id}", headers=e.h("acme-viewer")).json()
    failed = [
        (r["task_id"], r["sample"], r["scores"][0]["evidence"][-300:])
        for r in run["results"]
        if r["task_id"] not in broken and r["composite"] != 1.0
    ]
    assert not failed, (
        f"a reference solution scored below 1.0 in run {name!r}: {failed[:3]}"
    )  # grading must be deterministic
    return str(run_id)


def regress(e: Env, run_id: str) -> Any:
    rule = {
        "name": "nightly",
        "suite_version": "seed",
        "baseline_id": "release",
        "grader_version": "2",
        "threshold": 0.05,
    }
    r = e.client.post(
        f"{BASE}/runs/{run_id}/regression-gate", json={"rule": rule}, headers=e.h("acme-approver")
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_a_regression_gate_decides_on_the_real_seed_suite(env: Env, tmp_path: Path) -> None:
    env.setup_project()
    assert (
        env.client.put(
            f"{BASE}/suites/seed",
            json={"tasks": [t.model_dump(mode="json") for t in TASKS]},
            headers=env.h("acme-author"),
        ).status_code
        == 201
    )
    cache = GradeCache(tmp_path / "cache")
    ids = [t.id for t in TASKS]

    base = run_candidate(env, "baseline", set(), cache)
    approved = env.client.put(
        f"{BASE}/baselines/release",
        json={"run_id": base, "note": "all references"},
        headers=env.h("acme-approver"),
    )
    assert approved.status_code == 201, approved.text

    same = regress(env, run_candidate(env, "same", set(), cache))
    assert (same["outcome"], same["reasons"]) == ("pass", [])
    assert (same["delta"]["n_tasks"], same["delta"]["min_samples"], same["delta"]["mean"]) == (
        len(TASKS),
        5,
        0,
    )

    noise = regress(
        env, run_candidate(env, "noise", set(ids[:2]), cache)
    )  # 2 of 107 tasks break: -0.019, inside the threshold
    assert noise["outcome"] == "pass" and -0.03 < noise["delta"]["mean"] < -0.01, noise

    worse = regress(env, run_candidate(env, "worse", set(ids[:30]), cache))  # 30 of 107 break: -0.28
    assert worse["outcome"] == "block" and worse["delta"]["hi"] < -0.05, worse
    assert "dropped by -0.280" in worse["reasons"][0]
    assert cache.hits > cache.misses  # identical answers across samples and runs were graded once
