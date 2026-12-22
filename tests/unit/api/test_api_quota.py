"""A tenant's queue-depth quota: a run that would exceed it is refused with 429 and queues nothing (plan §9)."""

import pytest

from evalry.schemas import load_task
from tests.helpers.api import Env
from tests.helpers.paths import GOLDEN

RUNS = "/v1/projects/app/run-requests"


@pytest.fixture
def e(env: Env) -> Env:
    env.setup_project()
    env.store._b.put_suite("acme", "app", "s1", [load_task(GOLDEN / "fizzbuzz.yaml")], "acme-author")
    return env


def ask(e: Env, samples: int, generator: str = "g") -> int:
    body = {"suite_version": "s1", "samples": samples, "generator": generator}
    return e.client.post(RUNS, json=body, headers=e.h("acme-author")).status_code


def test_without_a_quota_nothing_is_limited(e: Env) -> None:
    assert ask(e, 5) == 202


def test_a_run_over_the_queue_limit_is_refused_with_429_and_queues_nothing(e: Env) -> None:
    e.store.set_tenant_quota("acme", max_concurrent=None, max_queued=3, operator="ops")
    r = e.client.post(
        RUNS, json={"suite_version": "s1", "samples": 4, "generator": "g"}, headers=e.h("acme-author")
    )
    assert r.status_code == 429 and "queued jobs" in r.json()["error"]
    assert e.queue.queued("acme") == 0
    assert ask(e, 3) == 202  # exactly at the limit is allowed
    assert ask(e, 1, generator="h") == 429  # the queue is now full


def test_another_tenant_is_not_limited_by_acmes_quota(e: Env) -> None:
    e.store.set_tenant_quota("acme", max_concurrent=None, max_queued=1, operator="ops")
    e.setup_project("globex")
    e.store._b.put_suite("globex", "app", "s1", [load_task(GOLDEN / "fizzbuzz.yaml")], "globex-author")
    r = e.client.post(
        RUNS, json={"suite_version": "s1", "samples": 5}, headers=e.h("globex-author", "globex")
    )
    assert r.status_code == 202
