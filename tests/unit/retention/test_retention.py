from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evalry.access import PermissionDenied, Principal, Role, Store
from evalry.audit.chain import AuditLog
from evalry.retention import RetentionSetting, purgeable_digests
from evalry.schemas import RunRecord, SampleResult
from evalry.storage.backend import MemoryBackend
from evalry.storage.objects import FileObjectStore

NOW = datetime(2026, 12, 22, tzinfo=UTC)


def _run(run_id: str, age_days: int, code: str) -> RunRecord:
    return RunRecord(
        run_id=run_id, suite_version="s1", started_at=NOW - timedelta(days=age_days),
        results=[SampleResult(task_id="t", task_hash="h", sample=0, generator_model="m", code=code, scores=[], composite=1.0)],
    )  # fmt: skip


def _setting(days: int | None = 30, hold: bool = False, reason: str = "") -> RetentionSetting:
    return RetentionSetting(version=1, code_days=days, hold=hold, reason=reason, set_by="a", set_at=NOW)


def test_a_hold_needs_a_reason() -> None:
    with pytest.raises(ValueError, match="reason"):
        _setting(hold=True)


def test_purgeable_digests_skip_code_a_kept_run_still_uses() -> None:
    old = _run("old", 90, "x").model_copy(update={})
    runs = [
        old.model_copy(update={"results": [old.results[0].model_copy(update={"code_digest": "a"}),
                                           old.results[0].model_copy(update={"code_digest": "shared"})]}),
        _run("new", 1, "y").model_copy(update={"results": [_run("n", 1, "y").results[0].model_copy(update={"code_digest": "shared"})]}),
    ]  # fmt: skip
    assert purgeable_digests(_setting(30), runs, NOW) == {"a"}


@pytest.mark.parametrize("setting", [None, _setting(None), _setting(30, hold=True, reason="case 1")])
def test_nothing_is_purgeable_without_a_window_or_under_hold(setting: RetentionSetting | None) -> None:
    old = _run("old", 90, "x")
    old = old.model_copy(update={"results": [old.results[0].model_copy(update={"code_digest": "a"})]})
    assert purgeable_digests(setting, [old], NOW) == set()


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.objects = FileObjectStore(tmp_path / "objects")
        self.store = Store(AuditLog(tmp_path / "audit.jsonl"), MemoryBackend(), objects=self.objects)
        self.store.bootstrap_tenant("acme", "admin", operator="ops")
        self.admin = self.store.view(Principal("admin", "acme"))
        self.admin.create_project("app")
        self.admin.grant("app", "author", Role.AUTHOR)
        self.author = self.store.view(Principal("author", "acme"))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_purge_deletes_expired_code_keeps_scores_and_survives_a_read(env: Env) -> None:
    env.author.put_run("app", _run("old", 90, "old code"))
    env.author.put_run("app", _run("new", 1, "new code"))
    env.admin.set_retention("app", code_days=30, now=NOW)
    assert env.admin.purge_expired_code("app", now=NOW) == 1
    assert env.admin.purge_expired_code("app", now=NOW) == 0  # safe to repeat
    old = env.admin.get_run("app", "old")  # the score survives; the code is gone
    assert old.results[0].composite == 1.0 and old.results[0].code == ""
    assert env.admin.get_run("app", "new").results[0].code == "new code"


def test_legal_hold_blocks_purge_until_released(env: Env) -> None:
    env.author.put_run("app", _run("old", 90, "old code"))
    env.admin.set_retention("app", code_days=30, hold=True, reason="case 42", now=NOW)
    assert env.admin.purge_expired_code("app", now=NOW) == 0
    assert env.admin.get_run("app", "old").results[0].code == "old code"
    released = env.admin.set_retention("app", code_days=30, now=NOW)
    assert released.version == 2 and not released.hold
    assert env.admin.purge_expired_code("app", now=NOW) == 1
    assert [s.version for s in env.admin.retention_history("app")] == [1, 2]


def test_only_a_tenant_admin_can_change_retention_or_purge(env: Env) -> None:
    with pytest.raises(PermissionDenied):
        env.author.set_retention("app", code_days=1)
    with pytest.raises(PermissionDenied):
        env.author.purge_expired_code("app")
    assert env.author.get_retention("app") is None  # any reader can see the policy


def test_a_missing_object_is_still_an_error_when_nothing_expired_it(env: Env) -> None:
    env.author.put_run("app", _run("new", 1, "new code"))
    digest = env.author.get_run("app", "new").results[0]  # code present
    stored = env.store._b.get_run("acme", "app", "new")
    assert stored is not None and stored.results[0].code_digest
    env.objects.delete("acme", "app", stored.results[0].code_digest)
    from evalry.storage.objects import ObjectError

    with pytest.raises(ObjectError):
        env.author.get_run("app", "new")
    assert digest.code == "new code"
