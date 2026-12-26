"""The Kubernetes sandbox backend (``EVALRY_RUNNER_BACKEND=kubernetes``), without a cluster.

What can be checked here: the settings fail closed, the pod and command carry every hardening field, a pass is only believed when
the pod's own exit code agrees, pods are always deleted, and orphans are found by their deadline. A fake ``kubectl`` (a script
that runs the driver locally and records an exit code) drives the real ``rpc`` relay end to end. It proves the plumbing, NOT the
isolation: that needs a cluster, see tests/sandbox/test_k8s_escape.py.
"""

import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from evalry.runner import k8s, sandbox
from evalry.runner.sandbox import SandboxFailure, run_python_tests_rpc

ENV = {"EVALRY_K8S_NAMESPACE": "evalry-sandbox", "EVALRY_K8S_RUNTIME_CLASS": "gvisor"}
SETTINGS = k8s.load_settings(ENV)
IMG = "python@sha256:" + "a" * 64
POD = "evalry-s-abc123"


# -- settings: every problem reported, nothing silently weaker ------------------------------------------------------------


def test_the_default_backend_is_docker_and_an_unknown_one_is_an_error() -> None:
    assert k8s.backend_name({}) == "docker"
    assert k8s.backend_name({"EVALRY_RUNNER_BACKEND": "kubernetes"}) == "kubernetes"
    with pytest.raises(k8s.K8sConfigError, match="must be one of docker, kubernetes"):
        k8s.backend_name({"EVALRY_RUNNER_BACKEND": "podman"})


def test_the_namespace_and_a_runtime_class_are_required_and_every_problem_is_reported_at_once() -> None:
    with pytest.raises(k8s.K8sConfigError) as e:
        k8s.load_settings({})
    assert "EVALRY_K8S_NAMESPACE" in str(e.value) and "EVALRY_K8S_RUNTIME_CLASS" in str(e.value)
    accepted = k8s.load_settings({"EVALRY_K8S_NAMESPACE": "s", "EVALRY_K8S_ALLOW_DEFAULT_RUNTIME": "1"})
    assert accepted.runtime_class is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("EVALRY_K8S_NAMESPACE", "Not_Valid"),
        ("EVALRY_K8S_RUNTIME_CLASS", "../x"),
        ("EVALRY_K8S_CONTEXT", "--kubeconfig=/etc/passwd"),  # must never be readable as a kubectl flag
        ("EVALRY_KUBECTL", "-x"),
        ("EVALRY_K8S_SECCOMP_LOCALHOST", "../../etc/shadow"),
    ],
)
def test_values_that_could_become_flags_or_paths_are_refused(name: str, value: str) -> None:
    with pytest.raises(k8s.K8sConfigError):
        k8s.load_settings({**ENV, name: value})


# -- the pod -------------------------------------------------------------------------------------------------------------


def manifest() -> dict[str, Any]:
    return k8s.pod_manifest(POD, IMG, "print(1)", 90, SETTINGS, {"PYTHONHASHSEED": "0"}, now=1000)


