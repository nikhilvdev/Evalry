# Using Evalry

Running a pilot with a team? Start at [pilot/README.md](pilot/README.md).

## 1. Grade locally (no server)

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and a running Docker daemon.

```
uv sync
```

Write a task (`task.yaml`) and a solution (`solution.py`):

```yaml
id: double
language: python
prompt: Write double(n) returning n * 2.
tests: |
  assert double(2) == 4
  assert double(0) == 0
```

```
uv run evalry run task.yaml solution.py --out run.json      # exit 0 = perfect, 1 = lower, 2 = bad input
```

For many tasks and samples, put one task YAML per file in a directory and recorded model replies in a JSON file
(`{"task_id": ["reply for sample 0", ...]}`; replies may contain fenced code, the last block is used):

```
uv run evalry suite tasks/ --replies replies.json --samples 5 -k 1 --suite-version v1 --out run.json --workers 4
```

It prints per-task mean, min, max, std and pass@k. Useful flags: `--cache-dir` reuses grades, `--rates r.json --budget 5`
prints an estimate first and refuses to start over budget, `--audit-log audit.jsonl` records events.

Compare two runs of the same suite version:

```
uv run evalry compare baseline.json candidate.json --threshold 0.05   # exit 1 = regression
```

A regression only blocks with at least 100 tasks and 5 samples per task; smaller runs are advisory.

### A starter suite

`suites/seed-python/` holds 107 synthetic Python tasks, enough for a regression gate. Load it into a project with
`evalry suite-push suites/seed-python --api URL --project P --version seed-1` (author role; the version is then immutable). It is
public, so use it to exercise the platform and to spot regressions of one generator against itself, not to compare models: see its
README. Your own tasks follow the same file format (`id`, `language`, `prompt`, `tests`, optional `reference` and `tags`).

### Getting a dataset approved

A dataset version goes from files to approved in five steps. The first four are an author's, the last an approver's.

```
# 1. Convert task files (or write the dataset file by hand: {"items": [...]}). Every item records where it came from.
uv run evalry dataset-from-tasks tasks/ --out dataset.json --source "payments team, 2026-12" --author "Jo Ng" --licence proprietary
# 2. Check it locally. --sandbox also runs every reference and stub in Docker, which is what a worker would do after upload.
uv run evalry dataset-check dataset.json --sandbox
# 3. Store it as an immutable version, then 4. ask for review.
export EVALRY_TOKEN=...
uv run evalry dataset-push dataset.json --api https://api.internal --project app --dataset-id payments --version v1
uv run evalry dataset-move --api https://api.internal --project app --dataset-id payments --version v1 --to review
# 5. An approver approves it (refused while any check fails or has not run).
uv run evalry dataset-move --api https://api.internal --project app --dataset-id payments --version v1 --to approved --note "reviewed"
```

`dataset-check` exits 1 when something blocks approval (a secret or card number, a duplicate, a reference that fails its own tests, a
stub that passes them) and names the item and the place, never the value. Without `--sandbox` the reference check shows as pending:
that is not a failure, a worker runs it after upload (`evalry dataset-validate`) and the version cannot be approved until it has.
The split of each item (dev, validation, held out) comes from a hash of its id, so it never changes: a task held out in one version
is held out in every later version of every dataset, and adding tasks cannot move it into dev. Items marked confidential or
restricted need a second approver.

## 2. Gate a release in CI

Write a rule (`gate.yaml`) naming the approved suite version:

```yaml
name: smoke
suite_version: v1
grader_version: "2"
min_pass_rate: 1.0
required_tasks: [double]
```

```
uv run evalry gate run.json --rule gate.yaml --audit-log audit.jsonl --environment staging
```

Exit 0 passes, 1 blocks, 2 is bad input. Only results graded with `rpc` isolation count. `staging` and `dev` record a
rehearsal; `production` needs `EVALRY_GATE_KEY` and records the official signed decision.

To waive one failing task, pass `--exceptions exc.yaml`, a list of `task_id`, `approver`, `reason`, `expires_at`. The approver is
named in the audit log and the waiver expires.

The repository ships `.github/workflows/eval-gate.yml`: it runs a suite, then the gate. Pull requests record a staging
rehearsal; pushes to `main` record the production decision using the `EVALRY_GATE_KEY` repository secret. It checks out the
calling repository and runs `uv sync` there, so it works inside this repository; another repository needs a workflow that checks
out Evalry alongside its own code (see [pilot/ci-gate.md](pilot/ci-gate.md)).

### Gating on an approved dataset

A rule can also pin the dataset version the run must be built from. The server, not the rule's author, vouches for it:

```yaml
name: smoke
suite_version: v1
grader_version: "2"
dataset: {dataset_id: ds, version: v1, content_hash: "<64 hex characters from GET .../datasets/ds/versions/v1>"}
```

