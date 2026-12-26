"""Worker loop and run submission on top of the job queue (plan §7)."""

import contextvars
import hashlib
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from logquill import bind_context

from evalry.agent.loop import AgentModel
from evalry.audit.chain import AuditLog
from evalry.gates.attestation import WorkerSigner
from evalry.generation.base import Generator
from evalry.graders.cache import GradeCache
from evalry.graders.python_tests import DEFAULT_ISOLATION, Isolation
from evalry.judge.base import Judge
from evalry.log import get_logger
from evalry.scheduler.engine import run_sample
from evalry.scheduler.jobs import Job, JobStore, Priority, Stage, State, job_key
from evalry.schemas import DatasetRef, RunRecord, SampleResult, Task
from evalry.tasks.repo import Files

log = get_logger("worker")

Executor = Callable[[Job, Task], SampleResult]
TaskSource = (
    Mapping[str, Task] | Callable[[Job], Task]
)  # by task id, or looked up per job (a worker serves many suites)


def task_hash(task: Task) -> str:
    return hashlib.sha256(task.model_dump_json().encode()).hexdigest()


def submit_run(
    queue: JobStore,
    tasks: list[Task],
    *,
    project_id: str,
    suite_version: str,
    generator_hash: str,
    samples: int,
    priority: Priority = Priority.NIGHTLY,
    audit: AuditLog | None = None,
    actor: str = "unknown",
    tenant_id: str = "local",
    run_id: str = "",
    dataset: DatasetRef | None = None,
    held_out_ids: list[str] | None = None,
    max_queued: int | None = None,
) -> list[Job]:
    """Enqueue task x sample jobs. Safe to call again for the same run: existing keys are returned, not duplicated.

    ``max_queued`` is the tenant's queue limit: the run goes in whole or raises ``QueueFull`` with nothing queued. The audit
    entry is written first, so a refused run leaves a ``run.submitted`` entry for jobs that never queued.

    ``held_out_ids`` are held-out dataset items, which this side cannot read: it queues a job for each by id, and the worker
    that claims it reads the item itself. They need the ``dataset`` they belong to, whose hash is part of every job key."""
    held = held_out_ids or []
    if held and dataset is None:
        raise ValueError("Held-out jobs need the dataset they belong to.")
    if audit:
        audit.append(
            actor,
            "run.submitted",
            f"{project_id}/{suite_version}",
            source="worker",
            tenant_id=tenant_id if tenant_id != "local" else None,
            project_id=project_id,
            details={
                "tasks": str(len(tasks) + len(held)),
                "held_out": str(len(held)),
                "samples": str(samples),
                "priority": priority.name,
            },
        )
    # (task id, what the key hashes for it, is it held out). A held-out id cannot collide with a task hash: it has a colon.
    entries = [(t.id, task_hash(t), False) for t in tasks] + [(h, f"held_out:{h}", True) for h in held]
    return queue.submit_many(
        [
            Job(
                key=job_key(
                    project_id, suite_version, key_input, i, Stage.GRADE, generator_hash, tenant_id, dataset
                ),
                tenant_id=tenant_id,
                project_id=project_id,
                task_id=task_id,
                run_id=run_id,
                suite_version=suite_version,
                dataset=dataset,
                held_out=is_held_out,
                sample=i,
                priority=priority,
            )
            for task_id, key_input, is_held_out in entries
            for i in range(samples)
        ],
        max_queued=max_queued,
    )


def sandbox_executor(
    make_generator: Callable[[Task, int], Generator],
    *,
    timeout_s: float = 10,
    cache: GradeCache | None = None,
    isolation: Isolation = DEFAULT_ISOLATION,
    judge_for: Callable[[Task], Judge] | None = None,
    judge_weight: float = 0.0,
    snapshot_for: Callable[[Job, Task], Files] | None = None,
    agent_for: Callable[[Task], AgentModel] | None = None,
) -> Executor:
    """Executor that generates then grades in the sandbox. The generator is built per job, so job order cannot matter."""

    def execute(job: Job, task: Task) -> SampleResult:
        return run_sample(
            task,
            make_generator(task, job.sample),
            job.sample,
            timeout_s=timeout_s,
            cache=cache,
            isolation=isolation,
            judge=judge_for(task) if judge_for else None,
            judge_weight=judge_weight,
            snapshot=snapshot_for(job, task) if snapshot_for and task.tier >= 3 else None,
            agent=agent_for(task) if agent_for and task.tier == 4 else None,
        )

    return execute


WITHHELD = "withheld: held-out item"


def withhold_evidence(result: SampleResult) -> SampleResult:
    """A held-out result keeps its scores but not the graders' evidence: a failing test's output quotes the hidden test, and a
    run record is readable by everyone on the project. The generated code stays; it is the candidate's, not the item's."""
    return result.model_copy(
        update={
            "scores": [
                s.model_copy(update={"evidence": WITHHELD if s.evidence else ""}) for s in result.scores
            ]
        }
    )


