# Changelog
## 0.0.2 - unreleased

### Added
- Persistent SQLite storage for local development (`./evalry.db` when no database is set; staging and production still require
  PostgreSQL), and a local trial stack (`scripts/local_stack.py`: Postgres in Docker, the API in dev mode, tokens you mint).
- SAML sign-in (service-provider initiated, signed assertions, replay cache shared through PostgreSQL) and recovery tools.
- Tenant controls: worker keys bound to a tenant with their own database logins, worker attestations and advisory gates, audit
  exports, concurrency, queued-job, spend and storage quotas (queue limits are enforced atomically), code retention with scheduled
  deletion, and audited erasure of a dataset version.
- `evalry api`: a command for every API operation, generated from the API contract.
- Open-model backends for the generator and judge services through Ollama (`EVALRY_GEN_BACKEND=ollama`,
  `EVALRY_JUDGE_BACKEND=ollama`), and generator plugins (`EVALRY_GEN_PLUGIN`). A local judge was calibrated and a local baseline
  recorded with them (dev environment only).
- An experimental Kubernetes runner and kustomize manifests under `deploy/k8s`. Off by default; it has never run on a cluster.
- A pilot task intake checklist (`docs/pilot/task-intake-checklist.md`).

### Changed
- The README and package metadata now describe the current platform and render on PyPI (the 0.0.1 page had no description).
- `docs/pilot/ci-gate.md` no longer says Evalry is unpublished.

## 0.0.1 - 2026-12-14

### Fixed
- Intermittent grading failures under load. The rpc runner started the solution's clock when it launched the two `docker run`
  clients, so a slow container start (seen as 2 in 1,070 runs with 8 parallel workers, and the first job on a cold node) used up
  the solution's whole budget: a trivial task "timed out", scored 0 and, in a hard gate, blocked a release. Each driver now
  announces itself on stderr as its first act, the budget starts when both containers are running, and a start that does not
  happen within 60 seconds is reported as a Docker failure (exit 125), not as a timeout. Docker's own exit codes (125 to 127) now
  raise `SandboxFailure` in the grader instead of being scored 0, so the job is retried and, if Docker stays down, fails visibly;
  the failure is never cached. A start slower than 5 seconds is logged. Still scored as before: a wrong answer, a solution that
  runs too long once started, and a kill for memory. Not covered: the in-process (advisory) runner keeps its old timing.
- The eval gate failed intermittently on a cold sandbox. `docker run` pulls a missing image itself, so on a fresh runner or worker
  node the pull happened inside the 10-second grading timeout: the first task timed out, scored 0, and the hard gate blocked a pull
  request over a task that was never graded (seen on pull requests and on pushes to main, with the code unchanged). The sandbox now
  pulls the pinned image once per process before any timer starts (`ensure_image`, one pull even when several workers start
  together). It is best effort: a failed or hung pull is logged and `docker run` fails exactly as before. Images a repository task
  names are not covered yet.

### Changed
- Reference validation now has a worker path. `evalry dataset-validate` (migration 0014, `evalry.datasets.validation`) finds dataset
  versions whose latest report says `reference_validation` did not run, reads the full version with a worker role (held-out items
  included, and checked against the hash recorded at creation), runs each reference and stub in the sandbox with `rpc` isolation, and
  appends a new report that carries every other check's result over unchanged and records `ran_by` and `ran_at`. A sandbox that
  cannot run (a known-good check fails, Docker exits 125 to 127) raises `SandboxUnavailable` and records nothing, so a Docker outage
  never leaves an immutable version failed for good. Two workers cannot both file a verdict (an advisory lock and a guarded insert),
  and worker roles can read and append reports but not change them; scoped workers are bound to their mapped tenants. `CheckReport`
  gained `ran_by` (default `api`), and a blocked approval now audits the names of the blocking checks instead of their full text,
  which the audit log would have refused when long.
- `tests/unit/` (45 files in one folder) now mirrors the source: `tests/unit/<package>/` for each `evalry/<package>/`, plus
  `architecture/` for the layout guards. What tests used to import from each other (`Env`, `keypair`, `run_json`, the dataset item
  builders, the path to `tests/golden`) is in `tests/helpers/`, and the `keypair` and `env` fixtures are in `tests/conftest.py`, so
  no test imports another. All tests still run (613 now, four of them guarding this layout).
- `evalry/access/store.py` (791 lines, one `ScopedStore` class with about 60 methods across nine domains) is now a package: `errors`,
  `model` (roles, actions, principals), `store` (`Store`, which owns the state), and `scoped/` where `ScopedStore` is assembled
  from one mixin per domain (projects, runs, suites, datasets, judges, labeling, disputes, monitoring) on a small `ScopedBase` that
  holds the role check every operation goes through. The public names are now imported from `evalry.access` instead of
  `evalry.access.store`; behaviour, method names and audit events are unchanged.
