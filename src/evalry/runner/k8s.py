"""Kubernetes backend for the sandbox (plan §7, §9): the same two-container ``rpc`` run, with a pod in place of each container.

Selected with ``EVALRY_RUNNER_BACKEND=kubernetes``. It replaces only what is Docker-specific in ``evalry.runner.sandbox`` (the
command that starts a container, killing it, finding orphans); the relay, time budget, output limits and boot handshake are the
same code. The worker runs ``kubectl run -i`` per pod and talks to it over the attached stdio, exactly as it does with
``docker run -i``, so no Docker daemon or socket is needed on the worker.

Safety rules, all fail-closed:

- The namespace is required, and so is a runtime class (gVisor, Kata) unless ``EVALRY_K8S_ALLOW_DEFAULT_RUNTIME=1`` says a shared
  kernel is accepted. A setting that cannot be honoured is an error, never a silent fallback to weaker isolation.
- A pass is only believed when the pod's own recorded exit code agrees (``pod_exit_code``): a wrong "0" from the client would
  score a failing solution as a pass. If it cannot be confirmed the job fails and is retried; it is never scored.
- Pods carry an ``activeDeadlineSeconds``, so the kubelet kills them even if the worker died.

Known differences from the Docker runner (not hidden): the process limit (``--pids-limit``) and ulimits are node settings in
Kubernetes (``podPidsLimit``), not per pod, so they cannot be asserted from here; the shipped seccomp profile applies only if an
operator distributes it to the nodes (``EVALRY_K8S_SECCOMP_LOCALHOST``), otherwise the runtime default applies. Never run
against a cluster by the author of this module: see ``tests/sandbox/test_k8s_escape.py``.
"""

import json
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

RUNNER_LABEL = "evalry.runner"
_DNS = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_TOOL = re.compile(
    r"^(/|[A-Za-z0-9])[A-Za-z0-9._/-]{0,127}$"
)  # a name or an absolute path; never starts with "-"
_CONTEXT = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,251}$"
)  # starts alphanumeric, so it can never look like a kubectl flag
BACKENDS = ("docker", "kubernetes")


class K8sConfigError(ValueError):
    """The Kubernetes runner is selected but cannot be used as configured. The message says what to set."""


@dataclass(frozen=True)
class K8sSettings:
    namespace: str
    runtime_class: str | None
    context: str | None = None
    kubectl: str = "kubectl"
    seccomp_localhost: str | None = None


def backend_name(env: Mapping[str, str]) -> str:
    name = env.get("EVALRY_RUNNER_BACKEND") or "docker"
    if name not in BACKENDS:
        raise K8sConfigError(f"EVALRY_RUNNER_BACKEND must be one of {', '.join(BACKENDS)}, not {name!r}.")
    return name


def load_settings(env: Mapping[str, str]) -> K8sSettings:
    problems: list[str] = []
    namespace = env.get("EVALRY_K8S_NAMESPACE", "")
    if not _DNS.fullmatch(namespace):
        problems.append(
            "EVALRY_K8S_NAMESPACE is required: the dedicated sandbox namespace (a lowercase DNS label, for example evalry-sandbox)."
        )
    runtime = env.get("EVALRY_K8S_RUNTIME_CLASS") or None
    if runtime is None and env.get("EVALRY_K8S_ALLOW_DEFAULT_RUNTIME") != "1":
        problems.append(
            "EVALRY_K8S_RUNTIME_CLASS is required (a RuntimeClass such as gvisor); set EVALRY_K8S_ALLOW_DEFAULT_RUNTIME=1 only "
            "if running untrusted code on the node's shared kernel is accepted (single-tenant pilot only)."
        )
    elif runtime is not None and not _DNS.fullmatch(runtime):
        problems.append("EVALRY_K8S_RUNTIME_CLASS must be a RuntimeClass name such as gvisor.")
    context = env.get("EVALRY_K8S_CONTEXT") or None
    if context is not None and not _CONTEXT.fullmatch(context):
        problems.append("EVALRY_K8S_CONTEXT must be a kubeconfig context name.")
    kubectl = env.get("EVALRY_KUBECTL") or "kubectl"
    if not _TOOL.fullmatch(kubectl):
        problems.append("EVALRY_KUBECTL must be the name or path of the kubectl binary.")
    profile = env.get("EVALRY_K8S_SECCOMP_LOCALHOST") or None
    if profile is not None and (not _PROFILE.fullmatch(profile) or ".." in profile):
        problems.append(
            "EVALRY_K8S_SECCOMP_LOCALHOST must be a profile path relative to the kubelet's seccomp directory."
        )
    if problems:
        raise K8sConfigError("Kubernetes runner is not configured:\n- " + "\n- ".join(problems))
    return K8sSettings(namespace, runtime, context, kubectl, profile)


