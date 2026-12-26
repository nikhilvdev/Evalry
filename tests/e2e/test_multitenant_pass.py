"""A multi-tenant pass through separate processes: a real API server, two workers on scoped database logins, real PostgreSQL.

The unit tests exercise each layer in one process. This runs the deployed shape: the API as its own process (dev mode, so a
throwaway key and an object directory stand in for the identity provider and S3), one worker process per tenant, each connecting
as that tenant's own database role, and every request over HTTP. Grading uses the real sandbox, so Docker is needed.
Fake model replies keep it offline and free (CLAUDE.md: fake providers for end-to-end tests).
"""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from evalry.audit.chain import AuditLog
from evalry.schemas import Task
from evalry.storage.pgstore import PostgresAuditSink, PostgresBackend
from tests.conftest import PgDb

ISS, AUD = "https://issuer.test", "evalry-api"
ADMINS = {"acme": "alice", "globex": "gina"}
# Same project id and suite version in both tenants, different content: path confusion would show as the wrong tenant's task.
TASKS = {
    "acme": ("double", "def double(n):\n    return n * 2", "assert double(2) == 4\nassert double(0) == 0"),
    "globex": ("triple", "def triple(n):\n    return n * 3", "assert triple(2) == 6\nassert triple(0) == 0"),
}
CLI = "import sys; from evalry.cli import main; sys.exit(main(sys.argv[1:]))"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Stack:
    def __init__(self, db: PgDb, tmp: Path) -> None:
        self.db, self.tmp = db, tmp
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        (tmp / "issuer.pem").write_bytes(
            self.key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.procs: list[subprocess.Popen[bytes]] = []
        self.base_env = {k: v for k, v in os.environ.items() if not k.startswith("EVALRY_")}
        self.env = self.base_env | {
            "EVALRY_ENV": "dev", "EVALRY_OIDC_ISSUER": ISS, "EVALRY_OIDC_AUDIENCE": AUD,
            "EVALRY_OIDC_PUBLIC_KEY_FILE": str(tmp / "issuer.pem"), "EVALRY_DB_APP_DSN": db.app_dsn,
            "EVALRY_DB_ADMIN_DSN": db.admin_dsn, "EVALRY_OBJECT_DIR": str(tmp / "objects"),
            "EVALRY_DEV_TENANTS": ",".join(f"{t}:{a}" for t, a in ADMINS.items()),
            "EVALRY_HOST": "127.0.0.1", "EVALRY_PORT": str(self.port),
        }  # fmt: skip
        self.http = httpx.Client(base_url=self.url, timeout=30)

    def spawn(self, name: str, argv: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
        out = (self.tmp / f"{name}.log").open("wb")
        proc = subprocess.Popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT)
        self.procs.append(proc)
        return proc

    def log(self, name: str) -> str:
        path = self.tmp / f"{name}.log"
        return path.read_text(errors="replace") if path.exists() else ""

    def start_api(self) -> None:
        proc = self.spawn("api", [sys.executable, "-m", "evalry.api"], self.env)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"the API exited early:\n{self.log('api')[-2000:]}")
            try:
                if self.http.get("/healthz").status_code == 200:
                    return
            except httpx.TransportError:
                time.sleep(0.2)
        pytest.fail(f"the API did not come up:\n{self.log('api')[-2000:]}")

    def start_worker(self, tenant: str) -> None:
        """One worker process, connecting as this tenant's own database login."""
        task_id, code, _ = TASKS[tenant]
        replies = self.tmp / f"replies-{tenant}.json"
        replies.write_text(json.dumps({task_id: [f"```python\n{code}\n```"] * 4}))
        env = self.base_env | {"EVALRY_DB_WORKER_DSN": self.db.scoped_worker_dsn(tenant)}
        self.spawn(
            f"worker-{tenant}",
            [sys.executable, "-c", CLI, "worker", "--replies", str(replies), "--poll", "0.3"],
            env,
        )

    def token(self, subject: str, tenant: str) -> dict[str, str]:
        claims = {"sub": subject, "iss": ISS, "aud": AUD, "exp": int(time.time()) + 600, "tenant_id": tenant}
        return {"Authorization": "Bearer " + jwt.encode(claims, self.key, algorithm="RS256")}

    def admin(self, tenant: str) -> dict[str, str]:
        return self.token(ADMINS[tenant], tenant)

    def request_run(
        self, tenant: str, generator: str = "fake", samples: int = 1, client: httpx.Client | None = None
    ) -> httpx.Response:
        body = {"suite_version": "s1", "samples": samples, "priority": "smoke", "generator": generator}
        return (client or self.http).post(
            "/v1/projects/app/run-requests", json=body, headers=self.admin(tenant)
        )

    def wait_done(self, tenant: str, run_id: str, timeout: float = 120) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = self.http.get(f"/v1/projects/app/run-requests/{run_id}", headers=self.admin(tenant))
            assert r.status_code == 200, r.text
            state = r.json()["state"]
            assert state != "failed", r.json()
            if state == "done":
                return dict(r.json())
            time.sleep(0.5)
        pytest.fail(f"{tenant}'s run did not finish; worker log:\n{self.log(f'worker-{tenant}')[-2000:]}")

    def stop(self) -> None:
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
        self.http.close()