- `evalry/cli.py` (643 lines, every subcommand built in one function) is now the `evalry/cli/` package: one module per area under
  `cli/commands/` (grade, compare, gate, worker, node, snapshot, judge, reports, admin), each registering its own subcommands,
  with `parser.py`, `common.py` and an `api_client.py` that replaces the duplicated HTTP and error handling of `health` and
  `monitor`. The `evalry` command, `python -m evalry.cli` and `evalry.cli.main` are unchanged, and the `--help` text of every
  subcommand is byte-identical; only the order of the subcommand list in `evalry --help` is now grouped by area.
- Top-level modules moved into packages; `evalry/` now holds only `log.py` and `schemas.py` besides its packages.
  `evalry.datasets` is now a package (the registry model is re-exported, so `from evalry import datasets` still works) with
  `evalry.datasets.checks` (was `evalry.dataset_checks`); `evalry.labeling`, `.disputes`, `.health` and `.monitoring` are now
  `evalry.evalops.*`; `evalry.repo_tasks` is `evalry.tasks.repo` and `evalry.safepath` is `evalry.tasks.safepath`;
  `evalry.images` is `evalry.runner.images`. No behaviour changed.
- Gate exceptions are refused unless `EVALRY_ALLOW_GATE_EXCEPTIONS=1` (policy: no bypass). With exceptions set and the switch
  off, `decide()` raises `ValueError`, so the CLI, `gate_run` and the API refuse them. The test suite turns the switch on.

### Added
- The first release is `0.0.1`: `pyproject.toml`, `evalry.__version__` and `uv.lock` all say it, and this heading is the entry the release workflow looks for. A test (`tests/unit/architecture/test_release_version.py`) now fails an ordinary pull request when those four places disagree, instead of the release job failing after the tag is pushed.
- GitHub Sponsors: `.github/FUNDING.yml` adds the Sponsor button to the repository, the README links to the sponsors page, and the package metadata carries a `Sponsor` URL.
- `SECURITY.md`: how to report a vulnerability privately (by email), what is in and out of scope, and what response to expect. The response times are targets for a one-person project, not guarantees.
- A logo (`docs/assets`): the mark, and the name in light and dark versions that the README picks by theme. The name is drawn as outlines, so it does not depend on installed fonts. `make_logo.py` regenerates the files.
- Health trends. Eval health now includes the latest suite's last 20 runs as points (solved share, saturated share, tasks never
  solved, flakiness against the runs before it, cost per solved task) and gate decisions by week, all derived from the runs and
  decisions already stored, so no new instrumentation or storage. Each metric gets a direction from the newer half of the window
  against the older half (at least 4 values). New warnings: flakiness rising (up 2 points or more) and saturation rising (up 10
  points or more), both before they reach the existing critical thresholds, and an info note when cost per solved task is up by
  half. A falling score is shown but not raised, since a model change is not an eval fault. The text report draws a sparkline per
  metric and the HTML report an inline SVG one (no scripts, nothing loaded). The field is optional, so older clients still parse the
  response. Not done: runs of different suites are not joined, flakiness is "ever scored differently", so it only rises, and the
  window is fixed at 20 runs.
- Baselines from the command line: `evalry baseline-approve`, `baseline-retire` and `baseline-list` (the last follows every page and
  hides retired baselines unless `--all`). They use the same token, HTTPS rule and exit codes as the other API commands, and are
  tested against the real API in process as well as against a fake network. Not done: a command to run a regression gate (CI
  uses the API), and a `baseline-show` for one baseline.
- Baseline retirement (migration 0020). `PUT /baselines/{id}/retirement` (approver role) records who retired a baseline, when and why
  as a separate immutable row, so the baseline itself never changes. A regression gate that names a retired baseline is refused
  with 409 and records nothing (`decide_regression` refuses it too); decisions made earlier are left as signed. A baseline is
  retired once, with no undo, and the same request again is a safe retry while a different reason is a conflict. Reads of a baseline
  show its `retirement` once it has one (absent before, so existing responses are unchanged). Eval health lists retired baselines,
  counts only those in use for the latest suite, and warns when every baseline of the suite is retired. Not done: a time-limited
  baseline that retires itself, and a `baseline` command in the CLI (the API only).
- Getting a dataset from files to an approver: `evalry dataset-from-tasks` (task files to a dataset file with provenance on every
  item, a split fixed by each id's own hash so a held-out item can never move into dev in a later version, and a generated
  do-nothing stub so reference validation also catches tests that check nothing), `dataset-check` (the quality checks locally,
  with `--sandbox` also reference validation in Docker; exits 1 on anything that blocks approval, a pending sandbox check is not
  one), `dataset-push` and `dataset-move` (the API, with next steps printed). The seed suite is now also a dataset that passes every
  check with the real sandbox (107 references pass, 107 stubs fail); this found two card-shaped numbers in its tests, which were
  changed rather than the scan weakened.
