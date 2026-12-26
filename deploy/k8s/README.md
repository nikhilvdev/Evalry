# Evalry on Kubernetes

Manifests for the **control plane**: the API, the generator service, the optional judge service, the retention purge and the
database migration. They are cloud-neutral (the cloud, cluster and identity provider are still open decisions, plan section 23) and
**have not been applied to a real cluster**: they build with `kubectl kustomize` and pass the checks in
`tests/unit/architecture/test_k8s_manifests.py`, nothing more. Treat them as a reviewed starting point for staging.

## Workers and the Kubernetes runner (experimental, never run on a cluster)

By default workers grade with `docker run`, so they need a Docker daemon and stay on dedicated Linux hosts (as in
`deploy/docker-compose.yml`). A Docker socket in a pod would be root on the node, so that is not an option on Kubernetes.

The alternative is the **Kubernetes runner**: set `EVALRY_RUNNER_BACKEND=kubernetes` on a worker and every sandbox container becomes a
pod in a dedicated namespace, started with `kubectl run -i` and talked to over the same attached stdio. The relay, time budget,
output limits and boot handshake are the Docker runner's own code. The worker then needs `kubectl` and the `evalry-worker` identity
(`sandbox/rbac.yaml`), not a Docker daemon.

| Setting | Meaning |
| --- | --- |
| `EVALRY_RUNNER_BACKEND` | `docker` (default) or `kubernetes` |
| `EVALRY_K8S_NAMESPACE` | required: the sandbox namespace (`evalry-sandbox` from `sandbox/`) |
| `EVALRY_K8S_RUNTIME_CLASS` | required: a RuntimeClass such as `gvisor` (see `examples/runtimeclass.example.yaml`); or `EVALRY_K8S_ALLOW_DEFAULT_RUNTIME=1` to accept the nodes' shared kernel (single-tenant pilot only) |
| `EVALRY_K8S_CONTEXT`, `EVALRY_KUBECTL` | optional kubeconfig context and kubectl path |
| `EVALRY_K8S_SECCOMP_LOCALHOST` | optional node-local seccomp profile (relative to the kubelet's seccomp directory); default is the runtime's |

A worker refuses to start on a missing or invalid setting. What it deliberately does not do:

- **A pass is only believed when the pod's own recorded exit code agrees**; a client that reports 0 for a pod that failed cannot pass a
  solution. If the code cannot be read, the job is retried, never scored.
- **Only `rpc` isolation** works (pod start-up would eat an `inprocess` job's time budget). Tier 3 and 4 tasks, `node-check` and
  `--require-node-check` are Docker-only and are refused or unavailable on this backend.
- **Not the same limits as Docker.** Process and file limits are node settings in Kubernetes (`podPidsLimit`), not per pod, and the
  shipped seccomp profile applies only if you put it on the nodes. Set `podPidsLimit` on the sandbox nodes before relying on it.
- **The boundary is the namespace, not the worker.** `sandbox/` enforces Pod Security `restricted`, denies all pod network traffic,
  caps pods and CPU/memory with a quota and limit range, and gives the worker rights to create, watch, attach to and delete pods
  there and nothing else. A compromised worker still cannot create a privileged pod.

**Not done and not verified:** it has never run against a cluster (none here), so `kubectl run -i`'s stdio relay, its exit-code
behaviour, the RBAC set and the runtime class are all unproven. Run `tests/sandbox/test_k8s_escape.py` against a cluster that has
`deploy/k8s/sandbox` applied before trusting any of it, and treat a failure there as a finding. There is also no worker image
(it needs a pinned `kubectl`) and no worker Deployment yet.

## Layout

| Path | What |
| --- | --- |
| `base/` | namespace (Pod Security `restricted`), service accounts, config, API (2 replicas), generator (2 replicas), PDBs, default-deny network policies |
| `judge/` | optional: the judge service. Needs `base/` too |
| `jobs/` | the daily retention purge (CronJob); `migrate-job.yaml` is applied by hand |
| `sandbox/` | experimental: the sandbox namespace, its policies and the worker's narrow RBAC for the Kubernetes runner |
| `examples/` | templates only, never applied: Secrets, an Ingress and a RuntimeClass |

## Deploying

1. **Image.** Build from the repo root (`docker build -f deploy/Dockerfile.generator .`; it holds the whole package, so the same image
   runs `evalry-api`, `evalry-generator`, `evalry-judge` and the `evalry` CLI). Scan and sign it (`deploy/scan-images.sh`,
   `deploy/sign-images.sh`), push it, and make your own overlay that lists `../base` (and `../judge`, `../jobs`) and sets it **once, by
   digest**: `kustomize edit set image evalry=registry.example/evalry@sha256:<digest>`.
2. **Settings.** Replace every `CHANGE-ME` in `base/config.yaml` (and `judge/judge.yaml`, `base/networkpolicy.yaml`) through your
   overlay. The services refuse to start on an invalid value, and there are no default models or prices.
3. **Secrets.** Create the four Secrets from `examples/secrets.example.yaml` with your secret manager. Each pod gets only its own:
   the provider key exists only in `evalry-generator` and `evalry-judge`, and the database admin credential only in `evalry-operator`
   (never the API).
4. **Database.** PostgreSQL itself is not deployed here (use a managed service or your own operator). Create the roles as
   `deploy/postgres-init/01-app-role.sh` does, then run the migration:
   `kubectl -n evalry delete job evalry-migrate --ignore-not-found && kubectl apply -f deploy/k8s/jobs/migrate-job.yaml`.
5. **Apply:** `kubectl apply -k <your overlay>`. For the judge, first create its rubric from the **approved** file:
   `kubectl -n evalry create configmap evalry-judge-rubric --from-file=rubric.md=<file>`.
6. **Expose.** `examples/ingress.example.yaml` is a starting point; TLS is required (the services do not terminate it) and the
   generator and judge hosts should be limited to the worker network.

Check before applying: `kubectl kustomize deploy/k8s/base` (and `judge`, `jobs`) builds, and `uv run pytest tests/unit/architecture/test_k8s_manifests.py`.

## Limits to know

- **Never applied to a cluster.** Server-side schema validation, admission (Pod Security), the network policies and the probes are
  untested in a running cluster.
- **Network policy egress is broad on purpose.** PostgreSQL, object storage and the identity provider have no decided addresses, so
  egress to those ports is "any address except the cloud metadata service". Replace it with real CIDRs. Policies only work on a CNI
  that enforces them.
- **No autoscaling, no resource tuning.** Requests and limits are starting values.
- **No backups, replication, or object-store setup**; those are the plan section 17 items and depend on the cloud.
- **TLS to PostgreSQL** is a DSN setting (`sslmode=verify-full` in the template); the certificates are yours to provide.
- **Plugins**: `EVALRY_GEN_PLUGIN` needs the plugin installed in the image; this image has none.