@pytest.fixture
def stack(pg_db: PgDb, tmp_path: Path) -> Iterator[Stack]:
    s = Stack(pg_db, tmp_path)
    try:
        s.start_api()  # the first start creates both tenants and their admins
        with psycopg.connect(
            pg_db.admin_dsn, autocommit=True
        ) as c:  # map each scoped login to its tenant, as an operator would
            c.execute(
                "INSERT INTO worker_tenants VALUES ('evalry_w_acme', 'acme'), ('evalry_w_globex', 'globex')"
            )
        for tenant in ADMINS:
            h = s.admin(tenant)
            assert s.http.post("/v1/projects", json={"project_id": "app"}, headers=h).status_code == 201
            task_id, _, tests = TASKS[tenant]
            task = Task(id=task_id, language="python", prompt=f"write {task_id}(n)", tests=tests)
            made = s.http.put(
                "/v1/projects/app/suites/s1", json={"tasks": [task.model_dump(mode="json")]}, headers=h
            )
            assert made.status_code == 201, made.text
        yield s
    finally:
        s.stop()


def test_each_tenants_run_is_graded_by_its_own_worker_and_never_seen_by_the_other(stack: Stack) -> None:
    runs = {}
    for tenant in ADMINS:
        r = stack.request_run(tenant)
        assert r.status_code == 202, r.text
        runs[tenant] = r.json()["run_id"]
    assert runs["acme"] != runs["globex"]

    stack.start_worker("acme")  # only acme has a worker: globex's job must wait, not be taken by acme's login
    stack.wait_done("acme", runs["acme"])
    waiting = stack.http.get(
        f"/v1/projects/app/run-requests/{runs['globex']}", headers=stack.admin("globex")
    ).json()
    assert waiting["state"] == "running" and waiting["jobs"] == {"queued": 1}, waiting

    stack.start_worker("globex")
    stack.wait_done("globex", runs["globex"])

    for tenant, (task_id, _, _) in TASKS.items():
        record = stack.http.get(f"/v1/projects/app/runs/{runs[tenant]}", headers=stack.admin(tenant)).json()
        (result,) = record["results"]
        assert result["task_id"] == task_id and result["composite"] == 1.0 and result["isolation"] == "rpc", (
            record
        )
        other = "globex" if tenant == "acme" else "acme"
        # the other tenant's admin, same project id and same path shape, finds nothing
        assert (
            stack.http.get(f"/v1/projects/app/runs/{runs[tenant]}", headers=stack.admin(other)).status_code
            == 404
        )
        assert runs[tenant] not in stack.http.get("/v1/projects/app/runs", headers=stack.admin(other)).text
        # each worker only ever saw its own tenant's task
        mine, theirs = stack.log(f"worker-{tenant}"), TASKS[other][0]
        assert task_id in mine and theirs not in mine, f"worker-{tenant} log:\n{mine[-1500:]}"


def test_a_token_for_one_tenant_cannot_reach_the_other_even_with_the_same_ids(stack: Stack) -> None:
    mine = stack.http.get("/v1/projects/app/suites/s1", headers=stack.admin("globex")).json()
    assert [t["id"] for t in mine["tasks"]] == ["triple"]  # globex's own s1, not acme's
    forged = stack.token("alice", "globex")  # alice is acme's admin; claiming globex gives her no role there
    for path in ("/v1/projects/app/suites/s1", "/v1/projects/app/runs"):
        assert stack.http.get(path, headers=forged).status_code in (401, 403, 404), path
    created = stack.http.post("/v1/projects", json={"project_id": "mine"}, headers=forged)
    assert created.status_code in (401, 403, 404)
    assert stack.http.get("/v1/projects/app/runs").status_code == 401  # no token at all


def test_one_tenants_queue_limit_holds_under_concurrent_requests_and_does_not_touch_the_other(
    stack: Stack,
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", CLI, "tenant-quota-set", "acme", "--max-queued", "4", "--operator", "e2e"],
        env=stack.env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr

    def burst(tenant: str) -> list[int]:
        def one(n: int) -> int:
            with httpx.Client(base_url=stack.url, timeout=60) as client:
                return stack.request_run(tenant, generator=f"g{n}", samples=2, client=client).status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            return sorted(pool.map(one, range(6)))

    assert burst("acme") == [
        202,
        202,
        429,
        429,
        429,
        429,
    ]  # 2 jobs each against a limit of 4: exactly two fit
    assert burst("globex") == [202] * 6  # no limit set for globex
    with psycopg.connect(stack.db.admin_dsn) as c:
        rows = c.execute("SELECT tenant_id, count(*) FROM jobs WHERE state = 'queued' GROUP BY 1").fetchall()
    assert dict(rows) == {"acme": 4, "globex": 12}  # a refused request left nothing queued


def test_the_audit_chain_of_each_tenant_holds_only_its_own_events_and_verifies(stack: Stack) -> None:
    run_id = stack.request_run("acme").json()["run_id"]
    stack.start_worker("acme")
    stack.wait_done("acme", run_id)
    pg = PostgresBackend(stack.db.app_dsn, admin_dsn=stack.db.admin_dsn)
    try:
        log = AuditLog(PostgresAuditSink(pg))
        for tenant in ADMINS:
            events = log.events(tenant)
            assert events and {e.tenant_id for e in events} == {tenant}, tenant
            assert log.verify(tenant_id=tenant) == [], tenant
        assert {"run.submitted", "project.created"} <= {e.action for e in log.events("acme")}
    finally:
        pg.close()