- A starter suite, `suites/seed-python`: 107 synthetic tier-1 Python tasks in 12 areas and three difficulties, each with hidden tests
  and a reference solution, enough for a regression gate (which needs 100). Checked without Docker (every reference passes, a
  do-nothing stub fails, prompts name their functions and never paste a test) and in the real `rpc` sandbox. An opt-in end-to-end
  test (`EVALRY_SEED_FULL=1`) runs a baseline and three candidates through the API, workers, sandbox and regression gate on it: the
  same-quality run passes, a 2-of-107 regression is noise, a 30-of-107 regression blocks. `evalry suite-push` validates a directory
  of task files and stores it as an immutable suite version through the API. The suite is public and synthetic, so it is for
  exercising the platform and spotting regressions, not for ranking models. One end-to-end run in six showed a reference scoring
  below 1.0 once and was not reproduced; the test now names the sample and its evidence if it recurs.
- Eval health covers what phase 3 added (`GET /eval-health`, `evalry health`, the HTML dashboard). New sections: **baselines**
  (approved, age, whether the latest suite has one), **regression gates** (recent decisions with their interval, slice warnings),
  **datasets** (versions by state, those waiting on the sandbox validation or stopped by a check) and **held-out coverage** (gradable
  tasks against what the latest run graded, and decisions by gates that required it). New issues: a suite with no approved baseline
  (a warning once it has 100 tasks, info before), a baseline over 60 days old, the latest regression gate blocking, versions waiting
  over a day for validation, no approved dataset, and a run that left held-out tasks ungraded. The new fields have defaults, so a
  client built before them still reads a response. Not done: trends over time and per-task views.
- Baselines and the regression gate (migration 0019, `evalry.gates.baseline`, `evalry.gates.regression`; plan §6, §8). A baseline
  is an approved, immutable pointer to a stored run with approver, date and environment (`PUT /baselines/{id}`, approver role); only
  a run the platform graded itself qualifies (new `RunRecord.platform_graded`, set when the API assembles a queued run and forced
  off on uploads), with `rpc` isolation. `POST /runs/{id}/regression-gate` takes a `RegressionGateRule` naming the baseline,
  the grader version, a threshold, alpha and seed, runs a paired bootstrap over tasks, and blocks only when the whole interval of
  the change is below minus the threshold. Not comparable runs (suite, dataset, tasks, grader, isolation) block; underpowered runs
  (under 100 tasks or 5 samples per task) and baselines from another environment are refused with 409 and record nothing.
  Slices (language and tags, 10 tasks or more) add warnings and never block. Decisions gain `baseline_id`, `delta` and `warnings`,
  all omitted while empty so existing signatures hold; signing and audit now share `finalize`. Not done: advisory regression gates,
  per-task baselines, re-baselining on a provider model change, and a way to retire a baseline.
- Gates can require held-out tasks by tag (migration 0018). `HardGateRule.held_out_tags` (needs `require_held_out`) narrows the
  required held-out tasks to those carrying at least one of the tags; `held_out_graded` records how many were required. The
  dataset record now keeps each gradable held-out task's tags beside its id, so the API never reads an item. A tag that selects
  no task is refused (409), and so is a per-task minimum for a task the tags leave out. Empty is left out of the JSON, so existing
  rule hashes are unchanged. Not done: tags combine as "any of" only, and versions created before 0018 have no tags to select.
- Per-task sample minimums for held-out tasks. `HardGateRule.held_out_samples_by_task` (task id to a minimum of at least 1; needs
  `require_held_out`) replaces `min_held_out_samples` for the tasks it names, in either direction. An id that is not a held-out
  task of the pinned version is refused (409; `decide` raises), so a typo cannot silently do nothing. The block reason now shows
  graded/required per task, for example `{'h2': '2/3'}`. Empty is left out of the JSON, so existing rule hashes are unchanged.
- Gates can require a minimum number of samples per held-out task. `HardGateRule.min_held_out_samples` (needs
  `require_held_out`, at least 1) blocks a run where any required held-out task has fewer distinct sample numbers than that, and
  names the counts; a result repeated in a record counts once. Unset keeps the earlier behaviour (one result is enough) and is
  left out of the JSON, so existing rule hashes are unchanged. Not done: the minimum is one number for every task, not per task.
- Gates can require held-out coverage. `HardGateRule.require_held_out` (needs `dataset`) blocks a run unless it graded every
  gradable held-out task the registry lists for the pinned version, each with a result. Run records now list the held-out task
  ids a worker graded (`RunRecord.held_out`, set from the jobs); decisions record `held_out_graded`. Uploaded runs may not carry
  held-out coverage (409), and a version with nothing to require is refused. New fields are left out of the JSON while empty,
  so existing records, rule hashes and signatures are unchanged. Not done: a gate cannot yet require a minimum number of samples
  per held-out task, and `held_out` is trusted to be what the worker wrote, as the run record itself is.
- Held-out items in runs (migration 0017, `evalry.datasets.heldout`). `PUT /suites/{version}/from-dataset` accepts the
  `held_out` split: the suite then stores none of those items, only that the source includes them, and the dataset record lists
  the ids of its held-out code tasks (ids only) so a run can queue one job each. The worker reads the item itself through its
  backend, rebuilds the whole version, and refuses it unless it matches the hash recorded at creation and the hash the run
  declared. Held-out results keep scores and generated code but their grader evidence is replaced by `withheld: held-out item`,
  and a failed held-out job records only the error's type, because a failing test's output quotes the hidden test and run
  records are readable by the project. The generator still gets the prompt. Not done: a gate cannot yet require held-out
  coverage, and versions created before 0017 list no held-out tasks.
