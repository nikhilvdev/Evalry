"""Deletion on request and the scheduled purge (plan §8): code goes, scores and the audit trail stay, a hold stops it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evalry.access import AccessError, Conflict, NotFound, PermissionDenied, Principal, Role, Store
from evalry.audit.chain import AuditLog
from evalry.schemas import RunRecord, SampleResult
from evalry.storage.backend import MemoryBackend
from evalry.storage.objects import FileObjectStore, ObjectError

NOW = datetime(2026, 12, 22, tzinfo=UTC)


def run(run_id: str, code: str, age_days: int = 1) -> RunRecord:
    return RunRecord(
        run_id=run_id, suite_version="s1", started_at=NOW - timedelta(days=age_days),
        results=[SampleResult(task_id="t", task_hash="h", sample=0, generator_model="m", code=code, scores=[], composite=0.5)],
    )  # fmt: skip


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.objects = FileObjectStore(tmp_path / "objects")
        self.audit = AuditLog(tmp_path / "audit.jsonl")
        self.store = Store(self.audit, MemoryBackend(), objects=self.objects)
        for tenant in ("acme", "globex"):
            self.store.bootstrap_tenant(tenant, f"{tenant}-admin", operator="ops")
            admin = self.store.view(Principal(f"{tenant}-admin", tenant))
            admin.create_project("app")
            admin.grant("app", f"{tenant}-author", Role.AUTHOR)
        self.admin = self.store.view(Principal("acme-admin", "acme"))
        self.author = self.store.view(Principal("acme-author", "acme"))

    def code_of(self, run_id: str) -> str:
        return self.admin.get_run("app", run_id).results[0].code


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_deleting_a_run_removes_its_code_keeps_its_score_and_leaves_a_record(env: Env) -> None:
    env.author.put_run("app", run("r1", "secret one"))
    env.author.put_run("app", run("r2", "secret two"))
    deletion, is_new = env.admin.delete_run_content("app", "r1", "ticket 77", now=NOW)
    assert is_new and (deletion.objects, deletion.requested_by, deletion.reason) == (
        1,
        "acme-admin",
        "ticket 77",
    )
    gone = env.admin.get_run("app", "r1")
    assert gone.results[0].code == "" and gone.results[0].composite == 0.5  # the score survives
    assert env.code_of("r2") == "secret two"  # another run is untouched
    again, is_new = env.admin.delete_run_content("app", "r1", "a different reason")
    assert not is_new and again == deletion  # the first record stands
    assert env.admin.content_deletion("app", "r1") == deletion
    assert any(e.action == "run.content_deleted" and e.target == "r1" for e in env.audit.events("acme"))


def test_code_shared_with_another_run_is_kept(env: Env) -> None:
    env.author.put_run("app", run("r1", "same code"))
    env.author.put_run("app", run("r2", "same code"))  # identical code: one content-addressed object
    deletion, _ = env.admin.delete_run_content("app", "r1", "request")
    assert deletion.objects == 0 and env.code_of("r2") == "same code"
    env.admin.delete_run_content("app", "r2", "request")
    assert env.admin.get_run("app", "r2").results[0].code == ""


def test_a_legal_hold_blocks_deletion_until_released(env: Env) -> None:
    env.author.put_run("app", run("r1", "evidence"))
    env.admin.set_retention("app", code_days=None, hold=True, reason="case 42")
    with pytest.raises(Conflict, match="legal hold"):
        env.admin.delete_run_content("app", "r1", "request")
    with pytest.raises(Conflict, match="legal hold"):
        env.admin.delete_project_content("app", "request")
    assert env.code_of("r1") == "evidence"
    env.admin.set_retention("app", code_days=None)
    assert env.admin.delete_run_content("app", "r1", "request")[1]


def test_only_a_tenant_admin_deletes_and_a_reason_and_a_real_run_are_required(env: Env) -> None:
    env.author.put_run("app", run("r1", "x"))
    with pytest.raises(PermissionDenied):
        env.author.delete_run_content("app", "r1", "request")
    with pytest.raises(PermissionDenied):
        env.author.delete_project_content("app", "request")
    with pytest.raises(AccessError, match="reason"):
        env.admin.delete_run_content("app", "r1", "   ")
    with pytest.raises(NotFound):
        env.admin.delete_run_content("app", "nope", "request")
    with pytest.raises(NotFound):
        env.admin.content_deletion("app", "r1")  # nothing deleted yet
    other = env.store.view(Principal("globex-admin", "globex"))
    with pytest.raises(NotFound):
        other.delete_run_content("app", "r1", "request")  # another tenant's run does not exist for them


def test_deleting_a_project_counts_new_runs_only_and_repeats_safely(env: Env) -> None:
    for i in range(3):
        env.author.put_run("app", run(f"r{i}", f"code {i}"))
    env.admin.delete_run_content("app", "r0", "earlier request")
    assert env.admin.delete_project_content("app", "request") == (2, 2)
    assert env.admin.delete_project_content("app", "request") == (0, 0)
    assert all(env.code_of(f"r{i}") == "" for i in range(3))


def test_a_missing_object_with_no_deletion_record_is_still_an_error(env: Env) -> None:
    env.author.put_run("app", run("r1", "x"))
    digest = env.store._b.get_run("acme", "app", "r1").results[0].code_digest  # type: ignore[union-attr]
    assert digest and env.objects.delete("acme", "app", digest)  # lost, not deleted on request
    with pytest.raises(ObjectError):
        env.admin.get_run("app", "r1")


# -- the operator's scheduled purge and on-request deletion -------------------------------------------------------------------


def test_the_scheduled_purge_visits_every_tenant_and_skips_held_projects(env: Env) -> None:
    env.author.put_run("app", run("old", "old code", age_days=90))
    env.admin.set_retention("app", code_days=30)
    globex = env.store.view(Principal("globex-admin", "globex"))
    globex.grant("app", "globex-author", Role.AUTHOR)
    globex.set_retention("app", code_days=30, hold=True, reason="case 9")
    env.store.view(Principal("globex-author", "globex")).put_run(
        "app", run("g-old", "held code", age_days=90)
    )
    results = {(r.tenant_id, r.project_id): r for r in env.store.purge_retention(operator="cron", now=NOW)}
    assert results[("acme", "app")].removed == 1 and results[("globex", "app")].removed == 0  # globex is held
    assert env.code_of("old") == "" and globex.get_run("app", "g-old").results[0].code == "held code"
    assert any(
        e.actor == "cron" and e.source == "operator" and e.action == "retention.purged"
        for e in env.audit.events("acme")
    )
    assert [r.tenant_id for r in env.store.purge_retention(["globex"], operator="cron", now=NOW)] == [
        "globex"
    ]


def test_a_project_that_cannot_be_purged_is_reported_and_does_not_stop_the_others(tmp_path: Path) -> None:
    store = Store(AuditLog(tmp_path / "a.jsonl"), MemoryBackend(), objects=None)  # no object store configured
    for tenant in ("acme", "globex"):
        store.bootstrap_tenant(tenant, f"{tenant}-admin", operator="ops")
        store.view(Principal(f"{tenant}-admin", tenant)).create_project("app")
    store.view(Principal("acme-admin", "acme")).set_retention("app", code_days=30)
    by_tenant = {r.tenant_id: r for r in store.purge_retention(operator="cron")}
    assert "object store" in by_tenant["acme"].error and by_tenant["globex"].error == ""


def test_the_operator_deletes_one_run_a_project_or_a_whole_tenant_on_request(env: Env) -> None:
    for i in range(2):
        env.author.put_run("app", run(f"r{i}", f"code {i}"))
    env.admin.create_project("second")
    env.admin.grant("second", "acme-author", Role.AUTHOR)
    env.author.put_run("second", run("s0", "second code"))
    assert env.store.delete_content("acme", project="app", run="r0", reason="ticket 1", operator="ops") == (
        1,
        1,
    )
    assert env.store.delete_content("acme", reason="tenant offboarding", operator="ops") == (
        2,
        2,
    )  # r1 and s0
    assert env.admin.get_run("second", "s0").results[0].code == ""
    assert any(
        e.actor == "ops" and e.source == "operator"
        for e in env.audit.events("acme")
        if e.action == "run.content_deleted"
    )
    with pytest.raises(NotFound):
        env.store.delete_content("nobody", reason="x", operator="ops")
    with pytest.raises(AccessError, match="reason"):
        env.store.delete_content("acme", reason=" ", operator="ops")
    with pytest.raises(AccessError, match="project"):
        env.store.delete_content("acme", run="r0", reason="x", operator="ops")
