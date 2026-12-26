"""The worker: claim queued jobs from the database and grade them in the sandbox."""

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psycopg

from evalry.agent.remote import RemoteAgent
from evalry.cli.common import ISOLATION_HELP, Subparsers
from evalry.datasets.heldout import HeldOutTasks
from evalry.gates.attestation import WorkerSigner, check_worker_id, new_keypair
from evalry.generation.base import FakeGenerator, Generator
from evalry.generation.remote import RemoteGenerator
from evalry.graders.python_tests import DEFAULT_ISOLATION
from evalry.judge.remote import RemoteJudge
from evalry.runner.k8s import K8sConfigError, backend_name
from evalry.runner.k8s import load_settings as load_k8s_settings
from evalry.runner.nodecheck import run_node_checks
from evalry.runner.sandbox import reap_orphans
from evalry.scheduler.jobs import DEFAULT_TENANT_CONCURRENCY, Job
from evalry.scheduler.worker import sandbox_executor, work
from evalry.schemas import Task
from evalry.storage.objects import objects_from_env
from evalry.storage.pgjobs import PostgresJobQueue
from evalry.storage.pgstore import PostgresBackend, UnsafeConnection
from evalry.tasks.repo import Files, RepoError, read_snapshot


def register(sub: Subparsers) -> None:
    wk = sub.add_parser(
        "worker",
        help="claim queued jobs from the database and grade them; reads EVALRY_DB_WORKER_DSN (the evalry_worker role)",
    )
    wk.add_argument(
        "--generator-url",
        help="generator service base URL (https; token from EVALRY_GEN_TOKEN): the real provider path",
    )
    wk.add_argument(
        "--judge-url",
        help="judge service base URL (https; token from EVALRY_JUDGE_TOKEN); judges solutions that pass every grader",
    )
    wk.add_argument(
        "--judge-weight",
        type=float,
        default=0.0,
        help="weight of the judge score in the composite; 0 keeps it advisory (use >0 only for a calibrated judge)",
    )
    wk.add_argument(
        "--replies",
        type=Path,
        help='JSON {"task_id": ["reply", ...]}; scripted fake generator (offline tests, local runs)',
    )
    wk.add_argument("--workers", type=int, default=1, help="jobs in flight at once in this process")
    wk.add_argument(
        "--tenant-max-concurrent",
        type=int,
        default=DEFAULT_TENANT_CONCURRENCY,
        help="most jobs one tenant may have running at once across every worker; over it, its jobs wait in the queue",
    )
    wk.add_argument("--timeout", type=float, default=10)
    wk.add_argument(
        "--isolation", choices=["rpc", "inprocess"], default=DEFAULT_ISOLATION, help=ISOLATION_HELP
    )
    wk.add_argument(
        "--require-node-check",
        action="store_true",
        help="refuse to start unless the node-check has no failures",
    )
    wk.add_argument("--once", action="store_true", help="exit when no job is runnable instead of polling")
    wk.add_argument("--poll", type=float, default=2.0, help="seconds to wait when the queue is empty")
    wk.set_defaults(handler=worker)
    kg = sub.add_parser(
        "worker-keygen",
        help="make an Ed25519 key for one worker: the private key stays on the worker, a tenant admin registers the public key (worker-key-add)",
    )
    kg.add_argument(
        "worker_id",
        help="1 to 64 letters, digits, dots, dashes or underscores; the id the worker signs under (EVALRY_WORKER_ID)",
    )
    kg.add_argument(
        "--private-out", type=Path, required=True, help="where the worker keeps its private key (mode 0600)"
    )
    kg.add_argument(
        "--public-out",
        type=Path,
        required=True,
        help="where to write the public key to register with worker-key-add",
    )
    kg.set_defaults(handler=worker_keygen)


def worker_keygen(args: argparse.Namespace) -> int:
    """Exit 0 when both files were written, 2 on bad input. Refuses to overwrite: replacing a key silently would orphan the
    results the old one signed."""
    try:
        check_worker_id(args.worker_id)
        for path in (args.private_out, args.public_out):
            if path.exists():
                raise ValueError(f"{path} already exists. Rotate by making a key for a new worker id.")
        private, public = new_keypair()
        fd = os.open(args.private_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(private)
        args.public_out.write_bytes(public)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"wrote {args.private_out} (keep on the worker) and {args.public_out}. Register it with: "
        f"evalry worker-key-add {args.worker_id} --api URL --public-key {args.public_out}"
    )
    return 0


