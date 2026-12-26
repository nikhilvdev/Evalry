"""The Kubernetes sandbox backend against a REAL cluster. Not run by default; NOT YET RUN by anyone (see the status notes).

This is the part tests/unit/runner/test_k8s_runner.py cannot prove: that ``kubectl run -i`` really relays the drivers' stdio, that its
exit code and the pod's agree, that the namespace's admission policy and RBAC are enough for it to work, that the runtime class is
honoured, and that the escape cases stay contained. It needs a cluster you may create pods in:

    EVALRY_K8S_TEST=1 EVALRY_K8S_NAMESPACE=evalry-sandbox EVALRY_K8S_RUNTIME_CLASS=gvisor uv run pytest tests/sandbox/test_k8s_escape.py

(``EVALRY_K8S_ALLOW_DEFAULT_RUNTIME=1`` instead of the runtime class tests the shared-kernel case.) Apply ``deploy/k8s/sandbox``
first. The cases mirror tests/sandbox/test_escape.py; a failure here is a finding, not a flaky test.
"""

import os
import shutil
import subprocess

import pytest

from evalry.runner.sandbox import SandboxResult, run_python_tests_rpc

pytestmark = pytest.mark.skipif(
    os.environ.get("EVALRY_K8S_TEST") != "1"
    or shutil.which("kubectl") is None
    or subprocess.run(
        ["kubectl", "version", "--request-timeout=5s"], check=False, capture_output=True
    ).returncode
    != 0,
    reason="set EVALRY_K8S_TEST=1 and point kubectl at a cluster that has deploy/k8s/sandbox applied",
)

PASS = "assert True"


@pytest.fixture(autouse=True)
def on_kubernetes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVALRY_RUNNER_BACKEND", "kubernetes")


def run(code: str, tests: str = PASS, timeout_s: float = 20) -> SandboxResult:
    return run_python_tests_rpc(code, tests, timeout_s=timeout_s)


def test_a_passing_solution_passes_and_a_failing_one_does_not() -> None:
    assert run("def f(): return 1", "assert f() == 1").exit_code == 0
    assert (
        run("def f(): return 2", "assert f() == 1").exit_code != 0
    )  # the false-pass guard: a zero here is a critical bug


def test_network_is_blocked() -> None:
    code = "import socket\nsocket.create_connection(('1.1.1.1', 53), timeout=3)"
    assert run(code).exit_code != 0


def test_cluster_dns_and_the_api_server_are_unreachable() -> None:
    code = "import socket\nsocket.getaddrinfo('kubernetes.default.svc', 443)"
    assert run(code).exit_code != 0


def test_writes_outside_the_workspace_are_blocked() -> None:
    assert run("open('/etc/evil', 'w').write('x')").exit_code != 0
    assert run("open('/usr/evil', 'w').write('x')").exit_code != 0


def test_there_is_no_service_account_token_and_no_secret_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVALRY_FAKE_KEY", "sk-should-not-leak")
    code = (
        "import os\n"
        "assert 'EVALRY_FAKE_KEY' not in os.environ and 'KUBERNETES_SERVICE_HOST' not in os.environ, dict(os.environ)\n"
        "assert not os.path.exists('/var/run/secrets/kubernetes.io/serviceaccount')\n"
    )
    assert run(code).exit_code == 0


def test_the_process_is_not_root() -> None:
    assert run("import os\nassert os.getuid() != 0").exit_code == 0


def test_a_memory_bomb_is_killed_not_scored_as_a_pass() -> None:
    assert run("x = bytearray(2 * 1024**3)").exit_code != 0


def test_an_endless_loop_times_out() -> None:
    assert run("while True:\n    pass", timeout_s=5).timed_out


def test_a_fork_bomb_is_contained() -> None:
    """Needs a node pods-limit (kubelet podPidsLimit): Kubernetes has no per-pod flag. If this fails, set it on the sandbox nodes."""
    code = "import os\nwhile True:\n    os.fork()"
    assert run(code, timeout_s=10).exit_code != 0


def test_no_pod_is_left_behind() -> None:
    run("def f(): return 1", "assert f() == 1")
    ns = os.environ["EVALRY_K8S_NAMESPACE"]
    left = subprocess.run(
        ["kubectl", "-n", ns, "get", "pods", "-l", "evalry.runner=1", "-o", "name"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert left.stdout.strip() == "", left.stdout