- Suites can be built from approved datasets. `PUT /suites/{version}/from-dataset` (migration 0016, `evalry.datasets.suite`)
  turns the gradable `code_task` items of an approved version's dev and validation splits into tasks and records the dataset id,
  version and hash on the immutable suite; skipped items are reported with the reason. Held-out items are refused, since a suite
  stores its tests where authors can read them. Run requests now take the dataset from the suite (it must still be approved with
  the recorded hash) and refuse a declared dataset the suite was not built from, which closes the gap that any approved dataset
  could be attached to any run. Not done: held-out items in a gated run, which needs the worker to read them at run time.
- Gates can require an approved dataset. `HardGateRule.dataset` pins a dataset id, version and content hash; a run declares its
  dataset in `POST /run-requests` (it must be approved then), recorded on the job (migration 0015) and the immutable run record.
  `gate_run` looks the version up in the registry and refuses (409) unless it is approved with the pinned hash; `decide` blocks a
  run that declared no dataset or another one, and refuses a pin it was not given the registry's hash for. The signed decision
  records the dataset. The dataset is part of the job key (a run on a dataset is a separate run), and records without a dataset
  serialise, hash and verify exactly as before. Uploaded runs may only claim an approved dataset with the matching hash.
  Not done: the platform cannot prove an uploaded run used the dataset, and the API role cannot re-hash held-out items at gate time.
- Dataset registry (phase 3, plan §5 A): `evalry.datasets` and migration 0011. Immutable dataset versions with an
  order-independent content hash, items with provenance (source, author, licence, date, synthetic flag, sensitivity), splits
  (dev, validation, held_out) and tags. Lifecycle draft, review, approved, deprecated as append-only events; only an approved
  version passes `require_approved_dataset`; a confidential or restricted version needs an approver other than its creator.
  Version diff and coverage (empty splits, thin tags). Held-out items live in a table the API role can write but never read
  (only the worker roles can), every human-facing read drops them, and `merge` re-checks the hash on the runner side. In-memory
  and PostgreSQL backends; `ScopedStore` methods enforce roles and audit every step. No HTTP routes yet.