def _audit(audit: AuditLog | None, job: Job, action: str, details: dict[str, str]) -> None:
    if audit:
        audit.append(
            "worker",
            action,
            job.key,
            source="worker",
            tenant_id=job.tenant_id if job.tenant_id != "local" else None,
            project_id=job.project_id,
            details={"task_id": job.task_id, **details},
        )


class _Budget:
    """Shared ``max_jobs`` allowance across worker threads."""

    def __init__(self, total: int | None) -> None:
        self._left = total
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self._left is None:
                return True
            if self._left <= 0:
                return False
            self._left -= 1
            return True

    def give_back(self) -> None:
        with self._lock:
            if self._left is not None:
                self._left += 1


def _attest(signer: WorkerSigner | None, job: Job, result: SampleResult) -> SampleResult:
    """Sign a held-out result as the worker that graded it. Other results, and workers with no key, are left as they are."""
    if signer is None or not job.held_out:
        return result
    assert job.dataset, "a held-out job always carries its dataset"
    return signer.sign(result, run_id=job.run_id, dataset=job.dataset)


def _loop(
    queue: JobStore,
    tasks: TaskSource,
    execute: Executor,
    audit: AuditLog | None,
    limit: _Budget,
    signer: WorkerSigner | None = None,
) -> int:
    done = 0
    while limit.take():
        job = queue.claim()
        if job is None:
            limit.give_back()
            if queue.running() == 0:
                break  # nothing runnable and nothing in flight that could requeue: the run is as done as it gets
            time.sleep(0.02)
            continue
        try:
            task = tasks(job) if callable(tasks) else tasks[job.task_id]
            # Local runs bind these in run_suite already; only queued jobs carry their own.
            with bind_context(
                **{k: v for k, v in (("run_id", job.run_id), ("suite_version", job.suite_version)) if v}
            ):
                result = (
                    _attest(signer, job, withhold_evidence(execute(job, task)))
                    if job.held_out
                    else execute(job, task)
                )
        except Exception as e:  # noqa: BLE001 (any job error must be recorded, not crash the worker)
            log.error(
                "job failed",
                job_id=job.key,
                task_id=job.task_id,
                attempt=job.attempts,
                error=type(e).__name__,
            )
            # A held-out failure may quote the hidden tests, and run status shows this to the project: say only what kind it was.
            queue.fail(job.key, type(e).__name__ if job.held_out else f"{type(e).__name__}: {e}")
            _audit(audit, job, "job.failed", {"attempt": str(job.attempts), "error": type(e).__name__})
        else:
            queue.complete(job.key, result)
            _audit(
                audit,
                job,
                "job.completed",
                {"cost_usd": f"{result.cost_usd:.6f}", "composite": f"{result.composite:.4f}"},
            )
        done += 1
    return done


def work(
    queue: JobStore,
    tasks: TaskSource,
    execute: Executor,
    *,
    max_jobs: int | None = None,
    audit: AuditLog | None = None,
    workers: int = 1,
    signer: WorkerSigner | None = None,
) -> int:
    """Claim and run jobs until none are runnable (or ``max_jobs``). Returns jobs executed.

    A ``signer`` attests every held-out result this worker grades; the gate counts only attested ones once it has a registry.

    ``workers`` threads share the queue; the queue's per-project concurrency limit still caps how many run at once, so more
    workers than the limit just wait. Threads suffice because each job spends its time waiting on a Docker subprocess.

    Only ``Exception`` is caught: a job that raises is retried or failed by the queue. A hard stop (KeyboardInterrupt,
    process kill) leaves the job RUNNING on purpose; ``recover`` requeues it on the next start.
    """
    if workers < 1:
        raise ValueError("workers must be at least 1.")
    limit = _Budget(max_jobs)
    if workers == 1:
        return _loop(queue, tasks, execute, audit, limit, signer)
    # Threads do not inherit contextvars, so each gets its own copy: log records keep run_id and suite_version.
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="evalry-worker") as pool:
        futures = [
            pool.submit(contextvars.copy_context().run, _loop, queue, tasks, execute, audit, limit, signer)
            for _ in range(workers)
        ]
        return sum(f.result() for f in futures)


def collect(
    queue: JobStore,
    jobs: list[Job],
    *,
    run_id: str,
    suite_version: str,
    started_at: datetime,
    dataset: DatasetRef | None = None,
) -> RunRecord:
    """Assemble the run record from finished jobs. Failed or unfinished jobs are an error, never silently dropped."""
    pending = [j for j in jobs if j.state is not State.DONE]
    if pending:
        detail = ", ".join(f"{j.task_id}#{j.sample}={j.state.value}" for j in pending[:5])
        if pending[0].error:
            detail += f"; first error: {pending[0].error}"
        raise ValueError(
            f"{len(pending)} of {len(jobs)} jobs are not done ({detail}). Resume the run or inspect the errors."
        )
    results = [j.result for j in jobs if j.result is not None]
    held_out = sorted({j.task_id for j in jobs if j.held_out})
    return RunRecord(
        run_id=run_id, suite_version=suite_version, started_at=started_at, results=results, dataset=dataset,
        held_out=held_out,
    )  # fmt: skip