def worker(args: argparse.Namespace) -> int:
    """Exit 0 on a clean stop, 2 on bad configuration. The DSN holds a password, so it comes from the environment."""
    dsn = os.environ.get("EVALRY_DB_WORKER_DSN")
    if not dsn:
        print("error: set EVALRY_DB_WORKER_DSN to the evalry_worker connection string.", file=sys.stderr)
        return 2
    if bool(args.generator_url) == bool(args.replies):
        print(
            "error: give exactly one of --generator-url (real provider) or --replies (scripted fake).",
            file=sys.stderr,
        )
        return 2
    token = os.environ.get("EVALRY_GEN_TOKEN", "")
    if args.generator_url and not token:
        print("error: set EVALRY_GEN_TOKEN to the generator service token.", file=sys.stderr)
        return 2
    try:  # a half-configured isolation backend must stop the worker before it claims a job, not fail each job
        if backend_name(os.environ) == "kubernetes":
            load_k8s_settings(os.environ)
            if args.require_node_check:
                print(
                    "error: --require-node-check checks a Docker node and does not apply to the Kubernetes runner; "
                    "the sandbox namespace's admission policy is its equivalent. Drop the flag.",
                    file=sys.stderr,
                )
                return 2
    except K8sConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.require_node_check:
        failed = [c for c in run_node_checks() if c.status == "fail"]
        if failed:
            print(
                "error: this node does not meet the sandbox requirements:\n"
                + "\n".join(f"  {c.id} {c.what}: {c.detail}" for c in failed),
                file=sys.stderr,
            )
            return 2
    judge_token = os.environ.get("EVALRY_JUDGE_TOKEN", "")
    if args.judge_url and not judge_token:
        print("error: set EVALRY_JUDGE_TOKEN to the judge service token.", file=sys.stderr)
        return 2
    if args.tenant_max_concurrent < 1:
        print("error: --tenant-max-concurrent must be at least 1.", file=sys.stderr)
        return 2
    if args.judge_weight < 0:
        print("error: --judge-weight must be 0 or more.", file=sys.stderr)
        return 2
    signer = None
    key_file = os.environ.get("EVALRY_WORKER_KEY_FILE")
    if (
        key_file
    ):  # attests the held-out results this worker grades; the API must have this worker's public key
        try:
            signer = WorkerSigner(os.environ.get("EVALRY_WORKER_ID", ""), Path(key_file).read_bytes())
        except (OSError, ValueError) as e:
            print(
                f"error: worker key: {e} Set EVALRY_WORKER_ID and EVALRY_WORKER_KEY_FILE (evalry worker-keygen).",
                file=sys.stderr,
            )
            return 2
    try:
        replies = json.loads(args.replies.read_text()) if args.replies else {}
        queue = PostgresJobQueue(dsn, tenant_max_concurrent=args.tenant_max_concurrent)
        backend = PostgresBackend(dsn)  # reads held-out items, which only worker roles can
        make_generator: Callable[[Task, int], Generator] = (
            (lambda t, i: RemoteGenerator(args.generator_url, token, sensitivity=t.sensitivity))
            if args.generator_url
            else (lambda t, i: FakeGenerator(replies.get(t.id, [])[i : i + 1]))
        )
    except (OSError, ValueError, psycopg.Error, UnsafeConnection) as e:
        print(
            f"error: {type(e).__name__}: {e}" if isinstance(e, UnsafeConnection) else f"error: {e}",
            file=sys.stderr,
        )
        return 2
    suites: dict[
        tuple[str, str, str], dict[str, Task]
    ] = {}  # suite versions are immutable, so caching them is safe

    held_out = HeldOutTasks(backend)

    def task_for(job: Job) -> Task:
        if job.held_out:  # read by this worker only, checked against the hash the run declared
            assert job.dataset, "a held-out job always carries its dataset"
            return held_out.get(job.tenant_id, job.project_id, job.dataset, job.task_id)
        scope = (job.tenant_id, job.project_id, job.suite_version)
        if scope not in suites:
            suites[scope] = {t.id: t for t in queue.suite_tasks(*scope)}
        return suites[scope][job.task_id]

    objects = objects_from_env(os.environ)
    snapshots: dict[
        str, Files
    ] = {}  # snapshots are pinned by digest, so caching one for the worker's life is safe

    def snapshot_for(job: Job, task: Task) -> Files:
        assert task.repo
        if task.repo.snapshot not in snapshots:
            data = objects.get(job.tenant_id, job.project_id, task.repo.snapshot) if objects else None
            if data is None:
                raise RepoError(
                    f"Snapshot {task.repo.snapshot[:12]}... is not in object storage for this project. Store it with "
                    "evalry snapshot, and give the worker EVALRY_OBJECT_DIR or the EVALRY_S3_* settings."
                )
            snapshots[task.repo.snapshot] = read_snapshot(data, task.repo.snapshot)
        return snapshots[task.repo.snapshot]

    execute = sandbox_executor(
        make_generator,
        timeout_s=args.timeout,
        isolation=args.isolation,
        judge_for=(lambda t: RemoteJudge(args.judge_url, judge_token, sensitivity=t.sensitivity))
        if args.judge_url
        else None,
        judge_weight=args.judge_weight,
        snapshot_for=snapshot_for,
        agent_for=(lambda t: RemoteAgent(args.generator_url, token, sensitivity=t.sensitivity))
        if args.generator_url
        else None,
    )
    try:
        reap_orphans()  # a worker that died earlier may have left containers behind
        while True:
            done = work(queue, task_for, execute, workers=args.workers, signer=signer)
            if args.once:
                return 0
            if done == 0:
                reap_orphans()  # idle is a cheap moment to look
                time.sleep(args.poll)
    except KeyboardInterrupt:
        return 0
    finally:
        queue.close()
        backend.close()