1. Approve the dataset version and build the suite from it: `PUT /suites/{version}/from-dataset` with
   `{"dataset_id": "ds", "version": "v1"}` (optionally `"splits": ["dev"]`). The version must be approved. Its `code_task` items
   with tests in the `dev` and `validation` splits become the suite's tasks, and the suite records the dataset id, version and hash.
   The response lists `skipped` items (no tests, or not a code task) and why. **Held-out items never go into a suite**: a suite
   stores its hidden tests where authors can read them back. Then request the run as usual: `POST /run-requests` declares the
   suite's dataset by itself (it must still be approved, with the hash the suite recorded), and the run gets its own run id.
   Naming a `dataset` in the request is optional and must match the suite's; a hand-written suite cannot declare one.

   **Held-out items.** Add `"held_out"` to `splits` and runs of the suite also grade the version's held-out code tasks. The suite
   stores none of their content: the API only knows their ids (the response counts `held_out_tasks`, and `held_out_skipped` for
   held-out items that are not code tasks with tests). Each run queues one job per held-out task; the worker that claims it reads
   the item itself, checks the whole version against the hash recorded when it was created, and grades it. In the run record a
   held-out result keeps its scores and the generated code, but the graders' evidence is replaced by `withheld: held-out item`
   (a failing test's output would quote the hidden test), and a failed held-out job shows only the kind of error. The generator
   still receives the item's prompt, since it cannot answer without it; the tests, reference and stub never leave the worker.
2. When the gate runs (`POST /runs/{id}/gate`), the registry must still hold that version **approved with the pinned hash**.
   If it was deprecated, is not approved, or the pin names different content, the call is refused with `409` and nothing is
   recorded. If the run declared no dataset or a different one, the gate **blocks**, with the reason in the signed decision, which
   also records the dataset.
3. A gate with no `dataset` behaves exactly as before. An uploaded run (`POST /runs`) may carry a `dataset` claim, but the
   server only stores it if that version exists, is approved and the hash matches; it cannot prove an uploaded run used it.

To require the held-out tasks too, add `require_held_out: true` (it needs `dataset`). The gate then blocks unless the run graded
**every** gradable held-out task the registry lists for that version, each with a result; their scores count in the pass rate
like any other task's, and the signed decision records how many (`held_out_graded`). Add `min_held_out_samples: N` to also
require at least N **distinct samples** of each required held-out task (request the run with `samples` at least N); a gate on a
single sample of a held-out task is weaker evidence than one on several, so set it for anything that blocks a release.
`held_out_tags: [security]` narrows which held-out tasks are required to those carrying **at least one** of the tags (empty means
all of them); the other held-out tasks may still be in the run and count in the pass rate, they just are not required. The API
knows each held-out task's tags because the dataset record keeps them next to its id (labels only, never content), so versions
created before migration 0018 select nothing: a tag no task carries is refused with `409`, never read as "require nothing".
`held_out_samples_by_task: {task_id: N}` overrides that number for the named tasks, up or down (a hard task can need more
samples than an easy one). A task id that is not a held-out task of the pinned version is refused with `409`: a typo must not
quietly leave a task at the general minimum. A version with no gradable held-out task is
refused with `409` (there is nothing to require), and an uploaded run (`POST /runs`) cannot carry held-out coverage at all: only
a worker that read the items can vouch for it, so use a queued run of a suite built with the `held_out` split.

**Worker attestation.** The run record is assembled by the API, so by itself it cannot prove a worker graded a held-out task.
Give each worker its own key: `evalry worker-keygen w1 --private-out w1.key --public-out w1.pem`. The private key stays on
the worker (`EVALRY_WORKER_ID=w1`, `EVALRY_WORKER_KEY_FILE=w1.key`), which then signs every held-out result it grades. A
tenant admin registers the public key with `evalry worker-key-add w1 --api URL --public-key w1.pem` (or
`PUT /v1/worker-keys/w1`); the registry is per tenant, kept in the database, and every change is in the tenant's audit chain.
From the first registered key on, a held-out task counts as graded only if **every** result of it carries a valid signature
from a registered, unrevoked worker, checked at each gate decision; the signature covers the worker, run, dataset, task,
sample, code and scores, so it cannot be moved to another run or edited. `evalry worker-key-revoke w1 --reason ...` revokes a
worker for good (its past results stop counting at the next decision; revoking the last key does not switch the check off).
To rotate, register a new worker id before revoking the old one. `evalry worker-key-list` shows the keys. In `production` a
gate with `require_held_out` is refused with `409` unless the tenant has registered a worker key; elsewhere, with no keys,
the record's own held-out list is still trusted.

**Bind a worker to its database login.** A signature alone proves someone held the worker's key. To also prove the result came
from the worker's own database login, the operator binds them (same environment as `bootstrap-tenant`):

```
uv run evalry worker-bind acme w1 evalry_w_acme   # w1 must have a registered key; the login must exist and be able to log in
uv run evalry worker-unbind acme w1
```

From the first binding on, PostgreSQL itself refuses to complete a job whose result is signed by worker W unless the session is
logged in as the role bound to W, so a stolen signing key used from another login is rejected, whatever the application does.
Bind every worker you run in that tenant: a signed result from an unbound worker id is refused too. Results with no signature
are not affected (they never count as held-out), tenants with no bindings behave as before, and removing the last binding turns
the check off for the tenant (the command says so). Bindings are operator-only, live in `worker_logins` (migration 0026), cannot
be read or written by the API or worker roles, and each change is in the tenant's audit chain (`worker.bound`, `worker.unbound`).
A refused completion fails the job's attempt loudly in the worker log, and the job is retried and then fails. Not built: a list
command (query `worker_logins` with the admin connection) and binding on the dev SQLite store, which has no database logins.

The local `evalry gate` has no registry, so it refuses a rule that pins a dataset.

### Gating on a regression against a baseline

A hard gate asks "does this run pass?". A regression gate asks "is this run **worse than the one we approved**?", and it is the
gate for prompt, model or agent changes, where nothing is simply right or wrong.

1. **Approve a baseline.** `PUT /baselines/{id}` with `{"run_id": "...", "note": "..."}` (approver or higher). It records the
   run, who approved it, when and in which environment, and never changes. Only a run the platform graded itself qualifies: an
   uploaded run (`POST /runs`) is history and is refused, however it is labelled, and every result must have `rpc` isolation.
   Production is the only environment whose baselines can gate production, so approve it from a production run.
   **Retiring.** When a baseline no longer says what "no regression" means (the model, the prompt or the suite moved on), retire it:
   `PUT /baselines/{id}/retirement` with `{"reason": "..."}` (approver or higher). From then on a regression gate that names it is
   refused with `409` and nothing is recorded; eval health stops counting it and warns when no baseline in use is left for the
   latest suite. A retirement is final, because a baseline always means the same run: approve a new baseline from a recent run and
   name it in the rule. Gate decisions already made against the retired baseline stay as signed. The same request again is a safe
   retry; a different reason is a conflict.
   From the command line (token in `EVALRY_TOKEN`, approver role to approve or retire):

   ```
   uv run evalry baseline-approve --api https://api.internal --project app --baseline-id release-1 --run-id <run id> --note "first release"
   uv run evalry baseline-list    --api https://api.internal --project app          # add --all to include retired ones
   uv run evalry baseline-retire  --api https://api.internal --project app --baseline-id release-1 --reason "the model changed"
   ```

   Each exits 0 on success (a repeat of the same request says "already approved" or "already retired") and 2 when the API refuses,
   printing its reason: an uploaded run, an unknown run, a different run under an id already taken, or a role that is too low.
2. **Gate a new run against it.** `POST /runs/{run_id}/regression-gate` with a rule (approver or higher):

```json
{"rule": {"name": "nightly", "suite_version": "v1", "baseline_id": "release-1.4", "grader": "tests",
          "grader_version": "2", "threshold": 0.02, "alpha": 0.05, "seed": 0}}
```

The primary metric is the per-task mean of that grader's score (a grader that did not run counts as 0). The gate takes the
paired bootstrap interval of the change over tasks and **blocks only when the whole interval lies below minus `threshold`**;
the same two runs and `seed` always give the same decision. The signed decision records `baseline_id` and the interval
(`delta`: mean, lo, hi, n_tasks, min_samples). The rule names the baseline; there is no "latest".

It blocks, without computing an interval, when the two runs are not comparable: another suite version, a different dataset,
different tasks, a grader that did not run, a non-`rpc` result, or the run being the baseline itself. It **refuses** with `409`
(nothing recorded) when it cannot decide: fewer than 100 tasks or 5 samples per task in either run, so a smoke run neither
passes nor blocks a release; or a baseline approved in another environment. A judge can be the metric only while calibrated.

**Slices warn, they do not gate.** For each language and tag among the suite's tasks with at least 10 tasks, the decision adds
a warning if that slice's interval lies below minus the threshold. Only the declared primary metric can block.

The local `evalry compare` still compares any two run files; it records nothing.

## 3. Run the server

```
cp deploy/.env.example deploy/.env      # set every password and key; never commit it
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d --wait postgres minio
# the file also defines the generator and judge services; they need real keys and a rubric before you start them (pilot/operator-runbook.md)

export EVALRY_ENV=staging
export EVALRY_DB_APP_DSN='host=... user=evalry_app password=... dbname=evalry'
export EVALRY_DB_ADMIN_DSN='host=... user=postgres password=... dbname=evalry'
EVALRY_ADMIN_DSN="$EVALRY_DB_ADMIN_DSN" uv run evalry migrate
export EVALRY_OIDC_ISSUER=https://login.example.com EVALRY_OIDC_AUDIENCE=evalry-api \
       EVALRY_OIDC_JWKS_URL=https://login.example.com/.well-known/jwks.json
export EVALRY_S3_BUCKET=evalry EVALRY_S3_ENDPOINT=http://127.0.0.1:9000 \
       EVALRY_S3_ACCESS_KEY=... EVALRY_S3_SECRET_KEY=...        # create the bucket first
uv run evalry bootstrap-tenant acme alice      # alice = the identity provider subject of the first admin
uv run evalry-api
```

Configuration problems are all reported at once, and secrets are never printed. For local trials use `EVALRY_ENV=dev` with
`EVALRY_OIDC_PUBLIC_KEY_FILE`, `EVALRY_DEV_TENANTS=acme:alice` and optionally `EVALRY_OBJECT_DIR`; dev keeps state in a SQLite file (`./evalry.db`, or `EVALRY_DB_SQLITE`).

To try the whole flow on one machine (dataset approval needs Postgres for `dataset-validate`, and the API needs a signed token), `uv run python scripts/local_stack.py up` starts Postgres in Docker and the API in dev mode, `project app` creates a project with an admin, an author and an approver, `token SUBJECT` mints a login, and `env` prints the variables the CLI needs. Dev only: throwaway key and passwords, never real data. `down --wipe` removes everything.

| Variable | Meaning |
| --- | --- |
| `EVALRY_ENV` | `dev`, `staging`, `production`. Only production records official gate decisions |
| `EVALRY_OIDC_ISSUER`, `_AUDIENCE`, `_JWKS_URL` | Token verification (RS256/ES256). `EVALRY_TENANT_CLAIM` names the tenant claim (default `tenant_id`) |
| `EVALRY_DB_APP_DSN`, `EVALRY_DB_ADMIN_DSN` | Postgres as `evalry_app`; admin only for `bootstrap-tenant` |
| `EVALRY_GATE_KEY` | Signs gate decisions and audit exports; required in production. Rotate as described under Audit evidence |
| `EVALRY_GATE_KEYS_RETIRED` | Read by `decision-verify` and `audit-verify`, not by the server: comma-separated keys the server used to sign with |
| `EVALRY_S3_BUCKET`, `_ACCESS_KEY`, `_SECRET_KEY`, `_ENDPOINT` | Object storage for run code; required in staging and production |
| `EVALRY_HOST`, `EVALRY_PORT` | Bind address (default `127.0.0.1:8000`). Put TLS and a body-size limit in front |

## 4. Use the API

Every call except `/healthz` needs `Authorization: Bearer <OIDC token>`; the tenant comes from the token, never the request.

| Call | Role | Purpose |
| --- | --- | --- |
| `POST /v1/projects` `{"project_id": "app"}` | tenant admin | Create a project |
| `PUT /v1/projects/{p}/members/{subject}` `{"role": "author"}` | admin | Grant a role. `DELETE` revokes |
| `PUT /v1/projects/{p}/suites/{version}` `{"tasks": [...]}` | author | Create an immutable suite version; returns its content hash |
| `GET /v1/projects/{p}/suites`, `.../suites/{version}` | viewer, author | List versions; read tasks with hidden tests |
| `PUT /v1/projects/{p}/datasets/{d}/versions/{v}` `{"items": [...]}` | author | Create an immutable dataset version in draft and run the quality checks; returns the content hash, the error count and what blocks approval |
| `GET /v1/projects/{p}/datasets`, `.../datasets/{d}/versions` | viewer | List datasets and their versions (paged) |
| `GET /v1/projects/{p}/datasets/{d}/versions/{v}` | viewer | A version's summary: hash, state, item count, held-out count (no items) |
| `GET /v1/projects/{p}/datasets/{d}/versions/{v}/items?split=&tag=` | viewer | The version's items in id order (paged, filterable). Held-out items are never returned |
| `GET /v1/projects/{p}/datasets/{d}/versions/{v}/checks`, `/history`, `/coverage` | viewer | Quality-check report (findings name the item and line, never content), lifecycle history, split and tag coverage |
| `GET /v1/projects/{p}/datasets/{d}/diff?old=v1&new=v2` | viewer | Items added, removed and changed between two versions |
| `POST /v1/projects/{p}/datasets/{d}/versions/{v}/state` `{"to": "review"}` | author (review, back to draft), approver (approved, deprecated) | Move a version through draft, review, approved, deprecated. Approval is refused while a quality check failed or a required one did not run; a confidential or restricted version needs an approver other than its creator |
| `POST /v1/projects/{p}/runs` (a run record) | author | Store a run produced elsewhere; run ids cannot be reused |
| `GET /v1/projects/{p}/runs`, `.../runs/{id}` | viewer | List and read runs |
| `POST /v1/projects/{p}/runs/{id}/gate` `{"rule": {...}, "exceptions": [...]}` | approver | Record a signed gate decision |
| `GET /v1/projects/{p}/decisions/{id}` | viewer | Read a decision |
| `GET /v1/audit/export` | tenant admin | The tenant's whole audit chain as a signed bundle (see below) |

**Audit evidence.** `evalry audit-export --api URL --out audit.json` (tenant admin) saves the tenant's whole hash-chained audit log,
signed with the server's `EVALRY_GATE_KEY`, and records who took it. It refuses to overwrite a file. Anyone can then check it with
no database or API: `EVALRY_GATE_KEY=... evalry audit-verify audit.json --expected-head <head>` (exit 0 intact, 1 problems, 2
unreadable). The chain's hashes catch an edited or removed event; the signature also catches a chain rebuilt by someone who can
write the database; and the `head` printed at export, kept somewhere the database's writers cannot reach, catches events cut off the
end later. Without the key the signature is reported as not checked. The export needs PostgreSQL (one chain per tenant): a server on
the local file log shares one chain across tenants, so it answers 409 rather than include another tenant's events.

**Rotating the signing key.** The server signs with one key, `EVALRY_GATE_KEY`, so changing it alone would make every earlier
signature fail. To rotate: set the new key on the API and restart it, and on every machine that verifies, keep the old key in
`EVALRY_GATE_KEYS_RETIRED` (comma-separated, oldest last). `evalry decision-verify decision.json` (the JSON that
`GET .../decisions/{id}` returns) and `evalry audit-verify` try the current key first and say which one signed ("signed with retired key #1").
Drop a retired key only when nothing signed with it needs checking any more: from then on those signatures fail. A leaked key
must be rotated and *removed* from the retired list, accepting that its signatures stop verifying.

Errors are always JSON `{"error": "..."}` saying what happened and what to do, with one extra field on 422, `problems`: a list
of `{"field", "message"}`. Error responses never contain the values you sent. 401 sign in again, 403 role too low, 404 not found
or not yours, 409 the state does not allow it (runs, decisions, suite and dataset versions are immutable), 422 the request is not
valid, 500 a server fault with no detail.

**Pagination.** Every list takes `limit` (1 to 200, default 50) and `cursor`, and answers `{"items": [...], "next_cursor": "..."}`;
`next_cursor` is null on the last page. Pass it back as `cursor` unchanged: it is opaque, and a bad one is a 400. Lists sorted by id
(runs, suites, datasets, versions, items) page by key, so an item created while you walk is never repeated or skipped; the
chronological lists (history, disputes, incidents, calibrations) only grow at the end, so their pages stay valid too.

**Dataset item content.** An item's `content` is one of three shapes, chosen by `kind`. Unknown fields are rejected, so a typo
such as `refrence` is an error, not a silent omission.

```json
{"kind": "code_task", "prompt": "Write fizzbuzz(n).", "language": "python",
 "tests": "assert fizzbuzz(3) == 'Fizz'", "reference": "def fizzbuzz(n): ...", "stub": "def fizzbuzz(n): pass"}
{"kind": "text_label", "prompt": "Is this snippet safe to run?", "label": "unsafe"}
{"kind": "custom", "data": {"any": "shape your eval needs"}}
```

`code_task` needs only `prompt`; `tests`, `reference` and `stub` let the quality checks confirm the reference passes the tests and
the stub fails them. `text_label` feeds the label-consistency check, and `label` keeps its type (a string stays a string, a number
a number). `custom` holds anything inside `data`; it is still scanned for secrets and PII. The full schema is in
[`schemas/openapi.json`](../schemas/openapi.json).

**Reference validation.** If an item has `tests`, the quality checks must also run its `reference` (it has to pass the tests) and its
`stub` (it has to fail them), and that needs the sandbox, so a worker does it, not the API. Right after you create the version its
check report shows `reference_validation` as `not_run` and the version cannot be approved; once an operator's
`evalry dataset-validate` has run (usually seconds), the report is replaced by the result, with `ran_by` naming who ran it. A version
whose reference fails or whose stub passes cannot be approved: versions are immutable, so fix the item in a new version.

`PUT` of a suite or dataset version is idempotent: the identical content again returns 200 with the same hash (so a retry after a
lost response is safe), and different content under the same name is 409. A new version returns 201 and a `Location` header.

The API is described by an OpenAPI document: served at `/openapi.json` and committed as [`schemas/openapi.json`](../schemas/openapi.json),
which a test keeps in step with the code. Regenerate it after an intended API change with
`uv run python -m evalry.api.contract > schemas/openapi.json` and review the diff: it is the public contract.

### Every API operation from the command line

`evalry api` has a command for every operation in that contract, generated from it, so the CLI can never fall behind the API (a
test fails if an operation has no command). `evalry api --help` lists them; `evalry api OPERATION --help` shows one:

```
export EVALRY_API=https://evalry.example.com EVALRY_TOKEN=...      # the token is never a flag
uv run evalry api create-project --project-id app
uv run evalry api grant-role app alice --role author
uv run evalry api request-run app --suite-version s1 --samples 5 --generator claude
uv run evalry api run-status app RUN_ID
uv run evalry api set-retention app --code-days 90
uv run evalry api erase-dataset app ds v1 --reason "ticket 77"
uv run evalry api record-gate-decision app RUN_ID --body-file rule.json   # lists and objects come from JSON
```

Path parameters are arguments, query parameters and simple body fields are flags (`--code-days null` clears a nullable field),
and a whole body can come from `--body '{...}'` or `--body-file FILE` (`-` for stdin), with flags overriding it. The answer is
printed as JSON on stdout and the HTTP status on stderr; exit 0 on success, 2 on any refusal, with the API's message. Operation
names are the operation ids in kebab case (`listDatasetItems` is `list-dataset-items`). The hand-written commands (`suite-push`,
`dataset-push`, `worker-key-add`, `baseline-approve` and others) stay: they check files locally and print readable output. Operator
actions that need the database (`bootstrap-tenant`, `tenant-quota-set`, `worker-bind`, `retention-purge`, `delete-content`,
`dataset-erase`, `restore-verify`, `migrate`) are not API operations and have their own commands.

## 5. Develop

**Where API code goes.** `evalry/api/` is layered, and dependencies point one way (router, service, store); a test checks it.

| Part | Folder | What belongs there |
| --- | --- | --- |
| Routes (controllers) | `routers/<area>.py` | Parse the request, call a service or the store, shape the response. No business logic |
| Services | `services/<area>.py` | Anything that is more than one store call (queueing a run, recording a calibration). No HTTP |
| Models | `schemas/<area>.py` | Request and response models. No docstrings on a model unless you want them in the OpenAPI document |
| Plumbing | `core/` | `auth` (token verification), `deps` (the caller's scoped store, the app context), `params` (path types), `paging`, `responses`, `errors` (every error response), `middleware` (the request log) |
| Contract | `contract/` | The OpenAPI document: `operations.py` holds the tags and summaries, `builder.py` completes the spec, `models.py` the error shape |
| Entry points | `app.py`, `server.py` | `create_app` wires the pieces; `server.py` reads the environment and starts it. Nothing else lives at the root |

**Where CLI code goes.** `evalry/cli/` follows the same idea: `commands/<area>.py` holds one area's subcommands (a `register(sub)`
function that adds them and sets each one's `handler`, then the handlers), `parser.py` builds the parser from the list in
`commands/__init__.py`, `common.py` holds what commands share, and `api_client.py` is the one place the CLI calls the API. A new
command is a handler plus a `register` entry; commands do not import each other (a test checks it).

**Where access code goes.** `evalry/access/` is the one place roles and tenant scoping are enforced. `store.py` owns the state;
`scoped/` holds `ScopedStore`, assembled from one mixin per domain (`scoped/<domain>.py`) on `scoped/base.py`, whose
`_resolve` is the single role check. A new domain operation is a method on that domain's mixin that starts with `_resolve`; a new
domain is a new mixin listed in `scoped/__init__.py`. Domains do not call each other (a test checks it); share code through the base.

**Where tests go.** `tests/unit/<package>/` mirrors `evalry/<package>/` (`tests/unit/api/`, `tests/unit/datasets/`, ...), so a change
and its tests sit under the same name and one area runs alone with `uv run pytest tests/unit/api`. `tests/sandbox/` needs Docker,
`tests/golden/` holds the saved solutions whose scores must not drift, and `tests/unit/architecture/` holds the guards on the
layout itself. Shared builders live in `tests/helpers/` and shared fixtures in `tests/conftest.py`; a test never imports another
test (a test checks it).

To add an endpoint: add the model to `schemas/`, the handler to the router for its area (register a new router in
`routers/__init__.py`), a service if it needs one, an entry in `contract.OPERATIONS`, then regenerate `schemas/openapi.json` and
review the diff. Roles and tenant scoping are not here: they live in `evalry.access`.

```
uv run ruff format . && uv run ruff check . && uv run mypy src tests && uv run pytest
```

Sandbox and Postgres tests need Docker and skip without it. Log only through `evalry.log.get_logger`. A score change fails
`tests/golden`; update `tests/golden/expected.json` only on purpose.

## Retention and legal hold

Per project, a tenant admin sets how long stored run code is kept and can place a legal hold:

```
PUT  /v1/projects/{project_id}/retention        {"code_days": 90}
PUT  /v1/projects/{project_id}/retention        {"code_days": 90, "hold": true, "reason": "case 42"}   # freeze
PUT  /v1/projects/{project_id}/retention        {"code_days": 90}                                       # release
POST /v1/projects/{project_id}/retention/purge  # deletes code of runs older than the window
```

- Only stored run **code** is purged. Run records, scores, gate decisions, baselines and the audit log stay, so aggregates
  and approvals outlive the code. A purged run reads back with empty `code`.
- A hold stops every purge until a later setting releases it. Each change is a new immutable version, audited.
- Nothing runs the purge for you: call it from your own scheduler (for example daily). It is safe to repeat.
- On a versioned S3 bucket, a purge leaves delete markers; add a lifecycle rule to expire old versions.
- Deletion requests are covered below.

### Scheduled purge

Run the purge on a schedule as an operator (same environment as `bootstrap-tenant`, plus the object store settings):

```
uv run evalry retention-purge                 # every tenant, once (use a cron job or a Kubernetes CronJob)
uv run evalry retention-purge acme --interval-s 86400   # one tenant, repeating daily until stopped
```

It deletes expired run code in every project that has a window, skips projects under a legal hold, and audits each pass
(`retention.purged`, `retention.purge_skipped`, actor and source `operator`). Exit 2 if a project failed (for example no object
store); the other projects are still purged.

### Deletion requests

A tenant admin can delete the stored code of one run or a whole project, with a required reason:

```
PUT /v1/projects/{project_id}/runs/{run_id}/content-deletion   {"reason": "ticket 77"}
PUT /v1/projects/{project_id}/content-deletion                 {"reason": "offboarding"}
GET /v1/projects/{project_id}/runs/{run_id}/content-deletion
```

The operator can do the same for a whole tenant: `uv run evalry delete-content acme --reason "offboarding" --yes` (add
`--project` or `--run` to narrow it). Deletion is refused with 409 while a project is under a legal hold, is audited
(`run.content_deleted`), and cannot be undone. Run records, scores, gate decisions and the audit log stay. Each deleted run gets an
immutable record, so reading it returns empty `code` and `evalry restore-verify` does not report the code as lost. Repeating a
request is safe; the first record stands.

### Erasing a dataset version

A tenant admin can erase a dataset version's content on request:

```
PUT /v1/projects/{project_id}/datasets/{dataset_id}/versions/{version}/erasure   {"reason": "ticket 77"}
GET /v1/projects/{project_id}/datasets/{dataset_id}/versions/{version}/erasure
```

The operator can do the same: `uv run evalry dataset-erase acme app ds v1 --reason "ticket 77" --yes`.

What goes: the version's items, its held-out items, and the task content (prompts and hidden tests) of **every suite built from it**,
because a suite keeps its own copy. What stays: the version's id and content hash, the suites' ids and hashes, run records, scores,
baselines, gate decisions and the audit log, so past results still say exactly what they measured. The version is deprecated first,
so it can never gate again, and a suite built from it can no longer run (`409` says why). Refused with `409` under a legal hold.
It cannot be undone, is audited (`dataset.erased`, counts only), and asking again returns the first record. In PostgreSQL the
change happens inside one function (migration 0027) that can only act on the tenant the API bound from the token; the application
role still has no UPDATE or DELETE on the tables, and the immutability triggers still refuse every change made any other way.

Not covered: the dataset's quality-check reports (they can quote findings), copies you exported or uploaded elsewhere, backups
(they age out under your backup retention), and code a model generated from the content (that is run code: delete it with the
run deletion above). Erasing a dataset does not erase runs made on it.


## Tenant quotas

An operator limits what one tenant can use, so it cannot starve the others. A tenant cannot change its own limits: there is no
API route for it, only this command (same environment as `bootstrap-tenant`):

```
uv run evalry tenant-quota-set acme --max-concurrent 10 --max-queued 500 --max-monthly-spend-usd 2000 --max-storage-mb 10240
```

- `--max-concurrent`: jobs running at once across the tenant's projects. Workers read it from the database when they claim a
  job; without it the worker's `--tenant-max-concurrent` default (20) applies. The dev in-process queue ignores it.
- `--max-queued`: a run request that would push the tenant's waiting jobs over this is refused with `429` and queues nothing.
  The check is not atomic, so two simultaneous requests can overshoot it slightly.
- Each change is a new immutable version and is audited. The same limits again change nothing; an omitted limit is removed.
- `--max-monthly-spend-usd`: once the tenant's recorded runs this calendar month (UTC) cost this much, a new run request is
  refused with `429`. Spend is counted when a run is recorded, so runs still in flight are not in it and a run can overshoot
  the limit by what was already queued. Per-run and per-project budgets still apply.
- `--max-storage-mb`: a run whose code would take the tenant's stored code over this is refused with `429` and stores nothing.
  Identical code another run already stores is counted again (conservative). Delete content (see retention) to free space.
- Not built: a running spend total (the month's spend is summed from run records).

## Plugins and interface versions

A plugin is a Python package that registers an entry point in the `evalry.plugins` group. The entry point resolves to an object
with a `manifest` naming the plugin, its kind (`generator`, `grader`, `language-profile`, `source`, `sink`) and the interface
version it targets:

```python
manifest = {"name": "acme-lint", "kind": "grader", "interface": "1.0"}
```

`uv run evalry plugins` loads everything installed and lists what was accepted or refused (exit 2 if any was refused, so a deploy
check can fail on it). A plugin is refused, with a reason that says what to do, when its interface major version differs from the
platform's, when it needs a newer minor than the platform provides, when its manifest is missing or invalid, when it fails to
import, or when its kind and name are already taken. Current interface versions are in `evalry.plugins.INTERFACE_VERSIONS`.

**Generator plugins are served by the generator service.** Set `EVALRY_GEN_PLUGIN=<plugin name>` on the generator service and it
uses that plugin instead of Anthropic; workers and sandboxes are unchanged and still never see a provider key, because the plugin
runs in the one process that may hold keys. The plugin object needs `create_generator(model, rates)` returning an object with
`generate(prompt, *, sample) -> Generation` (`evalry.generation.base`); `model` and `rates` are the service's
`EVALRY_GEN_MODEL` and price settings (still required, no defaults), and `Generation.model` must be the identifier the provider
reports. The data-classification gate runs before any prompt reaches the plugin. If the named plugin is missing, was refused, or
has no factory, the service refuses to start (exit 2) and says why. An error inside the plugin is a generic 502 to the worker; only
its type is logged, never its message. A plugin backend has no agent support yet, so tier 4 steps answer 501 with it.

Limits: loading imports the plugin inside the Evalry process, so install only plugins you trust (the plan's per-plugin sandbox
with declared permissions is not built). Only generator plugins are consumed. Grader, language-profile, source and sink plugins
are loaded and listed but nothing uses them yet: a grader would receive model-written code, which may run only inside the
sandbox, so graders wait for the plugin sandbox.

## SAML sign-in

Besides OIDC bearer tokens, Evalry can act as a SAML 2.0 service provider (SP-initiated, HTTP-Redirect request, HTTP-POST
response). After a valid assertion it mints a short-lived token that the API accepts like any other; roles still come from the
subject (the assertion's `NameID`), exactly as with OIDC.

Turn it on by naming the identity provider (all of these are then required; `evalry-api` startup lists anything missing):

| Variable | Meaning |
| --- | --- |
| `EVALRY_SAML_IDP_ENTITY_ID`, `EVALRY_SAML_IDP_SSO_URL` | The identity provider's entity id and https sign-on URL |
| `EVALRY_SAML_IDP_CERT_FILE` | PEM with its signing certificate(s); several let it roll keys without downtime |
| `EVALRY_SAML_SP_ENTITY_ID`, `EVALRY_SAML_ACS_URL` | This service's entity id and its public `https://.../saml/acs` URL |
| `EVALRY_SAML_TOKEN_KEY_FILE` | PEM private key (EC P-256 or RSA) that signs the minted tokens; keep it secret |
| `EVALRY_SAML_TENANT` **or** `EVALRY_SAML_TENANT_ATTRIBUTE` | One tenant for every user, or the SAML attribute that names the user's tenant |
| `EVALRY_SAML_TOKEN_TTL_S` | Token lifetime, 60 to 3600 seconds (default 900) |

Give the identity provider's administrator `GET /saml/metadata` (or the entity id and ACS URL), and ask for: assertions
signed with SHA-256 or better, `NameID` set to the user's stable id (the same value you grant roles to), an
`AuthnStatement`, audience `EVALRY_SAML_SP_ENTITY_ID`, and the tenant attribute if you use one.

Users start at `GET /saml/login`. A successful sign-in returns `{"access_token": ..., "expires_in": ...}` from `POST /saml/acs`;
send the token as `Authorization: Bearer`. Every sign-in is audited (`auth.signed_in`). A refused response gets one generic 401;
the reason is in the logs (logger `evalry.saml`), never the assertion's contents.

What is checked: the pinned certificate's signature (only the signed XML is read, which defeats signature wrapping), no DTDs
or entities, issuer, audience, recipient, validity window, an authentication statement, and that the response answers a
sign-in this server started. Each request and assertion works once. Not supported: encrypted assertions, signed AuthnRequests,
single logout, IdP-initiated sign-in.

Replay protection: with PostgreSQL (`EVALRY_DB_APP_DSN`) each request and assertion id is recorded in the database (`saml_seen`,
migration 0025), so a response is accepted once across all API instances; expired ids are deleted as sign-ins happen. Without
PostgreSQL (dev) the ids live in the process, which is right for one instance only.

Limits: the token is returned as JSON, so a browser app must collect it itself; there is
no session revocation, so keep the lifetime short. Tested against a simulated identity provider only, not yet a real one
(Okta, Entra ID, Keycloak): do that in staging before relying on it.
