"""Queued runs: turn a request into jobs, and turn finished jobs into an immutable run record."""

import hashlib
from collections import Counter
from datetime import UTC, datetime

from evalry.access import Action, Conflict, NotFound, QuotaExceeded, ScopedStore
from evalry.api.core.deps import AppContext
from evalry.api.schemas.runs import RunRequest, RunStatus
from evalry.scheduler.jobs import Job, JobStore, Priority, QueueFull, State
from evalry.scheduler.worker import collect, submit_run
from evalry.schemas import DatasetRef, RunRecord


def import_run(scope: ScopedStore, project_id: str, record: RunRecord) -> None:
    """Store an uploaded run. A dataset it claims must be a real, approved version with the hash the claim carries: the platform
    cannot prove the run used it (it did not run it), but it never records a claim about a dataset that does not exist."""
    if record.held_out:
        raise Conflict(
            "An uploaded run cannot carry held-out coverage: only a worker that read the held-out items can vouch for it. "
            "Request the run from a suite built with the held_out split instead."
        )
    if record.dataset:
        d = record.dataset
        if scope.require_approved_dataset(project_id, d.dataset_id, d.version) != d.content_hash:
            raise Conflict(
                f"The run claims dataset {d.dataset_id!r} version {d.version!r} with a content hash that is not the approved "
                "one. Copy the hash from the dataset version, or run without a dataset."
            )
    # Whatever the body says, an uploaded run was not graded by the platform: it is history, never a baseline.
    scope.put_run(project_id, record.model_copy(update={"platform_graded": False}))


def request_run(
    scope: ScopedStore, ctx: AppContext, project_id: str, body: RunRequest
) -> dict[str, str | int]:
    """Queue a run of a stored suite version for a worker. The run id comes from the tenant, project, suite and generator name,
    so asking again for the same run queues nothing twice and a recorded run is never overwritten."""
    scope.require(project_id, Action.SUBMIT)
    tasks = scope.get_suite(project_id, body.suite_version)
    generator_hash = hashlib.sha256(body.generator.encode()).hexdigest()
    source = scope.get_suite_source(project_id, body.suite_version)
    dataset = DatasetRef(**source.model_dump(exclude={"held_out"})) if source else None
    held_ids: list[str] = []
    if (
        source and dataset
    ):  # the suite was built from it: it must still be approved, with the hash the suite recorded
        now = scope.require_approved_dataset(project_id, dataset.dataset_id, dataset.version)
        if now != dataset.content_hash:
            raise Conflict(
                f"Suite {body.suite_version!r} was built from dataset {dataset.dataset_id!r} version {dataset.version!r}, "
                "which is now approved with different content. Build a new suite from the current version."
            )
        if source.held_out:
            held_ids = scope.held_out_task_ids(project_id, dataset.dataset_id, dataset.version)
    want = body.dataset
    if want and (not dataset or (want.dataset_id, want.version) != (dataset.dataset_id, dataset.version)):
        raise Conflict(
            f"Suite {body.suite_version!r} was not built from dataset {want.dataset_id!r} version {want.version!r}, so a "
            "run of it cannot declare that dataset. Create a suite from the dataset (PUT .../suites/{version}/from-dataset), "
            "or leave `dataset` out."
        )
    # A run on a dataset is a different run from the same suite without one, so its id includes the dataset (ids without one are unchanged).
    declared = f"/{dataset.dataset_id}@{dataset.version}#{dataset.content_hash}" if dataset else ""
    run_id = hashlib.sha256(
        f"{scope.tenant_id}/{project_id}/{body.suite_version}/{generator_hash}{declared}".encode()
    ).hexdigest()[:32]
    if run_id in scope.list_runs(project_id):
        raise Conflict(
            f"Run {run_id!r} for suite {body.suite_version!r} and generator {body.generator!r} is already recorded and "
            "immutable. Use a different generator name to run it again."
        )
    queue = ctx.queue_for(scope.tenant_id)
    quota = scope.tenant_quota()
    max_queued = quota.max_queued if quota else None
    if max_queued is not None:  # a cheap early refusal; submit_many below is what enforces it atomically
        _check_queue_room(queue.queued(scope.tenant_id), len(tasks) * body.samples, max_queued)
    if quota and quota.max_monthly_spend_usd is not None:
        spent = scope.tenant_spend_this_month(datetime.now(UTC))
        if spent >= quota.max_monthly_spend_usd:
            raise QuotaExceeded(
                f"Your tenant has spent ${spent:.2f} this month, at its limit of ${quota.max_monthly_spend_usd:.2f}. "
                "Wait for the month to roll over (UTC) or ask your platform operator to raise the limit."
            )
    try:
        jobs = submit_run(
            queue, tasks, project_id=project_id, suite_version=body.suite_version,
            generator_hash=generator_hash, samples=body.samples, priority=Priority[body.priority.upper()],
            audit=ctx.audit, actor=scope.subject, tenant_id=scope.tenant_id, run_id=run_id,
            dataset=dataset, held_out_ids=held_ids, max_queued=max_queued,
        )  # fmt: skip
    except QueueFull as e:  # another request filled the queue between the early check and the insert
        _check_queue_room(e.waiting, e.wanted, e.limit)
        raise
    return {"run_id": run_id, "jobs": len(jobs)}


def _check_queue_room(waiting: int, wanted: int, limit: int) -> None:
    if waiting + wanted > limit:
        raise QuotaExceeded(
            f"This run adds {wanted} jobs to the {waiting} already waiting, over your tenant's limit of {limit} "
            "queued jobs. Wait for queued jobs to finish, run fewer samples, or ask your platform operator to raise the limit."
        )


def run_status(scope: ScopedStore, ctx: AppContext, project_id: str, run_id: str) -> RunStatus:
    """Progress of a queued run. Once every job is done this records the immutable run (author or higher, as workers
    cannot write runs); polling again is harmless. shortcut: ``started_at`` is the time of recording, not of submission."""
    scope.require(project_id, Action.SUBMIT)
    queue = ctx.queue_for(scope.tenant_id)
    jobs = [j for j in queue.run_jobs(run_id) if j.project_id == project_id]
    if not jobs:
        raise NotFound(f"Run request {run_id!r} was not found in project {project_id!r}.")
    counts = Counter(j.state.value for j in jobs)
    if counts[State.FAILED] and not counts[State.QUEUED] and not counts[State.RUNNING]:
        first = next(j for j in jobs if j.state is State.FAILED)
        return RunStatus(
            run_id=run_id,
            state="failed",
            jobs=dict(counts),
            error=f"{first.task_id}#{first.sample}: {first.error}",
        )
    if counts[State.DONE] < len(jobs):
        return RunStatus(run_id=run_id, state="running", jobs=dict(counts))
    if run_id not in scope.list_runs(project_id):
        scope.put_run(project_id, _record(queue, jobs, run_id))
    return RunStatus(run_id=run_id, state="done", jobs=dict(counts), recorded=True)


def _record(queue: JobStore, jobs: list[Job], run_id: str) -> RunRecord:
    jobs = sorted(jobs, key=lambda j: (j.task_id, j.sample))
    record = collect(
        queue, jobs, run_id=run_id, suite_version=jobs[0].suite_version, started_at=datetime.now(UTC),
        dataset=jobs[0].dataset,
    )  # fmt: skip
    return record.model_copy(
        update={"platform_graded": True}
    )  # assembled here from the workers' results, not uploaded
