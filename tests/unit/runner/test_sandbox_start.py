"""The rpc runner's two phases: Docker getting the containers running, then the solution and tests running against the budget.

Fake containers (plain Python processes that announce themselves late, never, or die) stand in for Docker, so these run
anywhere. The bug they pin down: the old runner started the solution's clock before Docker had started the containers, so a slow
start under load timed out a solution that had not begun, and the timeout scored it 0.
"""

import re
import sys
import time
from pathlib import Path

import pytest

from evalry.runner import sandbox
from evalry.runner.sandbox import BOOT_MARKER, DOCKER_FAILURE, SandboxResult, run_python_tests_rpc

PKG = Path(sandbox.__file__).parent


def script(*, boot_after: float | None = 0.0, run: float = 0.0, stderr: str = "", code: int = 0) -> str:
    """A fake container: wait, announce it is running (unless ``boot_after`` is None), run, write some stderr, exit."""
    boot = (
        ""
        if boot_after is None
        else f"time.sleep({boot_after}); sys.stderr.write('EVALRY-BOOT\\n'); sys.stderr.flush()"
    )
    return f"import sys, time\n{boot}\ntime.sleep({run})\nsys.stderr.write({stderr!r}); sys.stderr.flush()\nsys.exit({code})"


def fake_containers(monkeypatch: pytest.MonkeyPatch, *, s: str, t: str) -> None:
    def cmd(name: str, image: str, source: str, *, deadline_s: float = 120) -> list[str]:
        return [sys.executable, "-c", s if name.startswith("evalry-s-") else t]

    monkeypatch.setattr(sandbox, "_docker_cmd", cmd)
    monkeypatch.setattr(
        sandbox, "_kill_and_wait", lambda *names, **kw: None
    )  # these containers are plain processes


def run(timeout_s: float) -> tuple[SandboxResult, float]:
    began = time.monotonic()
    result = run_python_tests_rpc("code", "tests", timeout_s=timeout_s)
    return result, time.monotonic() - began


LONG = script(boot_after=0.0, run=30)  # a solution side that keeps serving until the host stops it


def test_a_slow_start_does_not_use_up_the_solutions_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_containers(
        monkeypatch, s=LONG, t=script(boot_after=1.0, run=0.1)
    )  # takes 1s to start, 0.1s to run, with 0.5s allowed
    result, took = run(timeout_s=0.5)
    assert (result.exit_code, result.timed_out) == (0, False), (
        result
    )  # the old runner timed this out and scored it 0
    assert took < 5


def test_a_solution_that_really_runs_too_long_still_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_containers(monkeypatch, s=LONG, t=script(boot_after=0.0, run=30))
    result, took = run(timeout_s=0.3)
    assert result == SandboxResult(-1, "", "", True) and took < 5


def test_the_budget_counts_from_the_later_of_the_two_containers_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_containers(
        monkeypatch, s=script(boot_after=1.0, run=30), t=script(boot_after=0.0, run=30)
    )  # the solution side is slow
    result, took = run(timeout_s=0.4)
    assert result.timed_out and 1.0 <= took < 5  # it waited for S to start, then gave the solution its 0.4s


def test_a_start_that_never_happens_is_a_docker_failure_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox, "STARTUP_TIMEOUT_S", 0.4)
    fake_containers(monkeypatch, s=script(boot_after=None, run=30), t=script(boot_after=0.0, run=30))
    result, took = run(timeout_s=10)
    assert (result.exit_code, result.timed_out) == (DOCKER_FAILURE, False)
    assert "did not start" in result.stderr and took < 5


def test_a_container_that_dies_while_starting_ends_the_wait_with_its_own_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox, "STARTUP_TIMEOUT_S", 30)
    fake_containers(monkeypatch, s=script(boot_after=None, run=30), t=script(boot_after=None, code=125))
    result, took = run(timeout_s=10)
    assert (
        result.exit_code == 125 and not result.timed_out and took < 5
    )  # it did not sit out the 30s start-up limit


def test_the_boot_marker_is_not_part_of_the_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_containers(monkeypatch, s=LONG, t=script(boot_after=0.0, stderr="assert f(1) == 2\n", code=1))
    result, _ = run(timeout_s=5)
    assert (result.exit_code, result.stderr) == (1, "assert f(1) == 2\n")


def test_a_solution_that_prints_the_marker_later_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    forged = script(boot_after=None, run=30)  # never boots itself
    fake_containers(monkeypatch, s=forged, t=script(boot_after=0.0, run=30))
    monkeypatch.setattr(sandbox, "STARTUP_TIMEOUT_S", 0.4)
    assert (
        run(timeout_s=10)[0].exit_code == DOCKER_FAILURE
    )  # only a driver's first bytes count, so S cannot claim to be up


@pytest.mark.parametrize("driver", ["_driver_s.py", "_driver_t.py"])
def test_each_driver_announces_itself_before_it_does_anything_else(driver: str) -> None:
    src = (PKG / driver).read_text()
    marker = BOOT_MARKER.decode().strip()
    main = src[src.index("def main()") :]
    assert marker in main and main.index(marker) < main.index("os.fdopen"), (
        "the boot marker must be the first thing main() does"
    )
    assert "init = json.loads(sys.stdin.readline())" in main and main.index(marker) < main.index(
        "init = json.loads"
    )


def test_docker_failures_use_the_codes_docker_uses_and_no_driver_does() -> None:
    assert DOCKER_FAILURE == 125
    for driver in ("_driver_s.py", "_driver_t.py"):
        pairs = re.findall(r"sys\.exit\((\d+)\)|problems\.append\((\d+)\)", (PKG / driver).read_text())
        codes = {int(n) for pair in pairs for n in pair if n}
        assert codes and not codes & {125, 126, 127}, f"{driver} uses {sorted(codes)}"