def test_the_pod_carries_every_hardening_field_the_docker_container_has() -> None:
    m = manifest()
    spec, c = m["spec"], m["spec"]["containers"][0]
    assert spec["runtimeClassName"] == "gvisor" and spec["restartPolicy"] == "Never"
    assert spec["automountServiceAccountToken"] is False and spec["enableServiceLinks"] is False
    assert spec["activeDeadlineSeconds"] == 90 and spec["terminationGracePeriodSeconds"] == 0
    assert spec["securityContext"] == {
        "runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534, "seccompProfile": {"type": "RuntimeDefault"},
    }  # fmt: skip
    assert c["securityContext"] == {
        "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]},
    }  # fmt: skip
    assert c["image"] == IMG and c["stdin"] is True and c["stdinOnce"] is True
    assert c["resources"]["limits"] == {"cpu": "1", "memory": "256Mi", "ephemeral-storage": "64Mi"}
    assert spec["volumes"] == [{"name": "work", "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}]
    for banned in ("hostNetwork", "hostPID", "hostIPC", "nodeName"):
        assert banned not in spec
    assert [e["name"] for e in c["env"]] == [
        "PYTHONHASHSEED"
    ]  # only what we set: nothing from the worker's environment
    assert m["metadata"]["namespace"] == "evalry-sandbox" and m["metadata"]["labels"][k8s.RUNNER_LABEL] == "1"
    assert m["metadata"]["annotations"] == {"evalry.deadline": "1090"}


def test_a_node_local_seccomp_profile_replaces_the_runtime_default_only_when_asked() -> None:
    s = k8s.load_settings({**ENV, "EVALRY_K8S_SECCOMP_LOCALHOST": "evalry/sandbox.json"})
    got = k8s.pod_manifest(POD, IMG, "x", 90, s, {})["spec"]["securityContext"]["seccompProfile"]
    assert got == {"type": "Localhost", "localhostProfile": "evalry/sandbox.json"}


def test_the_default_runtime_is_allowed_only_when_explicitly_accepted() -> None:
    s = k8s.load_settings({"EVALRY_K8S_NAMESPACE": "s", "EVALRY_K8S_ALLOW_DEFAULT_RUNTIME": "1"})
    assert "runtimeClassName" not in k8s.pod_manifest(POD, IMG, "x", 90, s, {})["spec"]


def test_the_command_runs_the_whole_pod_spec_as_the_override_and_keeps_the_pod_for_its_exit_code() -> None:
    cmd = k8s.run_cmd(POD, IMG, "print(1)", 90, SETTINGS, {"A": "1"}, now=1000)
    assert cmd[:3] == ["kubectl", "--namespace", "evalry-sandbox"] and "--rm" not in cmd and "-i" in cmd
    assert cmd[-4:] == ["--", "python", "-c", "print(1)"]
    (override,) = [a for a in cmd if a.startswith("--overrides=")]
    expected = k8s.pod_manifest(POD, IMG, "print(1)", 90, SETTINGS, {"A": "1"}, now=1000)
    assert json.loads(override.removeprefix("--overrides=")) == expected
    s = k8s.load_settings({**ENV, "EVALRY_K8S_CONTEXT": "prod-sandbox"})
    assert k8s.run_cmd(POD, IMG, "x", 90, s, {})[1:3] == ["--context", "prod-sandbox"]


# -- a pass must be confirmed by the pod ---------------------------------------------------------------------------------


def test_a_zero_is_believed_only_when_the_pod_recorded_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, int | None] = {"ok": 0, "lied": 3, "unknown": None}
    monkeypatch.setattr(k8s, "pod_exit_code", lambda name, s: recorded[name])
    assert sandbox._confirmed_exit("ok", 0, SETTINGS) == 0
    assert (
        sandbox._confirmed_exit("lied", 0, SETTINGS) == 3
    )  # the pod wins; a failing solution is never passed
    with pytest.raises(SandboxFailure, match="could not be confirmed"):
        sandbox._confirmed_exit("unknown", 0, SETTINGS)  # not scored, retried
    assert sandbox._confirmed_exit("unknown", 7, SETTINGS) == 7  # a non-zero needs no confirmation


# -- the real rpc relay through a fake kubectl ---------------------------------------------------------------------------

FAKE = """#!{python}
import json, os, subprocess, sys
state = os.environ["FAKE_K8S_STATE"]
argv = sys.argv[1:]
with open(state + "/calls.jsonl", "a") as f:
    f.write(json.dumps(argv) + "\\n")
args = [a for a in argv if a not in ("--namespace", "evalry-sandbox")]
mode = os.environ.get("FAKE_K8S_MODE", "")
if "run" in args:
    name = args[args.index("run") + 1]
    source = argv[argv.index("--") + 3].replace("/work", state + "/work-" + name)
    os.makedirs(state + "/work-" + name, exist_ok=True)
    code = subprocess.call([{python!r}, "-c", source])
    recorded = 3 if mode == "lie" else code
    if mode != "none":
        open(state + "/" + name + ".exit", "w").write(str(recorded))
    sys.exit(0 if mode == "lie" else code)
if "get" in args and "pod" in args:
    path = state + "/" + args[args.index("pod") + 1] + ".exit"
    exists = os.path.exists(path)
    sys.stdout.write(open(path).read() if exists else "")
    sys.exit(0 if exists else 1)
if "get" in args and "pods" in args:
    path = state + "/list.json"
    sys.stdout.write(open(path).read() if os.path.exists(path) else '{{"items": []}}')
    sys.exit(0)
sys.exit(0)  # delete, and anything else
"""


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "kubectl"
    script.write_text(FAKE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "state"
    state.mkdir()
    env = {
        **ENV,
        "EVALRY_RUNNER_BACKEND": "kubernetes",
        "EVALRY_KUBECTL": str(script),
        "FAKE_K8S_STATE": str(state),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return state


def calls(state: Path) -> list[list[str]]:
    return [json.loads(line) for line in (state / "calls.jsonl").read_text().splitlines()]


def test_a_passing_and_a_failing_solution_get_the_right_verdicts_through_the_k8s_path(fake: Path) -> None:
    ok = run_python_tests_rpc("def f():\n    return 1\n", "assert f() == 1")
    bad = run_python_tests_rpc("def f():\n    return 2\n", "assert f() == 1")
    assert ok.exit_code == 0 and not ok.timed_out
    assert bad.exit_code != 0 and not bad.timed_out
    runs = [c for c in calls(fake) if "run" in c]
    assert len(runs) == 4 and all(
        "--overrides=" in " ".join(c) for c in runs
    )  # two pods per job, never a docker call


def test_every_pod_is_deleted_after_a_run(fake: Path) -> None:
    run_python_tests_rpc("def f():\n    return 1\n", "assert f() == 1")
    deletes = [c for c in calls(fake) if "delete" in c]
    assert deletes, "no delete was issued"
    started = {c[c.index("run") + 1] for c in calls(fake) if "run" in c}
    assert started <= {a for c in deletes for a in c}  # both pods named in a delete


def test_a_client_that_lies_about_success_does_not_pass_the_solution(
    fake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_K8S_MODE", "lie")  # the client exits 0, the pod recorded 3
    assert run_python_tests_rpc("def f():\n    return 2\n", "assert f() == 1").exit_code == 3


def test_a_pass_that_cannot_be_confirmed_is_not_scored_and_the_pods_are_still_deleted(
    fake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_K8S_MODE", "none")
    with pytest.raises(SandboxFailure, match="could not be confirmed"):
        run_python_tests_rpc("def f():\n    return 1\n", "assert f() == 1")
    assert [c for c in calls(fake) if "delete" in c]


def test_inprocess_isolation_and_a_missing_namespace_are_refused(
    fake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="inprocess isolation is not available"):
        sandbox.run_python_tests("x = 1", "assert True")
    monkeypatch.delenv("EVALRY_K8S_NAMESPACE")
    with pytest.raises(k8s.K8sConfigError, match="EVALRY_K8S_NAMESPACE"):
        run_python_tests_rpc("x = 1", "assert True")


def test_only_pods_past_their_deadline_are_reaped(fake: Path) -> None:
    pods = [("old", "100"), ("fresh", "9999999999"), ("nodeadline", None)]
    items = [{"metadata": {"name": n, "annotations": ({"evalry.deadline": d} if d else {})}} for n, d in pods]
    (fake / "list.json").write_text(json.dumps({"items": items}))
    assert sandbox.reap_orphans(now=1000) == ["old"]
    assert any("delete" in c and "old" in c for c in calls(fake))
