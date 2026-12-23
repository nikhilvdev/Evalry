"""What the OpenAPI document says about the API: its description, tag descriptions and a tag and summary for every operation.

FastAPI cannot know how to describe the API to a reader. That lives here, in one table, and a test fails if a route has no entry.
"""

DESCRIPTION = """\
Evalry evaluates AI-generated code, the datasets behind it and the evals themselves, with isolation, audit trails and roles.

**Authentication.** Every call except `/healthz` needs `Authorization: Bearer <OIDC access token>`. The tenant comes from the
token's `tenant_id` claim, never from the request. Roles (viewer, author, approver, admin) are granted per project.

**Errors.** Every error is JSON: `{"error": "what happened and what to do"}`, plus `problems` (a list of `{field, message}`) on
422. Error responses never contain the submitted values. A project or record that belongs to another tenant is reported as 404,
the same as one that does not exist.

**Immutability and retries.** Runs, decisions, suite versions and dataset versions are immutable. `PUT` of a version is
idempotent: the identical content again returns 200 with the same hash; different content under the same name is 409.

**Versioning.** Paths start with `/v1`. The API follows semantic versioning and supports the previous major version for six months.
Every response carries an `X-Request-ID` header; quote it when reporting a problem.
"""

TAGS: list[dict[str, str]] = [
    {"name": "health", "description": "Liveness."},
    {"name": "projects", "description": "Projects and who may do what in them."},
    {
        "name": "runs",
        "description": "Evaluation runs: queue them, import them, read their immutable results.",
    },
    {
        "name": "suites",
        "description": "Immutable suite versions: the tasks, including hidden tests, that a run executes.",
    },
    {
        "name": "baselines",
        "description": "Runs approved as the comparison point of regression gates, with who approved them and when.",
    },
    {
        "name": "worker-keys",
        "description": "The public keys of the workers a tenant trusts to vouch for held-out results. Tenant admins register and revoke them.",
    },
    {
        "name": "retention",
        "description": "How long a project keeps raw run code, and the legal hold that freezes it. Tenant admins change it.",
    },
    {
        "name": "audit",
        "description": "The tenant's hash-chained audit log, exported as a signed bundle that can be checked offline.",
    },
    {
        "name": "datasets",
        "description": "Versioned datasets with provenance, splits, a review lifecycle and automatic quality checks. "
        "Held-out items are accepted but never returned.",
    },
    {"name": "judges", "description": "Calibration records that decide whether an LLM judge may gate."},
    {
        "name": "labeling",
        "description": "Blind human labeling that produces golden labels for judge calibration.",
    },
    {"name": "gates", "description": "Signed gate decisions, and disputes of a blocking decision."},
    {"name": "monitoring", "description": "Eval health, production signals and eval incidents."},
]

# route function name -> (tag, summary). The operationId is the name in camelCase.
OPERATIONS: dict[str, tuple[str, str]] = {
    "healthz": ("health", "Check that the API is up"),
    "create_project": ("projects", "Create a project"),
    "grant_role": ("projects", "Grant a role on a project"),
    "revoke_role": ("projects", "Revoke a member's role"),
    "import_run": ("runs", "Import a run record"),
    "list_runs": ("runs", "List runs"),
    "get_run": ("runs", "Get a run"),
    "request_run": ("runs", "Queue a run of a suite"),
    "run_status": ("runs", "Check a queued run"),
    "create_suite": ("suites", "Create a suite version"),
    "create_suite_from_dataset": ("suites", "Create a suite version from an approved dataset"),
    "list_suites": ("suites", "List suite versions"),
    "get_suite": ("suites", "Get a suite version"),
    "list_datasets": ("datasets", "List datasets"),
    "list_dataset_versions": ("datasets", "List the versions of a dataset"),
    "create_dataset_version": ("datasets", "Create a dataset version"),
    "get_dataset": ("datasets", "Get a dataset version"),
    "list_dataset_items": ("datasets", "List a version's items"),
    "get_dataset_checks": ("datasets", "Get a version's quality-check report"),
    "get_dataset_history": ("datasets", "Get a version's lifecycle history"),
    "get_dataset_coverage": ("datasets", "Get a version's split and tag coverage"),
    "move_dataset": ("datasets", "Move a version through its lifecycle"),
    "get_dataset_diff": ("datasets", "Compare two versions of a dataset"),
    "record_calibration": ("judges", "Record a judge calibration"),
    "list_calibrations": ("judges", "List judge calibrations"),
    "create_label_batch": ("labeling", "Start a labeling batch"),
    "next_label_item": ("labeling", "Get the next item to label"),
    "put_label": ("labeling", "Submit a label"),
    "adjudicate_label": ("labeling", "Adjudicate a disagreement"),
    "label_status": ("labeling", "Get a batch's status"),
    "export_labels": ("labeling", "Export golden labels"),
    "approve_baseline": ("baselines", "Approve a run as a baseline"),
    "retire_baseline": ("baselines", "Retire a baseline"),
    "list_baselines": ("baselines", "List baselines"),
    "get_baseline": ("baselines", "Get a baseline"),
    "register_worker_key": ("worker-keys", "Register a worker's public key"),
    "revoke_worker_key": ("worker-keys", "Revoke a worker's key"),
    "list_worker_keys": ("worker-keys", "List worker keys"),
    "get_worker_key": ("worker-keys", "Get a worker key"),
    "get_retention": ("retention", "Get the retention policy"),
    "set_retention": ("retention", "Set the retention window and legal hold"),
    "purge_retention": ("retention", "Purge expired run code"),
    "delete_run_content": ("retention", "Delete a run's stored code on request"),
    "get_content_deletion": ("retention", "Get a run's content deletion record"),
    "delete_project_content": ("retention", "Delete a project's stored run code on request"),
    "erase_dataset": ("retention", "Erase a dataset version's content on request"),
    "get_dataset_erasure": ("retention", "Get a dataset version's erasure record"),
    "export_audit": ("audit", "Export the audit chain"),
    "record_gate_decision": ("gates", "Record a gate decision"),
    "record_regression_decision": ("gates", "Record a regression gate decision"),
    "get_decision": ("gates", "Get a gate decision"),
    "open_dispute": ("gates", "Dispute a blocking decision"),
    "get_dispute": ("gates", "Get a dispute"),
    "list_disputes": ("gates", "List disputes"),
    "resolve_dispute": ("gates", "Resolve a dispute"),
    "eval_health": ("monitoring", "Get eval health"),
    "ingest_signals": ("monitoring", "Ingest production signals"),
    "production_monitor": ("monitoring", "Compare offline scores with production"),
    "open_incident": ("monitoring", "Open an eval incident"),
    "list_incidents": ("monitoring", "List eval incidents"),
    "close_incident": ("monitoring", "Close an eval incident"),
}

ERROR_TEXT = {
    "400": "The cursor is not valid; start again without one.",
    "401": "The access token is missing, invalid or expired.",
    "403": "Your role on this project does not allow this.",
    "404": "Not found, or it belongs to another tenant.",
    "409": "The record already exists or its state does not allow this.",
    "422": "The request is not valid; `problems` lists each field.",
}
