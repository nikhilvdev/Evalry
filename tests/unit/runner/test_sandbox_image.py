"""``ensure_image``: the pinned image is pulled once, before the clock starts, so a slow pull can never time a job out."""

import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from evalry.runner import sandbox
from evalry.runner.sandbox import SandboxResult, ensure_image

IMG = "python@sha256:" + "a" * 64


class FakeDocker:
    """Records every docker command and answers inspect and pull as told."""

    def __init__(
        self, *, present: bool = False, pull_rc: int = 0, pull: Callable[[], None] | None = None
    ) -> None:
        self.present, self.pull_rc, self._pull = present, pull_rc, pull
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        with self._lock:
            self.calls.append(cmd[1])
        if cmd[1] == "image":
            return subprocess.CompletedProcess(cmd, 0 if self.present else 1)
        if self._pull:
            self._pull()
        return subprocess.CompletedProcess(cmd, self.pull_rc)


@pytest.fixture(autouse=True)
def fresh() -> Iterator[None]:
    sandbox._IMAGES_READY.clear()
    yield
    sandbox._IMAGES_READY.clear()


def use(monkeypatch: pytest.MonkeyPatch, fake: Callable[..., Any]) -> None:
    monkeypatch.setattr("evalry.runner.sandbox.subprocess.run", fake)


def test_a_missing_image_is_pulled_once_and_never_checked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker(present=False)
    use(monkeypatch, fake)
    ensure_image(IMG)
    ensure_image(IMG)
    ensure_image(IMG)
    assert fake.calls == [
        "image",
        "pull",
    ]  # one inspect, one pull, then nothing: the later calls cost no subprocess


def test_an_image_already_on_the_node_is_not_pulled(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker(present=True)
    use(monkeypatch, fake)
    ensure_image(IMG)
    ensure_image(IMG)
    assert fake.calls == ["image"]


def test_each_image_is_prepared_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker(present=True)
    use(monkeypatch, fake)
    ensure_image(IMG)
    ensure_image("python@sha256:" + "b" * 64)
    assert fake.calls == ["image", "image"]


def test_a_failed_pull_is_not_fatal_and_is_tried_again_next_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker(present=False, pull_rc=1)
    use(monkeypatch, fake)
    ensure_image(IMG)  # does not raise: docker run will fail the way it always did
    ensure_image(IMG)
    assert fake.calls == ["image", "pull", "image", "pull"]
    fake.pull_rc = 0
    ensure_image(IMG)
    ensure_image(IMG)
    assert (
        fake.calls[-2:] == ["image", "pull"] and IMG in sandbox._IMAGES_READY
    )  # and it is remembered once it works


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("docker", 1), FileNotFoundError("docker"), PermissionError("docker")]
)
def test_no_docker_or_a_hung_pull_never_raises_and_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def broken(cmd: list[str], **kw: Any) -> Any:
        raise error

    use(monkeypatch, broken)
    ensure_image(IMG)
    assert IMG not in sandbox._IMAGES_READY


def test_workers_that_start_together_pull_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker(
        present=False, pull=lambda: time.sleep(0.2)
    )  # a slow pull, while seven more workers arrive
    use(monkeypatch, fake)
    threads = [threading.Thread(target=ensure_image, args=(IMG,)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert fake.calls.count("pull") == 1


@pytest.mark.parametrize("entry", ["run_python_tests", "run_python_tests_rpc"])
def test_both_entry_points_prepare_the_image_before_anything_is_timed(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    order: list[str] = []
    monkeypatch.setattr(sandbox, "ensure_image", lambda image: order.append(f"ensure:{image}"))
    ok = SandboxResult(0, "", "", False)
    inner = "_" + entry

    def run(*args: Any, **kwargs: Any) -> SandboxResult:
        order.append("run")
        return ok

    monkeypatch.setattr(sandbox, inner, run)
    getattr(sandbox, entry)("code", "tests", image=IMG)
    assert order == [f"ensure:{IMG}", "run"]
