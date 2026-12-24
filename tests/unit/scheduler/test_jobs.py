import pytest

from evalry.scheduler.jobs import Job, JobQueue, Priority, ProjectLimits, QueueFull, Stage, State, job_key
from evalry.schemas import SampleResult


def key(
    task: str = "t", sample: int = 0, project: str = "p", suite: str = "s1", stage: Stage = Stage.GRADE
) -> str:
    return job_key(project, suite, task, sample, stage, "gen1")


def job(
    task: str = "t",
    sample: int = 0,
    project: str = "p",
    prio: Priority = Priority.NIGHTLY,
    max_attempts: int = 3,
) -> Job:
    return Job(
        key=key(task, sample, project),
        project_id=project,
        task_id=task,
        sample=sample,
        priority=prio,
        max_attempts=max_attempts,
    )


def result(task: str = "t", cost: float = 0.0) -> SampleResult:
    return SampleResult(
        task_id=task,
        task_hash="h",
        sample=0,
        generator_model="m",
        code="c",
        scores=[],
        composite=1,
        cost_usd=cost,
    )


def test_key_depends_on_every_input() -> None:
    base = key()
    assert base == key()
    assert (
        len({base, key(task="u"), key(sample=1), key(project="q"), key(suite="s2"), key(stage=Stage.JUDGE)})
        == 6
    )


def test_submit_is_idempotent_and_done_jobs_never_rerun() -> None:
    q = JobQueue()
    first = q.submit(job())
    claimed = q.claim()
    assert claimed is first
    q.complete(first.key, result(cost=1.0))
    again = q.submit(job())  # resumed run resubmits everything
    assert again is first and again.state is State.DONE
    assert q.claim() is None
    q.complete(first.key, result(cost=1.0))  # duplicate completion
    assert q.spent("p") == 1.0


def test_priority_then_fifo() -> None:
    q = JobQueue()
    for j in [job("n1"), job("n2"), job("s1", prio=Priority.SMOKE)]:
        q.submit(j)
    assert [q.claim().task_id for _ in range(3)] == ["s1", "n1", "n2"]  # type: ignore[union-attr]


def test_per_project_concurrency_limit() -> None:
    q = JobQueue({("local", "a"): ProjectLimits(max_concurrent=1)})
    for j in [job("a1", project="a"), job("a2", project="a"), job("b1", project="b")]:
        q.submit(j)
    first, second = q.claim(), q.claim()
    assert (first.task_id, second.task_id) == ("a1", "b1")  # type: ignore[union-attr]
    assert q.claim() is None  # a2 waits for a1
    q.complete(first.key, result("a1"))  # type: ignore[union-attr]
    assert q.claim().task_id == "a2"  # type: ignore[union-attr]


def test_retry_then_fail() -> None:
    q = JobQueue()
    j = q.submit(job(max_attempts=2))
    for expected in (State.QUEUED, State.FAILED):
        claimed = q.claim()
        assert claimed is j
        q.fail(j.key, "boom")
        assert j.state is expected
    assert q.claim() is None and j.error == "boom"


def test_budget_stops_new_work_but_not_other_projects() -> None:
    q = JobQueue({("local", "a"): ProjectLimits(budget_usd=1.0)})
    for j in [job("a1", project="a"), job("a2", project="a"), job("b1", project="b")]:
        q.submit(j)
    a1 = q.claim()
    q.complete(a1.key, result("a1", cost=1.0))  # type: ignore[union-attr]
    assert q.claim().task_id == "b1"  # type: ignore[union-attr]
    assert q.claim() is None
    assert [j.task_id for j in q.blocked_by_budget("a")] == ["a2"]


def test_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        JobQueue().get("nope")


def test_recover_fails_a_job_that_keeps_killing_workers() -> None:
    q = JobQueue()
    j = q.submit(job(max_attempts=2))
    for expected in (State.QUEUED, State.FAILED):
        assert q.claim() is j
        assert q.recover() == 1 and j.state is expected  # simulated worker death each time
    assert q.claim() is None and "worker died" in j.error


def tjob(tenant: str, project: str, task: str) -> Job:
    return Job(
        key=job_key(project, "s1", task, 0, Stage.GRADE, "gen1", tenant), tenant_id=tenant, project_id=project, task_id=task,
        sample=0,
    )  # fmt: skip


def test_a_tenant_over_its_cap_waits_in_the_queue_and_other_tenants_are_not_held_up() -> None:
    roomy = ProjectLimits(max_concurrent=10)  # the projects allow more than the tenant does
    q = JobQueue(
        {("acme", "a"): roomy, ("acme", "b"): roomy, ("globex", "g"): roomy}, tenant_max_concurrent=3
    )
    for j in [
        tjob("acme", "a", "a1"),
        tjob("acme", "a", "a2"),
        tjob("acme", "b", "b1"),
        tjob("acme", "b", "b2"),
    ]:
        q.submit(j)
    q.submit(tjob("globex", "g", "g1"))  # submitted last, behind acme's whole backlog
    claimed = [q.claim() for _ in range(4)]
    assert [j.task_id for j in claimed if j] == [
        "a1",
        "a2",
        "b1",
        "g1",
    ]  # acme stops at 3 across its projects; globex runs
    assert q.claim() is None and all(
        j.state is State.QUEUED for j in q.jobs() if j.task_id == "b2"
    )  # waiting, not failed
    q.complete(claimed[0].key, result("a1"))  # type: ignore[union-attr]
    assert q.claim().task_id == "b2"  # type: ignore[union-attr]


def test_the_default_tenant_cap_is_twenty_and_a_cap_below_one_is_refused() -> None:
    roomy = {("acme", f"p{i}"): ProjectLimits(max_concurrent=10) for i in range(5)}
    q = JobQueue(roomy)
    for i in range(30):
        q.submit(tjob("acme", f"p{i % 5}", f"t{i}"))
    assert sum(q.claim() is not None for _ in range(30)) == 20
    with pytest.raises(ValueError, match="at least 1"):
        JobQueue(tenant_max_concurrent=0)


def test_submit_many_is_all_or_nothing_under_the_queue_limit() -> None:
    q = JobQueue()
    first = [Job(key=f"a{i}", tenant_id="t", project_id="p", task_id=f"a{i}", sample=0) for i in range(3)]
    assert len(q.submit_many(first, max_queued=4)) == 3
    more = [Job(key=f"b{i}", tenant_id="t", project_id="p", task_id=f"b{i}", sample=0) for i in range(2)]
    with pytest.raises(QueueFull):
        q.submit_many(more, max_queued=4)
    assert q.queued("t") == 3  # none of the refused batch got in
    assert len(q.submit_many(first, max_queued=4)) == 3  # already queued: not new, not refused
