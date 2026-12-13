"""The worker side of reference validation: find waiting versions, run the sandbox checks, file the result, never a bogus verdict."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from evalry import datasets as ds
from evalry.access import Conflict, Principal, Role, Store
from evalry.audit.chain import AuditLog
from evalry.datasets import validation as dv
from evalry.datasets.checks import SandboxUnavailable
from evalry.runner.sandbox import SandboxResult
from evalry.storage.backend import MemoryBackend, PendingValidation

SECRET_PROMPT = "HELD-OUT-PROMPT-8842"


def fake(code: str, tests: str) -> bool:
    return "BUG" not in code  # a reference passes; a stub containing BUG fails


def task(
    id: str, split: str = "dev", ref: str | None = "return 1", stub: str | None = "BUG", **extra: Any
) -> dict[str, Any]:
    content: dict[str, Any] = {"kind": "code_task", "prompt": f"task {id}", "tests": "assert True", **extra}
    if ref is not None:
        content["reference"] = ref
    if stub is not None:
        content["stub"] = stub
    return {
        "id": id, "content": content, "split": split,
        "provenance": {"source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01", "synthetic": True},
    }  # fmt: skip


def plain(id: str) -> dict[str, Any]:
    t = task(id)
    t["content"] = {"kind": "text_label", "prompt": f"text {id}", "label": "x"}
    return t


def items(*raw: dict[str, Any]) -> list[ds.DatasetItem]:
    return [ds.DatasetItem.model_validate(r) for r in raw]


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.backend = MemoryBackend()
        # No runner here: reference validation waits for a worker, as it does in the API process.
        self.store = Store(AuditLog(tmp_path / "audit.jsonl"), self.backend)
        self.store.bootstrap_tenant("acme", "admin", operator="ops")
        admin = self.who("admin")
        admin.create_project("app")
        admin.grant("app", "author", Role.AUTHOR)
        admin.grant("app", "approver", Role.APPROVER)

    def who(self, subject: str) -> Any:
        return self.store.view(Principal(subject, "acme"))

    def create(self, version: str, *raw: dict[str, Any]) -> None:
        self.who("author").create_dataset_version("app", "ds", version, items(*raw))

    def report(self, version: str = "v1") -> Any:
        return self.who("author").get_dataset_checks("app", "ds", version)

    def reference(self, version: str = "v1") -> Any:
        return next(r for r in self.report(version).results if r.check == "reference_validation")

    def approve(self, version: str = "v1") -> None:
        self.who("author").move_dataset("app", "ds", version, "review")
        self.who("approver").move_dataset("app", "ds", version, "approved")


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def test_a_version_with_tests_waits_for_a_worker_and_can_be_approved_once_it_has_run(w: World) -> None:
    w.create("v1", task("a"), plain("b"))
    assert w.backend.list_pending_validations(10) == [PendingValidation("acme", "app", "ds", "v1")]
    assert w.reference().status == "not_run"
    with pytest.raises(Conflict, match="reference_validation did not run"):
        w.approve()
    before = w.report()

    assert dv.validate_pending(w.backend, fake, ran_by="worker-1") == 1
    after = w.report()
    assert w.reference().status == "passed" and after.ran_by == "worker-1" and before.ran_by == "api"
    assert [r for r in after.results if r.check != "reference_validation"] == [
        r for r in before.results if r.check != "reference_validation"
    ]  # every other check's result is carried over unchanged
    assert w.backend.list_pending_validations(10) == []
    w.who("approver").move_dataset("app", "ds", "v1", "approved")
    assert w.who("author").get_dataset("app", "ds", "v1").state == "approved"
    assert (
        len(w.backend.list_check_reports("acme", "app", "ds", "v1")) == 2
    )  # appended: the first report is kept


def test_a_failing_reference_blocks_approval_and_names_the_item(w: World) -> None:
    w.create("v1", task("good"), task("bad", ref="BUG"))
    dv.validate_pending(w.backend, fake, ran_by="w")
    assert [(f.item_id, f.message) for f in w.reference().findings] == [
        ("bad", "the reference solution fails its own tests")
    ]
    with pytest.raises(Conflict, match="reference_validation failed with 1 error"):
        w.approve()


def test_a_stub_that_passes_means_the_tests_check_nothing(w: World) -> None:
    w.create("v1", task("weak", stub="return 2"))
    dv.validate_pending(w.backend, fake, ran_by="w")
    assert [f.message for f in w.reference().findings] == [
        "the stub passes the tests, so the tests do not check anything"
    ]


def test_held_out_items_are_validated_too_and_their_content_never_reaches_the_report(w: World) -> None:
    held = task("h", "held_out", ref="BUG")
    held["content"]["prompt"] = SECRET_PROMPT
    w.create("v1", task("a"), held)
    dv.validate_pending(w.backend, fake, ran_by="w")
    report = w.report()
    assert [f.item_id for f in w.reference().findings] == ["h"]
    assert SECRET_PROMPT not in report.model_dump_json()


def test_a_sandbox_that_is_down_records_nothing_and_the_version_stays_pending(w: World) -> None:
    w.create("v1", task("a"))
    calls = {"n": 0}

    def down_after_the_canary(code: str, tests: str) -> bool:
        calls["n"] += 1
        if calls["n"] > 1:
            raise SandboxUnavailable("docker went away")
        return True

    with pytest.raises(SandboxUnavailable):
        dv.validate_pending(w.backend, down_after_the_canary, ran_by="w")
    assert len(w.backend.list_check_reports("acme", "app", "ds", "v1")) == 1  # nothing was filed
    assert w.backend.list_pending_validations(10) == [PendingValidation("acme", "app", "ds", "v1")]
    assert dv.validate_pending(w.backend, fake, ran_by="w") == 1  # and it is simply retried


def test_a_broken_sandbox_is_caught_by_the_canary_before_any_item_is_judged(w: World) -> None:
    w.create("v1", task("a"))
    seen: list[str] = []

    def always_false(code: str, tests: str) -> bool:
        seen.append(code)
        return False  # a sandbox where nothing passes looks like a dataset where every reference fails

    with pytest.raises(SandboxUnavailable, match="known-good"):
        dv.validate_pending(w.backend, always_false, ran_by="w")
    assert seen == [dv.CANARY[0]] and len(w.backend.list_check_reports("acme", "app", "ds", "v1")) == 1


def test_items_that_changed_in_storage_are_reported_not_validated(w: World) -> None:
    w.create("v1", task("a"), task("h", "held_out"))
    key = ("acme", "app", "ds", "v1")
    w.backend._held_out[key] = items(task("h", "held_out", ref="return 2"))  # someone edited a held-out item
    called: list[str] = []

    def record(code: str, tests: str) -> bool:
        called.append(code)
        return True

    dv.validate_pending(w.backend, record, ran_by="w")
    assert next(f.message for f in w.reference().findings).startswith(
        "the stored items do not match the hash"
    )
    assert called == [dv.CANARY[0]]  # only the canary ran: the items were never trusted
    with pytest.raises(Conflict, match="reference_validation failed"):
        w.approve()


def test_two_workers_cannot_both_file_a_verdict(w: World) -> None:
    w.create("v1", task("a"))
    p = PendingValidation("acme", "app", "ds", "v1")
    assert dv.validate_one(w.backend, fake, p, ran_by="first") is True
    assert dv.validate_one(w.backend, fake, p, ran_by="second") is False  # no longer waiting
    stale = w.report().model_copy(update={"ran_by": "late"})
    assert not w.backend.complete_validation("acme", "app", stale)
    assert [r.ran_by for r in w.backend.list_check_reports("acme", "app", "ds", "v1")] == ["api", "first"]


def test_versions_without_tests_never_wait(w: World) -> None:
    w.create("v1", plain("a"), plain("b"))
    assert w.backend.list_pending_validations(10) == [] and w.reference().status == "not_applicable"
    assert dv.validate_pending(w.backend, fake, ran_by="w") == 0
    w.approve()  # nothing to wait for


def test_oldest_first_and_a_limit(w: World) -> None:
    for v in ("v1", "v2", "v3"):
        w.create(v, task(f"t-{v}"))
    assert [p.version for p in w.backend.list_pending_validations(2)] == ["v1", "v2"]
    assert dv.validate_pending(w.backend, fake, ran_by="w", limit=2) == 2
    assert [p.version for p in w.backend.list_pending_validations(10)] == ["v3"]


def test_the_time_the_worker_ran_is_recorded_on_the_report(w: World) -> None:
    w.create("v1", task("a"))
    p = PendingValidation("acme", "app", "ds", "v1")
    when = datetime(2027, 1, 2, tzinfo=UTC)
    assert dv.validate_one(w.backend, fake, p, ran_by="w", now=when)
    assert w.report().ran_at == when


# -- the sandbox runner ---------------------------------------------------------------------------------------------------


def runner_with(monkeypatch: pytest.MonkeyPatch, result: SandboxResult | Exception) -> Any:
    def fake_rpc(code: str, tests: str, *, timeout_s: float = 10) -> SandboxResult:
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("evalry.runner.sandbox.run_python_tests_rpc", fake_rpc)
    return dv.sandbox_runner(5)


def test_the_sandbox_runner_turns_verdicts_into_bools_and_docker_failures_into_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert runner_with(monkeypatch, SandboxResult(0, "", "", False))("c", "t") is True
    assert runner_with(monkeypatch, SandboxResult(1, "", "", False))("c", "t") is False  # the tests failed
    assert (
        runner_with(monkeypatch, SandboxResult(4, "", "", False))("c", "t") is False
    )  # fails closed in rpc mode
    assert (
        runner_with(monkeypatch, SandboxResult(-1, "", "", True))("c", "t") is False
    )  # a timeout is a failure
    assert runner_with(monkeypatch, SandboxResult(-2, "", "relay violation", False))("c", "t") is False
    for docker_code in (125, 126, 127):
        with pytest.raises(SandboxUnavailable, match=str(docker_code)):
            runner_with(monkeypatch, SandboxResult(docker_code, "", "", False))("c", "t")
    with pytest.raises(SandboxUnavailable, match="FileNotFoundError"):
        runner_with(monkeypatch, FileNotFoundError("docker"))("c", "t")