- The API package is modular: `api/app.py` (735 lines, every route in one closure) is now wiring only, with routes in
  `api/routers/` (one thin controller per area), request and response models in `api/schemas/`, orchestration in
  `api/services/` (runs, calibrations, gates, projects, datasets) and the shared plumbing in `api/core/` (authentication, the
  caller's scope and the app context, path types, paging, responses, every error handler, request logging). The OpenAPI wording and
  builder are the `api/contract/` package. The package root holds only `app.py`, `server.py` and the entry points. A pure
  refactor: the generated OpenAPI document is identical except for the titles of seven inline response schemas (they no longer
  embed FastAPI's default operation id), and the same tests pass. Operation ids now come from FastAPI's public
  `generate_unique_id_function`, not from walking `app.routes`. Tests guard the layout (every router registered, no HTTP in
  services, dependencies point one way).
- Pagination and typed dataset content. Every list now takes `limit` (1 to 200) and `cursor` and returns
  `{"items", "next_cursor"}` (runs, suites, datasets, versions, dataset items, history, calibrations, disputes, incidents);
  id-sorted lists page by key and chronological ones by offset, a bad cursor is a 400, and a test fails if any list becomes
  unbounded. A dataset version is now a summary (`item_count`, `held_out_count`, no items) with its items on
  `.../versions/{v}/items?split=&tag=`. Item `content` is a discriminated union on `kind`: `code_task` (prompt, language, tests,
  reference, stub), `text_label` (prompt, label with its type kept) and `custom` (free-form `data`); unknown fields are
  rejected and the OpenAPI document describes each shape. The schema check shrank to what the models cannot say (blank prompt,
  size, NUL), `CheckConfig.required_keys` is gone, and secret findings in custom data report `content.data.<field>`. Response
  types `VersionList`, `RunIds` and `DatasetIds` are replaced by page types.
- Licensed under the Apache License 2.0: `LICENSE` (the unmodified text from apache.org), `NOTICE`, `license` and `license-files`
  in `pyproject.toml` (the built wheel carries `License-Expression: Apache-2.0`), and a License section in the README.
- API contract pass. `evalry.api.contract` completes the OpenAPI document: every operation has a tag, a summary and a readable
  operation id; bearer authentication and the 401/403/404/409/422 responses are declared; schema names are unique
  (`VersionList`, `DatasetCoverage`, `CheckFinding` replace `SuiteVersions` and two name collisions). `schemas/openapi.json` is
  the committed copy, and tests fail when the code and the file differ, when a route has no entry in `OPERATIONS`, or when two
  schemas share a name. Every error is `{"error", "problems"?}`, including 422, unknown routes, wrong methods and unexpected
  failures (500, no detail), and none echoes the submitted values. `PUT` of a suite or dataset version is idempotent (200 and the
  same hash for identical content, 409 for different content; 201 and `Location` for a new one). Renamed route functions:
  `grant_role`, `revoke_role`, `adjudicate_label`, `record_gate_decision`.
- Dataset HTTP routes under `/v1/projects/{p}/datasets` (create a version, list, read, checks, history, coverage, diff, move
  through the lifecycle). Held-out items are accepted but never returned; a validation error never echoes the input.
- Dataset quality checks (plan §5 B): `evalry.datasets.checks` and migration 0013. Every new version is checked while it is
  created, on all items including held-out ones (the API cannot read those back): schema, exact and near duplicates (a
  held-out item overlapping a visible one is an error), secrets and PII (AWS, GitHub, Slack, sk-, JWT, private keys,
  SSN, Luhn-valid card numbers, email, phone), label consistency, reference validation (reference passes, stub fails;
  runs through an injected sandbox runner), contamination screening (against an operator-supplied JSONL corpus) and
  drift/saturation (reported as not run: it needs run history). A finding names the item, the kind and the line, never
  content or a matched value, and the audit log records counts and statuses only. A check that cannot run says `not_run`
  with the reason. Approval is refused while a check failed or a required check did not run; the latest of several
  append-only reports governs. `ScopedStore.get_dataset_checks` reads the report.
- Migration 0012 closes a hole in 0010: `tenant_isolation` trusts a session setting the client chooses, so a scoped worker could
  read another tenant's suites (hidden tests) and jobs by setting it. Scoped workers are now bound only by their mapping.
- Escape tests for output flooding (R5), memory fill (R3), disk fill (R4), the cloud metadata endpoint (N2) and orphaned
  containers past their deadline (H9). `node-check` on Docker Desktop: 14 pass, 0 fail, 1 warn (H3). Trivy scan of the four
  pinned images (2026-12-12) found fixable HIGH/CRITICAL findings in all of them and the newest upstream tags have them too:
  an accepted-risk decision is still open (F14).
- Security review follow-ups. Per-tenant worker roles (migration 0010): a login in `evalry_worker_scoped` mapped to a tenant in
  `worker_tenants` sees only that tenant's jobs and suites, and `PostgresJobQueue` accepts it for claiming. Image signing:
  `deploy/sign-images.sh` (cosign, by digest) and `node-check` item S4 verifying operator-added images against
  `EVALRY_COSIGN_PUBKEY`. AppArmor: `runner/apparmor.profile` (Docker's template with IP, netlink, packet and raw sockets
  denied) and `node-check` item C11 when `EVALRY_APPARMOR_PROFILE` is set. The AppArmor profile and cosign flow have not run on a
  Linux node.
- Scoring: `evalry.scoring` (composite with hard floors, unbiased `pass_at_k`, per-task stats) and `evalry.compare` (seeded
  paired bootstrap, regression gate that refuses underpowered runs).
- Docker sandbox runner (`evalry.runner`) for untrusted code: pinned image digest, no network, non-root, read-only root, capped
  resources, fixed `PYTHONHASHSEED`. Default `rpc` isolation runs the solution and the hidden tests in separate containers joined
  by a size- and time-limited host relay with a strict tagged-JSON protocol; `inprocess` mode is kept, advisory only.
  Escape tests cover network, filesystem writes, environment, fork bomb and infinite loop.
- `python_tests` grader (`evalry.graders`).
- Generator plugin interface with a scripted `FakeGenerator`, `generate_logged` (LogQuill `llm_call`, never logs text) and
  `extract_code` (`evalry.generation`).
- Suite runs with N samples and per-task stats and `pass@k` (`evalry.suite`).
- Cost estimate and budget stop (`evalry.cost`); rates are inputs, there are no defaults.
- Job model and in-process queue (`evalry.jobs`, `evalry.worker`): idempotent keys, priority, per-project concurrency and
  budget limits, retries, crash recovery. `evalry suite` runs through it.
- Hash-chained audit log (`evalry.audit`), mirrored to LogQuill with `TamperEvidentPlugin`; `--audit-log`, `--project`, `--actor`.
- Grading cache (`evalry.cache`, `--cache-dir`); `evalry.engine` holds `grade` and `run_sample`.
- Hard gate (`evalry.gates`, `evalry gate`): approved suite version, `rpc`-isolation results only, exceptions with a named approver
  and expiry, HMAC-signed immutable decisions; production records `gate.decided`, other environments `gate.rehearsed`.
- Parallel workers (`evalry suite --workers N`, `work(..., workers=N)`): threads share the queue, per-project concurrency limits
  still apply, and log records in worker threads keep `run_id` and `suite_version`.
- Roles and tenant scoping (`evalry.access`): viewer/author/approver/admin per project, tenant admins, immutable runs and gate
  decisions, unknown and foreign projects indistinguishable, audited denials. Tests prove cross-tenant reads and writes fail.
- Service layer (`evalry.service`): `submit_suite` and `gate_run` check roles before any work starts; gate exceptions are rejected
  (and audited) unless the named approver holds the approver role. Job keys, limits and budgets are keyed by tenant as well as project.
- HTTP API skeleton (`evalry.api`): FastAPI under `/v1`, OIDC bearer-token verification with an asymmetric-only algorithm
  allow-list, tenant taken from a verified claim, role and tenant isolation over HTTP, signed gate decisions with environment
  and key from server config, request ids, request logs without tokens or raw ids. New dependencies: fastapi, pyjwt[crypto], uvicorn (dev: httpx).
- PostgreSQL storage: schema `0001_init.sql` (tenant in every primary key, composite foreign keys, row-level security forced on
  every tenant table, update/delete triggers making runs and gate decisions immutable, least-privilege grants), `PostgresBackend`
  (refuses superuser connections), checksum-verified plain-SQL migrations, `evalry migrate`, `deploy/docker-compose.yml`.
  The access layer now sits on a `Backend` interface and a decision must reference a stored run. New dependency: psycopg[binary,pool].
- Object storage (`evalry.objects`): content-addressed (SHA-256) blobs under tenant/project prefixes, ids validated against path
  escape, reads verified against their digest. `FileObjectStore` for dev, `S3ObjectStore` for S3-compatible services; MinIO added
  to `deploy/docker-compose.yml`. New dependency: boto3.
- Durable job queue (`0003_jobs.sql`, `evalry.storage.pgjobs.PostgresJobQueue`): same methods as the in-process queue
  (`JobStore` protocol, which the worker now accepts), idempotent submit, priority then FIFO, per-project concurrency and budget
  limits enforced across processes by a claim lock, leases so a dead worker's job is requeued, and a trigger making a done job
  final. The API role is tenant-bound by row-level security and can only enqueue and read; claiming across tenants needs the new
  `evalry_worker` role (jobs table only; created in `deploy/postgres-init`, new `EVALRY_PG_WORKER_PASSWORD`). Not yet reachable
  from the CLI or the API.
- Suite registry (`0004_suites.sql`, `PUT/GET /v1/projects/{p}/suites/{version}`): a suite version is an immutable task list with
  a content hash, created by authors and audited. Hidden tests are readable by author or higher only (viewers list versions).
  Workers read suites across tenants but cannot write them. This is what a worker needs to grade queued jobs.
- API to worker path (`0005_job_run.sql`): `POST /v1/projects/{p}/run-requests` queues a stored suite version (author or higher;
  the run id derives from tenant, project, suite version and generator name, so resubmitting duplicates nothing and a recorded
  run answers 409). `GET .../run-requests/{run_id}` reports progress and, once every job is done, records the immutable run,
  because the worker role cannot write runs. Jobs now carry `run_id` and `suite_version`. `evalry worker` (env
  `EVALRY_DB_WORKER_DSN`, `--once` to exit when idle) claims jobs as `evalry_worker`, reads the suite from the database and grades
  in the sandbox. The generator is still the scripted fake (`--replies`); the generator name in the request is not checked
  against the worker's configuration. The API gets the PostgreSQL queue whenever `EVALRY_DB_APP_DSN` is set.
- Generator service (`evalry-generator`, `evalry.generation.service`): the only process holding `ANTHROPIC_API_KEY`. Workers call
  `POST /v1/generate` with a shared bearer token through `RemoteGenerator` (https, or http to localhost only), so no worker or
  runner host sees a provider key. `AnthropicGenerator` records the model the API returned, tokens and cost from configured rates;
  there is no default model or price (`EVALRY_GEN_MODEL`, `EVALRY_GEN_USD_PER_MTOK_IN/OUT`, `EVALRY_GEN_TOKEN`). No fallback model
  and no sampling parameters: a safety refusal fails the job. Tasks above `EVALRY_GEN_ALLOWED_SENSITIVITY` (default public,internal)
  are refused before anything is sent. `evalry worker --generator-url` uses it; `--replies` keeps the offline fake. New dependency: anthropic.
- Judge service (`evalry-judge`, `evalry.judge`): same shape as the generator service. A judge is a versioned asset (`judge_version`
  hashes model, system prompt and the rubric file the eval owner supplies); solution code is delimited untrusted data, the
  verdict is a schema-checked 1 to 5 score, and a malformed verdict fails the job rather than scoring. `run_sample` judges only
  solutions that pass every deterministic grader and records the raw judge score, but its composite weight defaults to 0
  (`evalry worker --judge-url`, `--judge-weight`), so an uncalibrated judge stays advisory. `evalry.judge.calibration.calibrate`
  measures the plan's targets (agreement within one point >= 0.75, stability, injection canary) against 20+ human labels; a
  `HardGateRule` naming the judge is rejected until calibration is recorded and enforced (phase 3). Compose gains a `judge` service.
- Judge calibration workflow (`0006_calibrations.sql`): `evalry judge-calibrate LABELS.json --judge-url ...` runs the plan's targets
  (agreement within one point >= 0.75, stability >= 0.9, injection canary) over 20+ human labels and writes a report tied to the
  judge version and the labeled set's hash. An approver uploads it to `POST /v1/projects/{p}/judge-calibrations`; the server
  recomputes `passed` from the numbers, stores an immutable audited record (`GET` lists them), and the newest record per judge
  version decides. `gate_run` (and `decide`) refuse a rule on the judge unless its version has a passing record younger than 90 days,
  so a failing recalibration or a stale pass revokes gating. Replaces the earlier blanket refusal of judge rules.
- Human labeling workflow (`0007_labeling.sql`, `evalry.evalops.labeling`): an approver creates a blind batch (`POST /v1/projects/{p}/label-batches`:
  items are prompt and code only, the schema rejects generator or judge-score fields) under a written guideline; a deterministic
  share (`double_share`, default 0.2) needs two reviewers. Authors pull their next unscored item (`GET .../next`) and score it
  once (`PUT .../items/{i}/label`); labels are append-only and audited without the score. When two reviewers differ, an approver
  who is not one of them adjudicates (`PUT .../adjudication`); scores are never averaged. `GET .../label-batches/{b}` reports
  agreement between reviewers and flags a guideline that needs work (within-one agreement < 0.75), and `.../export` returns the
  golden labels in the exact shape `evalry judge-calibrate` reads, refusing (409) until every item is final.
- Dispute workflow (`0008_disputes.sql`, `evalry.evalops.disputes`): an author contests a blocking decision
  (`POST /v1/projects/{p}/decisions/{d}/dispute`, naming the tasks that ran and were failed); one dispute per decision, and the
  signed decision is never touched. An approver who did not open it resolves it (`.../dispute/resolution`): `rejected`; an
  `exception_approved` outcome that yields real `GateException`s (the resolver is the named approver, tasks must be the contested
  ones, expiry within 30 days); or `task_corrected` / `judge_corrected` / `dataset_corrected`, which must name what changed
  (a task correction must point at an existing suite). Applying an exception is a new gate decision for the same run
  (`dispute_decision_id` on the gate request), so it is signed and audited like any other. Everything is append-only.
- Eval health (`evalry.evalops.health`, `GET /v1/projects/{p}/eval-health`, `evalry health`): measured from stored records, readable by
  any viewer. Flakiness (the same code scoring differently across runs), suite saturation and never-solved tasks, coverage
  by language, tier and tag with thin areas and regression-gate readiness (100 tasks), judge calibration health (failing, stale,
  expired, agreement drift, uncalibrated judges in use), how many blocking decisions stood after dispute, and cost per run and
  per solved task, with a severity-sorted list of open issues. `evalry health --api URL --project P` (token in
  `EVALRY_TOKEN`) prints a summary or writes a self-contained HTML dashboard (`--html`, no scripts or network, light and
  dark), and `--fail-on critical|warning` makes it usable in CI. Not measured yet: time to result, drift on a stability set,
  and production-versus-offline comparison.
- Production monitoring loop (`0009_production.sql`, `evalry.evalops.monitoring`): production systems push masked outcome signals
  (`POST /v1/projects/{p}/production-signals`: accepted, edited, rejected, build failed or reverted, keyed by suite task id; the
  schema has no field for code or user content, ids make resending harmless) and `GET .../production-monitor?days=N` compares
  each task's offline score in the latest run with its production outcomes (20+ signals needed), reporting tasks that pass
  offline but fail in production, the reverse, and the offline-to-production rank correlation. A finding becomes an eval incident
  an approver opens (`POST .../eval-incidents`, one open per task) and closes either by adding tasks that reproduce the failure
  to an existing suite version or by saying why it is not an eval problem (`.../closure`). Findings and open incidents feed
  eval health as issues, and `evalry monitor --fail-on-finding` is the cron or CI alert. Built ahead of the phase gate at the
  user's explicit request; nothing samples real code, and per-project retention of signals is not built.
- Repository and agent tasks (tiers 3 and 4, plan §4), built ahead of the phase gate at the user's explicit request. A `Task` may
  carry `repo` (snapshot digest, commit, digest-pinned image with the dependencies, test command) and, for tier 4, `agent` limits;
  `tests` then holds the hidden test files as a JSON object. The fields are omitted from tier 1 and 2 JSON, so their hashes and
  stored records do not change. `evalry snapshot DIR --tenant T --project P` packs a deterministic tar.gz (no `.git`, no
  symlinks), validates it and stores it by SHA-256. Tier 3: the model sees the issue and the repository's text files and
  answers with `<file path="...">` blocks; edits are validated (safe relative paths, size limits), laid over the snapshot, the
  hidden tests are laid over those so they cannot be replaced, and the repo's own test command runs in one hardened container
  (no network, non-root, read-only root, 1 GB, 256 processes, no volumes) that is handed a single validated tar stream. Tier 4:
  an agent with a fixed tool set (`bash`, `read_file`, `write_file`; defined by the service, never the caller) works in a
  long-lived hardened container through the generator service's new `/v1/agent-step`, under step, wall-time and cost limits;
  its diff is graded in a fresh container with the hidden tests, which never enter the agent's workspace. Agent metrics (steps,
  tool calls, tokens, wall time) and failure categories (step, time and cost limits, command timeout, looped, unsafe action
  attempted, never ran tests, model refused, tests failed) are recorded on the sample result. Repository results are tagged
  `inprocess` isolation because edited code and hidden tests share a container, so they can never hard-gate. Not built: repo
  tasks through the local `evalry suite` command, a grading cache for them, non-Python language profiles beyond what the image
  provides, and deletion edits in the tier 3 reply format.
- Sandbox hardening from the internal security review (findings F12 and F13). Output: every runner (`run_python_tests`,
  `run_repo`, the agent's `docker exec`) now reads container output through `run_bounded`, which keeps only the last 10 KB per
  stream, so a container that floods its output costs the host a fixed amount of memory; sandbox containers also run with
  `--log-driver none`, because Docker's default log driver stores everything a container prints on disk without a limit. The
  agent workspace export is time-bounded even if `tar` stalls. Orphans: every sandbox container is labelled `evalry.runner=1`
  with its own `evalry.deadline`; `evalry reap` (and the worker, at start and while idle) removes containers past their
  deadline; a tier 3 test container has an in-container watchdog that ends it after the job timeout plus 15 s even if the host
  died; an agent container ends by itself after its wall limit plus 300 s instead of `sleep 86400`.
- More sandbox findings from the internal security review. Images: tier 3 and 4 images must be digest-pinned and on an allowlist
  (`evalry.runner.images`; built-in Python image plus `EVALRY_RUNNER_IMAGES` exact references or registry prefixes), checked when a
  suite is created and again before any container starts. Limits: every container gets `nofile`, `core` and `fsize` ulimits; at
  most `EVALRY_MAX_CONTAINERS` (default 16) containers run per worker process, taken all-or-nothing so two-container jobs cannot
  deadlock; the tier 1 relay stops a side after 100,000 messages. Isolation switches, failing closed when misconfigured:
  `EVALRY_DOCKER_RUNTIME` (for example `runsc` for gVisor), `EVALRY_SECCOMP_PROFILE`, `EVALRY_APPARMOR_PROFILE`. The generator
  and judge image bases and Postgres are pinned by digest. Also fixed: test files I added earlier did not pass `mypy src tests`
  (CI's type check); they now do.
- Pilot onboarding docs (`docs/pilot/`): an overview with the blocking decisions, roles, timeline and success measures; an
  operator runbook (stand-up, tenant and roles, worker, node settings, day to day, troubleshooting); a team guide (writing and
  checking tasks, suites, runs, gates, disputes); and a CI gate guide with two integration shapes. The example task, the Shape A
  workflow commands and the Shape B script were run against the real CLI, API, worker and sandbox. `docs/usage.md` no longer
  says `eval-gate.yml` can be called from other repositories: it cannot as written.
- Remaining security review findings that code can address. Seccomp (F2): a stricter profile is now the default for every
  sandbox container (Docker's default minus `ptrace`, `process_vm_readv/writev` and `name_to_handle_at`, with `socket()` limited
  to UNIX and IP families); `EVALRY_SECCOMP_PROFILE=default` or a path overrides it. Runner node (F1): `evalry node-check`
  probes the node with a container run under the real job flags and checks the daemon's isolation level, socket permissions and
  image allowlist, each tied to a review checklist item; `evalry worker --require-node-check` refuses to start on a failing node.
  Images (F14): `deploy/scan-images.sh` scans the sandbox and service images with a digest-pinned Trivy (not yet run). Signing,
  the MinIO pin, dedicated nodes and per-tenant workers are decisions and infrastructure, not code.
- Runs use object storage: with an object store configured, `put_run` writes each sample's code to it and keeps only
  `SampleResult.code_digest` (new optional field) in the run row; `get_run` puts the code back after the READ role check and
  fails loudly if an object is missing. Server config: `EVALRY_S3_BUCKET`, `EVALRY_S3_ACCESS_KEY`, `EVALRY_S3_SECRET_KEY`,
  optional `EVALRY_S3_ENDPOINT` (required in staging and production); dev may use `EVALRY_OBJECT_DIR`.
- Audit log in PostgreSQL (`0002_audit.sql`, `PostgresAuditSink`): one hash chain per tenant, immutable by trigger, row-level
  security, per-chain advisory lock so several API processes never fork a chain. `AuditLog` now takes a file or a database sink.
- Server entry point (`evalry-api`, `python -m evalry.api`): settings from environment variables, all problems reported at once
  without echoing secrets, PostgreSQL required outside dev, loopback by default; `evalry bootstrap-tenant`; database outages
  return 503.
- CLI `evalry run`, `evalry suite` and `evalry compare`.
- Golden runs in `tests/golden`: a score change fails the tests.

### Changed
- The sandbox waits until killed containers are actually removed before returning, so "cleaned up" is true when the call ends.
- `python_tests` grader version is now "2": `rpc` isolation by default, and a test that cannot be proxied fails closed.
- `SampleResult` gains optional `image`, `seed`, `isolation`, `dataset_version` and `judge_version`. Records written before this still load
  as valid v1 records.

## 0.0.1.dev1

First development release. Task and run-record v1 schemas and LogQuill logging; no evaluation engine yet.
