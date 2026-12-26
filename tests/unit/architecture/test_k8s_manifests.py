"""The Kubernetes manifests in deploy/k8s keep their security promises (plan section 9) and name only settings the code reads.

No cluster is needed: these are plain YAML checks, so a later edit that drops a hardening line or hands a secret to the wrong pod
fails here. ``kubectl kustomize deploy/k8s/<dir>`` building cleanly is a separate, manual check (see deploy/k8s/README.md).
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
K8S = ROOT / "deploy" / "k8s"
SRC = ROOT / "src" / "evalry"
SKIP = {"examples"}  # templates that are never applied


def documents() -> list[tuple[Path, dict[str, Any]]]:
    out: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(K8S.rglob("*.yaml")):
        if path.parent.name in SKIP or path.name == "kustomization.yaml":
            continue
        out += [(path, d) for d in yaml.safe_load_all(path.read_text()) if d]
    return out


def pod_specs() -> list[tuple[str, dict[str, Any]]]:
    """(name, pod spec) for every Deployment, CronJob and Job."""
    specs = []
    for _, d in documents():
        name = d["metadata"]["name"]
        if d["kind"] in ("Deployment", "Job"):
            specs.append((name, d["spec"]["template"]["spec"]))
        elif d["kind"] == "CronJob":
            specs.append((name, d["spec"]["jobTemplate"]["spec"]["template"]["spec"]))
    return specs


def test_there_are_workloads_to_check() -> None:
    names = {n for n, _ in pod_specs()}
    assert {
        "evalry-api",
        "evalry-generator",
        "evalry-judge",
        "evalry-retention-purge",
        "evalry-migrate",
    } <= names


@pytest.mark.parametrize(("name", "spec"), pod_specs(), ids=[n for n, _ in pod_specs()])
def test_every_pod_is_hardened(name: str, spec: dict[str, Any]) -> None:
    sc = spec["securityContext"]
    assert sc["runAsNonRoot"] is True and sc["runAsUser"] != 0, name
    assert sc["seccompProfile"] == {"type": "RuntimeDefault"}, name
    assert spec["automountServiceAccountToken"] is False, f"{name} must not get a Kubernetes API token"
    for banned in ("hostNetwork", "hostPID", "hostIPC"):
        assert not spec.get(banned), f"{name}: {banned}"
    assert not [v for v in spec.get("volumes", []) if "hostPath" in v], f"{name} mounts a host path"
    for c in spec["containers"]:
        csc = c["securityContext"]
        assert csc["allowPrivilegeEscalation"] is False and csc["readOnlyRootFilesystem"] is True, name
        assert csc["capabilities"] == {"drop": ["ALL"]} and not csc.get("privileged"), name
        for part in ("requests", "limits"):
            assert {"cpu", "memory"} <= set(c["resources"][part]), f"{name}: {part}"
        assert c["image"] == "evalry", f"{name}: the image is set once, by digest, through kustomize"


def test_long_running_services_have_probes() -> None:
    for _, d in documents():
        if d["kind"] == "Deployment":
            for c in d["spec"]["template"]["spec"]["containers"]:
                assert "readinessProbe" in c and "livenessProbe" in c, d["metadata"]["name"]


def test_the_image_is_never_latest_and_must_be_replaced_before_use() -> None:
    kfiles = list(K8S.glob("*/kustomization.yaml"))
    assert kfiles
    for kfile in kfiles:
        for image in yaml.safe_load(kfile.read_text()).get("images", []):
            assert image["newTag"] != "latest" and "CHANGE-ME" in image["newTag"], kfile


def test_no_secret_is_applied_and_the_examples_hold_only_placeholders() -> None:
    assert not [p for p, d in documents() if d["kind"] == "Secret"], (
        "a Secret must not be in an applied manifest"
    )
    for d in yaml.safe_load_all((K8S / "examples" / "secrets.example.yaml").read_text()):
        for key, value in d["stringData"].items():
            assert "CHANGE-ME" in value, f"{d['metadata']['name']}.{key} looks like a real value"


def secret_refs(spec: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    for c in spec["containers"]:
        refs |= {e["secretRef"]["name"] for e in c.get("envFrom", []) if "secretRef" in e}
        refs |= {
            e["valueFrom"]["secretKeyRef"]["name"]
            for e in c.get("env", [])
            if "secretKeyRef" in e.get("valueFrom", {})
        }
    return refs


def test_each_pod_receives_only_its_own_secrets() -> None:
    refs = {n: secret_refs(s) for n, s in pod_specs()}
    assert refs["evalry-generator"] == {"evalry-generator"}
    assert refs["evalry-judge"] == {"evalry-judge"}
    for name in ("evalry-api", "evalry-retention-purge", "evalry-migrate"):
        assert not refs[name] & {"evalry-generator", "evalry-judge"}, f"{name} must never see a provider key"
    assert "evalry-operator" not in refs["evalry-api"], "the API must not hold the database admin credential"


def test_every_namespace_enforces_the_restricted_pod_security_standard() -> None:
    namespaces = {d["metadata"]["name"]: d for _, d in documents() if d["kind"] == "Namespace"}
    assert set(namespaces) == {"evalry", "evalry-sandbox"}
    for name, ns in namespaces.items():
        assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted", name


def test_the_sandbox_namespace_allows_no_traffic_at_all_and_caps_what_can_exist() -> None:
    inside = [d for _, d in documents() if d["metadata"].get("namespace") == "evalry-sandbox"]
    policies = [d for d in inside if d["kind"] == "NetworkPolicy"]
    assert len(policies) == 1, (
        "the sandbox namespace must have only the deny-all policy: no rule may open a path"
    )
    (deny,) = policies
    assert deny["spec"] == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
    kinds = {d["kind"] for d in inside}
    assert {"ResourceQuota", "LimitRange"} <= kinds


def test_the_worker_may_only_manage_pods_in_the_sandbox_namespace() -> None:
    docs = [d for _, d in documents()]
    (role,) = [d for d in docs if d["kind"] == "Role" and d["metadata"]["name"] == "evalry-sandbox-runner"]
    assert role["metadata"]["namespace"] == "evalry-sandbox"
    granted = {(r, v) for rule in role["rules"] for r in rule["resources"] for v in rule["verbs"]}
    assert granted == {("pods", v) for v in ("create", "get", "list", "watch", "delete")} | {
        ("pods/attach", "create")
    }
    assert not [d for d in docs if d["kind"] in ("ClusterRole", "ClusterRoleBinding")], (
        "no cluster-wide rights"
    )
    (binding,) = [d for d in docs if d["kind"] == "RoleBinding"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "evalry-worker", "namespace": "evalry"}]
    assert binding["roleRef"]["name"] == "evalry-sandbox-runner"


def test_network_is_denied_by_default_and_the_cloud_metadata_service_is_never_allowed() -> None:
    policies = [d for _, d in documents() if d["kind"] == "NetworkPolicy"]
    deny = [
        p
        for p in policies
        if p["spec"]["podSelector"] == {}
        and p["spec"]["policyTypes"] == ["Ingress", "Egress"]
        and "ingress" not in p["spec"]
        and "egress" not in p["spec"]
    ]
    assert deny, "a default-deny policy for the whole namespace is missing"
    for p in policies:
        for rule in p["spec"].get("egress", []):
            for to in rule["to"]:
                if "ipBlock" in to:
                    assert "169.254.169.254/32" in to["ipBlock"].get("except", []), p["metadata"]["name"]


@pytest.mark.parametrize(
    ("document", "source"),
    [
        ("evalry-config", "api/server.py"),
        ("evalry-generator-config", "generation/service.py"),
        ("evalry-judge-config", "judge/service.py"),
    ],
)
def test_every_setting_in_a_configmap_is_one_the_service_reads(document: str, source: str) -> None:
    code = (SRC / source).read_text()
    (cm,) = [d for _, d in documents() if d["kind"] == "ConfigMap" and d["metadata"]["name"] == document]
    for key in cm["data"]:
        assert key in code, f"{document}: {key} is not read by {source}"
