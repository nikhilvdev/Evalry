"""Reference validation against the real sandbox (plan §5 B). Needs Docker; skipped without it."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from evalry import datasets as ds
from evalry.access import Principal, Role, Store
from evalry.audit.chain import AuditLog
from evalry.datasets.checks import SandboxUnavailable
from evalry.datasets.validation import ensure_sandbox, sandbox_runner, validate_pending
from evalry.storage.backend import MemoryBackend

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0,
    reason="Docker is not available",
)

TESTS = "assert add(1, 2) == 3\nassert add(0, 0) == 0"
GOOD = "def add(a, b):\n    return a + b"
STUB = "def add(a, b):\n    return 0"


def leftovers() -> str:
    return subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=evalry.runner"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_the_real_sandbox_runs_a_known_good_check_and_tells_a_reference_from_a_stub() -> None:
    runner = sandbox_runner(timeout_s=10)
    ensure_sandbox(runner)  # the canary
    assert runner(GOOD, TESTS) is True  # a reference passes its tests
    assert runner(STUB, TESTS) is False  # a stub fails them
    assert runner("def add(a, b):\n    return a - b", TESTS) is False  # a wrong reference fails them
    assert leftovers() == ""


def test_a_reference_that_never_returns_fails_by_timeout_not_by_hanging_the_worker() -> None:
    assert sandbox_runner(timeout_s=3)("def add(a, b):\n    while True: pass", TESTS) is False
    assert leftovers() == ""


def test_a_docker_that_cannot_start_is_reported_as_unavailable_not_as_a_failing_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_docker(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("docker")

    monkeypatch.setattr("evalry.runner.sandbox.subprocess.Popen", no_docker)
    with pytest.raises(SandboxUnavailable, match="FileNotFoundError"):
        ensure_sandbox(sandbox_runner(timeout_s=5))


def test_a_version_is_validated_end_to_end_in_real_containers(tmp_path: Path) -> None:
    backend = MemoryBackend()
    store = Store(AuditLog(tmp_path / "audit.jsonl"), backend)
    store.bootstrap_tenant("acme", "admin", operator="ops")
    admin = store.view(Principal("admin", "acme"))
    admin.create_project("app")
    admin.grant("app", "author", Role.AUTHOR)

    def code_task(id: str, split: str, ref: str) -> ds.DatasetItem:
        return ds.DatasetItem.model_validate({
            "id": id, "split": split,
            "content": {"kind": "code_task", "prompt": f"add {id}", "tests": TESTS, "reference": ref, "stub": STUB},
            "provenance": {"source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01", "synthetic": True},
        })  # fmt: skip

    author = store.view(Principal("author", "acme"))
    author.create_dataset_version(
        "app", "ds", "v1",
        [code_task("ok", "dev", GOOD), code_task("broken", "dev", "def add(a, b):\n    return 7"), code_task("held", "held_out", GOOD)],
    )  # fmt: skip
    assert validate_pending(backend, sandbox_runner(10), ran_by="docker-test") == 1
    report = author.get_dataset_checks("app", "ds", "v1")
    reference = next(r for r in report.results if r.check == "reference_validation")
    assert report.ran_by == "docker-test" and reference.status == "failed"
    assert [(f.item_id, f.message) for f in reference.findings] == [
        ("broken", "the reference solution fails its own tests")
    ]  # the good dev item and the held-out one passed
    assert leftovers() == ""