def pod_manifest(
    name: str,
    image: str,
    source: str,
    deadline_s: float,
    s: K8sSettings,
    env: Mapping[str, str],
    now: float | None = None,
) -> dict[str, Any]:
    """One hardened pod per process, the equivalent of ``sandbox._docker_cmd``: no network (also denied by the namespace's
    policy), non-root, read-only root, no service account token, capped resources, a small memory-backed workspace."""
    if not _DNS.fullmatch(name):
        raise K8sConfigError(f"Pod name {name!r} is not a valid Kubernetes name.")
    now = time.time() if now is None else now
    seccomp: dict[str, str] = (
        {"type": "Localhost", "localhostProfile": s.seccomp_localhost}
        if s.seccomp_localhost
        else {"type": "RuntimeDefault"}
    )
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "activeDeadlineSeconds": max(1, int(deadline_s)),  # the kubelet ends it even if our worker died
        "terminationGracePeriodSeconds": 0,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,  # no service address variables: the environment holds only what we set
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534, "seccompProfile": seccomp},
        "containers": [{
            "name": name, "image": image, "imagePullPolicy": "IfNotPresent",  # images are pinned by digest
            "stdin": True, "stdinOnce": True,
            "env": [{"name": k, "value": v} for k, v in env.items()],
            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
            "resources": {
                "requests": {"cpu": "100m", "memory": "64Mi"},
                "limits": {"cpu": "1", "memory": "256Mi", "ephemeral-storage": "64Mi"},
            },
            "volumeMounts": [{"name": "work", "mountPath": "/work"}],
        }],
        "volumes": [{"name": "work", "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}],
    }  # fmt: skip
    if s.runtime_class:
        spec["runtimeClassName"] = s.runtime_class
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {
            "name": name, "namespace": s.namespace, "labels": {RUNNER_LABEL: "1", "app.kubernetes.io/part-of": "evalry"},
            "annotations": {"evalry.deadline": str(int(now + deadline_s))},
        },
        "spec": spec,
    }  # fmt: skip


def _base(s: K8sSettings) -> list[str]:
    return [s.kubectl, *(["--context", s.context] if s.context else []), "--namespace", s.namespace]


def run_cmd(
    name: str,
    image: str,
    source: str,
    deadline_s: float,
    s: K8sSettings,
    env: Mapping[str, str],
    now: float | None = None,
) -> list[str]:
    """``kubectl run -i`` with the full pod as the override, so every field above is the one that applies. No ``--rm``: the
    pod is kept until its exit code has been read, then deleted by ``delete_pods``."""
    manifest = pod_manifest(name, image, source, deadline_s, s, env, now)
    return [
        *_base(s), "run", name, f"--image={image}", "--restart=Never", "-i", "--quiet", "--pod-running-timeout=60s",
        f"--overrides={json.dumps(manifest)}", "--", "python", "-c", source,
    ]  # fmt: skip


def _kubectl(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(argv, check=False, capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired):
        return (
            None  # a cluster that stops answering must not hang the worker; callers treat this as "unknown"
        )


def delete_pods(names: list[str], s: K8sSettings, *, wait_s: float = 30) -> bool:
    """Delete pods at once and wait until they are gone. True when the cluster says they are."""
    if not names:
        return True
    done = _kubectl(
        [*_base(s), "delete", "pod", *names, "--ignore-not-found", "--grace-period=0", "--force", "--wait=true", f"--timeout={int(wait_s)}s"],
        wait_s + 15,
    )  # fmt: skip
    return done is not None and done.returncode == 0


def pod_exit_code(name: str, s: K8sSettings) -> int | None:
    """The exit code the pod recorded for its container, or None when it has none (never ran, still running, pod gone)."""
    got = _kubectl(
        [
            *_base(s),
            "get",
            "pod",
            name,
            "-o",
            "jsonpath={.status.containerStatuses[0].state.terminated.exitCode}",
        ],
        30,
    )
    if got is None or got.returncode != 0 or not got.stdout.strip().lstrip("-").isdigit():
        return None
    return int(got.stdout.strip())


def list_expired(now: float, s: K8sSettings) -> list[str]:
    """Runner pods whose deadline has passed (their worker died or hung). A pod without a readable deadline is not ours to judge."""
    got = _kubectl([*_base(s), "get", "pods", "-l", f"{RUNNER_LABEL}=1", "-o", "json"], 30)
    if got is None or got.returncode != 0:
        return []
    try:
        items = json.loads(got.stdout)["items"]
    except (ValueError, KeyError, TypeError):
        return []
    expired = []
    for pod in items:
        try:
            if float(pod["metadata"]["annotations"]["evalry.deadline"]) < now:
                expired.append(str(pod["metadata"]["name"]))
        except (KeyError, TypeError, ValueError):
            continue
    return expired
