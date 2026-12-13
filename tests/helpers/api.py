"""The HTTP API under test: an environment around ``create_app`` with signed tokens, and a run record as JSON."""

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt
from fastapi.testclient import TestClient

from evalry.access import Store
from evalry.api.app import create_app
from evalry.api.core.auth import StaticKeys, TokenVerifier
from evalry.audit.chain import AuditLog
from evalry.scheduler.jobs import JobQueue
from evalry.schemas import GraderScore, RunRecord, SampleResult

ISS, AUD = "https://issuer.test", "evalry-api"
NOW = datetime(2026, 11, 10, tzinfo=UTC)


def make_token(private: Any, sub: str = "u", tenant: str | None = "acme", **over: Any) -> str:
    claims: dict[str, Any] = {"sub": sub, "iss": ISS, "aud": AUD, "exp": int(time.time()) + 300}
    if tenant is not None:
        claims["tenant_id"] = tenant
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, private, algorithm="RS256")


class Env:
    def __init__(self, tmp_path: Path, keys: tuple[Any, Any]) -> None:
        self.private, public = keys
        self.audit = AuditLog(tmp_path / "audit.jsonl")
        self.store = Store(self.audit)
        self.queue = JobQueue()
        verifier = TokenVerifier(issuer=ISS, audience=AUD, keys=StaticKeys(public))
        self.app = create_app(
            store=self.store,
            audit=self.audit,
            verifier=verifier,
            environment="staging",
            gate_key=b"k",
            queue_for=lambda tenant: self.queue,
        )
        self.client = TestClient(self.app)
        for t in ("acme", "globex"):
            self.store.bootstrap_tenant(t, f"{t}-admin", operator="ops")

    def h(self, sub: str, tenant: str = "acme") -> dict[str, str]:
        return {"Authorization": f"Bearer {make_token(self.private, sub, tenant)}"}

    def setup_project(self, tenant: str = "acme") -> None:
        assert (
            self.client.post(
                "/v1/projects", json={"project_id": "app"}, headers=self.h(f"{tenant}-admin", tenant)
            ).status_code
            == 201
        )
        for role in ("viewer", "author", "approver"):
            r = self.client.put(
                f"/v1/projects/app/members/{tenant}-{role}",
                json={"role": role},
                headers=self.h(f"{tenant}-admin", tenant),
            )
            assert r.status_code == 204


def run_json(run_id: str = "r1", isolation: str = "rpc", score: float = 1.0) -> dict[str, Any]:
    rec = RunRecord(
        run_id=run_id, suite_version="s1", started_at=NOW,
        results=[SampleResult(
            task_id="fizzbuzz", task_hash="h", sample=0, generator_model="m", code="c", composite=score,
            scores=[GraderScore(grader="tests", grader_version="2", score=score)], isolation=isolation,  # type: ignore[arg-type]
        )],
    )  # fmt: skip
    return rec.model_dump(mode="json")
