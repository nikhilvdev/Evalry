"""Job model and in-process queue (plan §7). One job per task x sample x stage, keyed by its inputs.

Idempotent by construction: submitting a job whose key already exists returns the existing job, and a finished job is never
executed or charged twice. This in-memory queue is single process; ``evalry.storage.pgjobs.PostgresJobQueue`` implements the
same ``JobStore`` methods durably and across workers.
"""

import hashlib
import json
import threading
from enum import IntEnum, StrEnum
from itertools import count
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from evalry.schemas import DatasetRef, SampleResult


class Priority(IntEnum):
    """Lower runs first: pull-request smoke runs ahead of nightly suites."""

    SMOKE = 0
    NIGHTLY = 1


class Stage(StrEnum):
    GENERATE = "generate"
    GRADE = "grade"
    JUDGE = "judge"


class State(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


def job_key(
    project_id: str,
    suite_version: str,
    task_hash: str,
    sample: int,
    stage: Stage,
    generator_hash: str,
    tenant_id: str = "local",
    dataset: DatasetRef | None = None,
) -> str:
    """Same inputs, same key. Anything that can change the result belongs here, including the tenant. A declared dataset is
    part of the key too, or two runs of one suite on different datasets would share jobs and one would get none. A run with no
    dataset hashes exactly as before."""
    parts: list[object] = [
        tenant_id,
        project_id,
        suite_version,
        task_hash,
        sample,
        stage.value,
        generator_hash,
    ]
    if dataset:
        parts.append([dataset.dataset_id, dataset.version, dataset.content_hash])
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    tenant_id: str = "local"
    project_id: str
    task_id: str
    run_id: str = ""  # which run assembles this job's result; empty for local runs
    suite_version: str = ""  # where a worker finds the task, since the job row holds only its id
    held_out: bool = False  # a held-out dataset item: only a worker reads it, and its results are redacted
    dataset: DatasetRef | None = (
        None  # the approved dataset the run declared; every job of a run carries the same one
    )
    sample: int = Field(ge=0)
    stage: Stage = Stage.GRADE
    priority: Priority = Priority.NIGHTLY
    state: State = State.QUEUED
    attempts: int = 0
    max_attempts: int = Field(default=3, ge=1)
    error: str = ""
    result: SampleResult | None = None


class ProjectLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_concurrent: int = Field(default=4, ge=1)
    budget_usd: float = Field(default=float("inf"), ge=0)


DEFAULT_TENANT_CONCURRENCY = 20
"""Jobs one tenant may have running at once, across all its projects. Over it, jobs wait in the queue; nothing is rejected."""


class QueueFull(Exception):
    """A submission would push a tenant's waiting jobs past its queue limit."""

    def __init__(self, waiting: int, wanted: int, limit: int) -> None:
        super().__init__(f"{wanted} new jobs on top of {waiting} waiting exceeds the limit of {limit}")
        self.waiting, self.wanted, self.limit = waiting, wanted, limit


class JobStore(Protocol):
    """What the worker needs from a queue: ``JobQueue`` (in-process) or ``PostgresJobQueue`` (durable, many workers)."""

    def submit(self, job: Job) -> Job: ...
    def submit_many(self, jobs: list[Job], *, max_queued: int | None = None) -> list[Job]:
        """Submit all of ``jobs`` or none: with ``max_queued``, raise ``QueueFull`` when the tenant's waiting jobs plus the
        new ones would pass it. The count and the insert are one atomic step, so concurrent requests cannot both fit."""
        ...

    def claim(self) -> Job | None: ...
    def complete(self, key: str, result: SampleResult) -> None: ...
    def fail(self, key: str, error: str) -> None: ...
    def recover(self) -> int: ...
    def running(self) -> int: ...
    def jobs(self) -> list[Job]: ...
    def get(self, key: str) -> Job: ...
    def run_jobs(self, run_id: str) -> list[Job]: ...
    def spent(self, project_id: str, tenant_id: str = "local") -> float: ...
    def blocked_by_budget(self, project_id: str, tenant_id: str = "local") -> list[Job]: ...
    def queued(self, tenant_id: str) -> int:
        """Jobs of this tenant waiting to run, for the queue-depth quota."""
        ...


class JobQueue:
    def __init__(
        self,
        limits: dict[tuple[str, str], ProjectLimits] | None = None,
        *,
        tenant_max_concurrent: int = DEFAULT_TENANT_CONCURRENCY,
        tenant_caps: dict[str, int] | None = None,
    ) -> None:
        """``limits`` is keyed by (tenant_id, project_id); a scope without an entry gets the defaults. A tenant never has more
        than ``tenant_max_concurrent`` jobs running, whatever its projects allow, unless ``tenant_caps`` gives it its own cap."""
        if tenant_max_concurrent < 1:
            raise ValueError(
                "tenant_max_concurrent must be at least 1, or no job of any tenant could ever run."
            )
        self._tenant_max = tenant_max_concurrent
        self._tenant_caps = tenant_caps or {}
        self._jobs: dict[str, Job] = {}
        self._order: dict[str, int] = {}  # submission order, so equal priorities run FIFO
        self._seq = count()
        self._limits = limits or {}
        self._spent: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _scope(job: Job) -> tuple[str, str]:
        return (job.tenant_id, job.project_id)

    def _limit(self, scope: tuple[str, str]) -> ProjectLimits:
        return self._limits.get(scope, ProjectLimits())

    def submit(self, job: Job) -> Job:
        """Idempotent: an existing key returns the stored job untouched, whatever its state."""
        with self._lock:
            if existing := self._jobs.get(job.key):
                return existing
            self._jobs[job.key] = job
            self._order[job.key] = next(self._seq)
            return job

    def submit_many(self, jobs: list[Job], *, max_queued: int | None = None) -> list[Job]:
        with self._lock:
            new = {j.key: j for j in jobs if j.key not in self._jobs}
            if max_queued is not None and new:
                tenant = next(iter(new.values())).tenant_id  # one run is one tenant
                waiting = sum(j.tenant_id == tenant and j.state is State.QUEUED for j in self._jobs.values())
                if waiting + len(new) > max_queued:
                    raise QueueFull(waiting, len(new), max_queued)
            for key, j in new.items():
                self._jobs[key] = j
                self._order[key] = next(self._seq)
            return [self._jobs[j.key] for j in jobs]

    def claim(self) -> Job | None:
        """Next runnable job: best priority first, FIFO within it, skipping projects at their concurrency or budget limit and
        tenants at their own cap (their jobs stay queued, and another tenant's jobs are not held up)."""
        with self._lock:
            running: dict[tuple[str, str], int] = {}
            tenant_running: dict[str, int] = {}
            for j in self._jobs.values():
                if j.state is State.RUNNING:
                    running[self._scope(j)] = running.get(self._scope(j), 0) + 1
                    tenant_running[j.tenant_id] = tenant_running.get(j.tenant_id, 0) + 1
            queued = sorted(
                (j for j in self._jobs.values() if j.state is State.QUEUED),
                key=lambda j: (j.priority, self._order[j.key]),
            )
            for j in queued:
                scope = self._scope(j)
                lim = self._limit(scope)
                if running.get(scope, 0) >= lim.max_concurrent:
                    continue
                if tenant_running.get(j.tenant_id, 0) >= self._tenant_caps.get(j.tenant_id, self._tenant_max):
                    continue
                if self._spent.get(scope, 0.0) >= lim.budget_usd:
                    continue
                j.state = State.RUNNING
                j.attempts += 1
                return j
            return None

    def complete(self, key: str, result: SampleResult) -> None:
        with self._lock:
            j = self._jobs[key]
            if j.state is State.DONE:  # a duplicate completion must not charge twice
                return
            j.state, j.result, j.error = State.DONE, result, ""
            self._spent[self._scope(j)] = self._spent.get(self._scope(j), 0.0) + result.cost_usd

    def fail(self, key: str, error: str) -> None:
        """Requeue until ``max_attempts`` is used up, then mark failed so the run can report it."""
        with self._lock:
            j = self._jobs[key]
            j.error = error
            j.state = State.QUEUED if j.attempts < j.max_attempts else State.FAILED

    def recover(self) -> int:
        """Startup recovery: jobs left RUNNING by a crashed worker go back to the queue. Returns how many.

        A job that already used its attempts is failed instead, so one that kills every worker cannot loop forever.
        Call only when no other worker is live; multiple workers need leases with heartbeats (phase 2, durable store).
        """
        with self._lock:
            stuck = [j for j in self._jobs.values() if j.state is State.RUNNING]
            for j in stuck:
                j.state = State.QUEUED if j.attempts < j.max_attempts else State.FAILED
                j.error = j.error or "worker died while running this job"
            return len(stuck)

    def queued(self, tenant_id: str) -> int:
        with self._lock:
            return sum(j.tenant_id == tenant_id and j.state is State.QUEUED for j in self._jobs.values())

    def running(self) -> int:
        with self._lock:
            return sum(j.state is State.RUNNING for j in self._jobs.values())

    def jobs(self) -> list[Job]:
        with self._lock:
            return list(self._jobs.values())

    def get(self, key: str) -> Job:
        with self._lock:
            return self._jobs[key]

    def run_jobs(self, run_id: str) -> list[Job]:
        with self._lock:
            return [j for j in self._jobs.values() if j.run_id == run_id]

    def spent(self, project_id: str, tenant_id: str = "local") -> float:
        with self._lock:
            return self._spent.get((tenant_id, project_id), 0.0)

    def blocked_by_budget(self, project_id: str, tenant_id: str = "local") -> list[Job]:
        """Queued jobs of a project that is at its budget: they will never run, so report them rather than wait."""
        with self._lock:
            scope = (tenant_id, project_id)
            if self._spent.get(scope, 0.0) < self._limit(scope).budget_usd:
                return []
            return [j for j in self._jobs.values() if self._scope(j) == scope and j.state is State.QUEUED]
