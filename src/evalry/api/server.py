"""Server entry point: build the API from environment variables and run it.

Configuration is validated up front and every problem is reported at once, never echoing a secret value. staging and
production require PostgreSQL; SQLite (the default when no database is set) and the local audit file exist for ``dev`` only. Secrets (database passwords
inside the DSNs, the gate signing key) come from the environment, so they are not in a file or on a command line. The server
binds to loopback unless told otherwise; put TLS termination and a body-size limit in front of it.
"""

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from evalry.access import Store
from evalry.access.errors import Conflict
from evalry.access.store import PurgeResult
from evalry.api.app import create_app
from evalry.api.core.auth import JwksKeys, KeyResolver, StaticKeys, TokenVerifier, Verifier, VerifierChain
from evalry.api.core.saml import ReplayCache, SamlConfig, SamlService, load_certs
from evalry.audit.chain import AuditLog
from evalry.billing.quota import TenantQuota
from evalry.gates.hard import Environment
from evalry.log import get_logger
from evalry.retention import DatasetErasure
from evalry.scheduler.jobs import JobQueue, JobStore
from evalry.storage.backend import Backend, MemoryBackend
from evalry.storage.objects import FileObjectStore, ObjectStore, S3ObjectStore
from evalry.storage.pgjobs import PostgresJobQueue
from evalry.storage.pgstore import PostgresAuditSink, PostgresBackend, PostgresReplayCache
from evalry.storage.sqlite import SQLiteBackend

log = get_logger("api-server")

_ENVIRONMENTS: tuple[str, ...] = ("dev", "staging", "production")
_TENANT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class ConfigError(Exception):
    """One or more settings are missing or unsafe. The message lists all of them."""


@dataclass(frozen=True)
class SamlSettings:
    idp_entity_id: str
    idp_sso_url: str
    idp_cert_file: Path
    sp_entity_id: str
    acs_url: str
    token_key_file: Path
    tenant: str | None
    tenant_attribute: str | None
    token_ttl_s: int


@dataclass(frozen=True)
class Settings:
    environment: Environment
    issuer: str
    audience: str
    tenant_claim: str
    jwks_url: str | None
    public_key_file: Path | None
    db_app_dsn: str | None
    db_admin_dsn: str | None
    audit_file: Path
    gate_key: bytes | None
    dev_tenants: tuple[tuple[str, str], ...]
    host: str
    port: int
    object_dir: Path | None = None
    s3_bucket: str | None = None
    s3_endpoint: str | None = None
    s3_keys: tuple[str, str] | None = None
    sqlite_path: Path | None = None
    saml: SamlSettings | None = None


def load_settings(env: Mapping[str, str]) -> Settings:
    problems: list[str] = []

    def get(name: str) -> str | None:
        return env.get(name) or None

    environment = get("EVALRY_ENV")
    if environment not in _ENVIRONMENTS:
        problems.append("EVALRY_ENV must be one of dev, staging, production.")
    is_dev = environment == "dev"

    issuer, audience = get("EVALRY_OIDC_ISSUER"), get("EVALRY_OIDC_AUDIENCE")
    if not issuer:
        problems.append(
            "EVALRY_OIDC_ISSUER is required (the token issuer, for example https://login.example.com)."
        )
    if not audience:
        problems.append("EVALRY_OIDC_AUDIENCE is required (the audience tokens must be issued for).")

    jwks, key_file = get("EVALRY_OIDC_JWKS_URL"), get("EVALRY_OIDC_PUBLIC_KEY_FILE")
    if jwks and not jwks.startswith("https://"):
        problems.append("EVALRY_OIDC_JWKS_URL must be an https:// URL.")
    if key_file and not is_dev:
        problems.append(
            "EVALRY_OIDC_PUBLIC_KEY_FILE is only allowed when EVALRY_ENV=dev; use EVALRY_OIDC_JWKS_URL."
        )
    if not jwks and not (key_file and is_dev):
        problems.append(
            "Set EVALRY_OIDC_JWKS_URL (or, in dev only, EVALRY_OIDC_PUBLIC_KEY_FILE) so tokens can be verified."
        )

    app_dsn, admin_dsn = get("EVALRY_DB_APP_DSN"), get("EVALRY_DB_ADMIN_DSN")
    if environment in ("staging", "production") and not app_dsn:
        problems.append(f"EVALRY_DB_APP_DSN is required in {environment}: SQLite is for dev only.")

    sqlite = get("EVALRY_DB_SQLITE")
    if is_dev and not sqlite and not app_dsn:
        sqlite = "evalry.db"  # dev default: state survives a restart without any setup
    if sqlite and not is_dev:
        problems.append("EVALRY_DB_SQLITE is only allowed when EVALRY_ENV=dev; use EVALRY_DB_APP_DSN.")
    if sqlite and app_dsn:
        problems.append("Set EVALRY_DB_SQLITE or EVALRY_DB_APP_DSN, not both.")

    object_dir, bucket = get("EVALRY_OBJECT_DIR"), get("EVALRY_S3_BUCKET")
    access_key, secret_key = get("EVALRY_S3_ACCESS_KEY"), get("EVALRY_S3_SECRET_KEY")
    if object_dir and not is_dev:
        problems.append("EVALRY_OBJECT_DIR is only allowed when EVALRY_ENV=dev; use EVALRY_S3_BUCKET.")
    if object_dir and bucket:
        problems.append("Set EVALRY_OBJECT_DIR or EVALRY_S3_BUCKET, not both.")
    if environment in ("staging", "production") and not bucket:
        problems.append(f"EVALRY_S3_BUCKET is required in {environment}: run code is kept in object storage.")
    if bucket and not (access_key and secret_key):
        problems.append("EVALRY_S3_ACCESS_KEY and EVALRY_S3_SECRET_KEY are required with EVALRY_S3_BUCKET.")

    gate_key = get("EVALRY_GATE_KEY")
    if environment == "production" and not gate_key:
        problems.append("EVALRY_GATE_KEY is required in production: gate decisions must be signed.")

    dev_tenants: list[tuple[str, str]] = []
    if raw := get("EVALRY_DEV_TENANTS"):
        if not is_dev:
            problems.append("EVALRY_DEV_TENANTS is only allowed when EVALRY_ENV=dev.")
        else:
            for part in raw.split(","):
                tenant, _, admin = part.partition(":")
                if not _TENANT_ID.fullmatch(tenant) or not admin:
                    problems.append("EVALRY_DEV_TENANTS must look like 'acme:alice,globex:bob'.")
                    break
                dev_tenants.append((tenant, admin))

    saml: SamlSettings | None = None
    if get(
        "EVALRY_SAML_IDP_ENTITY_ID"
    ):  # SAML is on when the identity provider is named; then everything else is required
        names = ("IDP_ENTITY_ID", "IDP_SSO_URL", "IDP_CERT_FILE", "SP_ENTITY_ID", "ACS_URL", "TOKEN_KEY_FILE")
        missing = [f"EVALRY_SAML_{n}" for n in names if not get(f"EVALRY_SAML_{n}")]
        ttl = get("EVALRY_SAML_TOKEN_TTL_S") or "900"
        if missing:
            problems.append(f"SAML sign-in needs {', '.join(missing)} as well.")
        if bool(get("EVALRY_SAML_TENANT")) == bool(get("EVALRY_SAML_TENANT_ATTRIBUTE")):
            problems.append(
                "Set exactly one of EVALRY_SAML_TENANT (every user belongs to it) or EVALRY_SAML_TENANT_ATTRIBUTE."
            )
        if not ttl.isdigit():
            problems.append("EVALRY_SAML_TOKEN_TTL_S must be a number of seconds.")
        if not missing and ttl.isdigit():
            saml = SamlSettings(
                idp_entity_id=env["EVALRY_SAML_IDP_ENTITY_ID"], idp_sso_url=env["EVALRY_SAML_IDP_SSO_URL"],
                idp_cert_file=Path(env["EVALRY_SAML_IDP_CERT_FILE"]), sp_entity_id=env["EVALRY_SAML_SP_ENTITY_ID"],
                acs_url=env["EVALRY_SAML_ACS_URL"], token_key_file=Path(env["EVALRY_SAML_TOKEN_KEY_FILE"]),
                tenant=get("EVALRY_SAML_TENANT"), tenant_attribute=get("EVALRY_SAML_TENANT_ATTRIBUTE"), token_ttl_s=int(ttl),
            )  # fmt: skip

    port_text = get("EVALRY_PORT") or "8000"
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        problems.append("EVALRY_PORT must be a number from 1 to 65535.")
        port_text = "8000"

    if problems:
        raise ConfigError("Invalid configuration:\n- " + "\n- ".join(problems))
    assert environment and issuer and audience  # narrowed by the checks above
    return Settings(
        environment=environment,  # type: ignore[arg-type]
        issuer=issuer,
        audience=audience,
        tenant_claim=get("EVALRY_TENANT_CLAIM") or "tenant_id",
        jwks_url=jwks,
        public_key_file=Path(key_file) if key_file else None,
        db_app_dsn=app_dsn,
        db_admin_dsn=admin_dsn,
        audit_file=Path(get("EVALRY_AUDIT_FILE") or "evalry-audit.jsonl"),
        gate_key=gate_key.encode() if gate_key else None,
        dev_tenants=tuple(dev_tenants),
        host=get("EVALRY_HOST") or "127.0.0.1",
        port=int(port_text),
        object_dir=Path(object_dir) if object_dir else None,
        s3_bucket=bucket,
        s3_endpoint=get("EVALRY_S3_ENDPOINT"),
        s3_keys=(access_key, secret_key) if bucket and access_key and secret_key else None,
        sqlite_path=Path(sqlite) if sqlite else None,
        saml=saml,
    )


def _keys(settings: Settings) -> KeyResolver:
    if settings.jwks_url:
        return JwksKeys(settings.jwks_url)
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    assert settings.public_key_file is not None  # load_settings guarantees one of the two
    return StaticKeys(load_pem_public_key(settings.public_key_file.read_bytes()))


def build_stores(settings: Settings) -> tuple[Backend, AuditLog]:
    """PostgreSQL backend with the audit chain in the database, or (dev only) SQLite or memory with a local audit file."""
    if settings.sqlite_path:
        return SQLiteBackend(settings.sqlite_path), AuditLog(settings.audit_file)
    if settings.db_app_dsn:
        pg = PostgresBackend(settings.db_app_dsn, admin_dsn=settings.db_admin_dsn)
        return pg, AuditLog(PostgresAuditSink(pg))
    return MemoryBackend(), AuditLog(settings.audit_file)


def build_objects(settings: Settings) -> ObjectStore | None:
    """S3-compatible bucket, or (dev only) a local directory. None keeps run code inline in the database."""
    if settings.s3_bucket:
        import boto3  # type: ignore[import-untyped]  # shortcut: no stubs, upgrade to boto3-stubs if typing matters

        assert settings.s3_keys  # load_settings requires keys with a bucket
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_keys[0],
            aws_secret_access_key=settings.s3_keys[1],
        )
        return S3ObjectStore(client, settings.s3_bucket)
    return FileObjectStore(settings.object_dir) if settings.object_dir else None


def build_app(settings: Settings) -> FastAPI:
    backend, audit = build_stores(settings)
    store = Store(audit, backend, build_objects(settings))
    for (
        tenant,
        admin,
    ) in (
        settings.dev_tenants
    ):  # dev convenience: a persistent SQLite file may already hold them from the last run
        try:
            store.bootstrap_tenant(tenant, admin, operator="dev-startup")
        except Conflict:
            pass
    verifier = TokenVerifier(
        issuer=settings.issuer,
        audience=settings.audience,
        keys=_keys(settings),
        tenant_claim=settings.tenant_claim,
    )
    saml = _saml_service(
        settings, audit, PostgresReplayCache(backend) if isinstance(backend, PostgresBackend) else None
    )
    chain: Verifier = verifier
    if saml is not None:  # tokens minted after a SAML sign-in are checked against Evalry's own key and issuer
        chain = VerifierChain(
            verifier,
            TokenVerifier(
                issuer=saml.config.token_issuer, audience=saml.config.token_audience,
                keys=StaticKeys(saml.public_key), tenant_claim=settings.tenant_claim,
            ),
        )  # fmt: skip
    queue_for: Callable[[str], JobStore]
    if settings.db_app_dsn:
        pg_queue = PostgresJobQueue(
            settings.db_app_dsn, tenant_id="-"
        )  # "-" is no tenant: every view rebinds it
        queue_for = pg_queue.for_tenant
    else:
        local = JobQueue()  # dev only: nothing outside this process can work it
        queue_for = lambda tenant: local
    return create_app(
        queue_for=queue_for,
        store=store,
        audit=audit,
        verifier=chain,
        environment=settings.environment,
        gate_key=settings.gate_key,
        saml=saml,
    )


def _saml_service(
    settings: Settings, audit: AuditLog, replay: ReplayCache | None = None
) -> SamlService | None:
    if settings.saml is None:
        return None
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    cfg = settings.saml
    try:
        service_config = SamlConfig(
            idp_entity_id=cfg.idp_entity_id, idp_sso_url=cfg.idp_sso_url, idp_certs=load_certs(cfg.idp_cert_file.read_bytes()),
            sp_entity_id=cfg.sp_entity_id, acs_url=cfg.acs_url, token_issuer=cfg.sp_entity_id, token_audience=settings.audience,
            tenant=cfg.tenant, tenant_attribute=cfg.tenant_attribute, tenant_claim=settings.tenant_claim,
            token_ttl_s=cfg.token_ttl_s,
        )  # fmt: skip
        key = load_pem_private_key(cfg.token_key_file.read_bytes(), password=None)
        return SamlService(service_config, key, audit=audit, replay=replay)
    except (ValueError, TypeError, OSError) as e:
        raise ConfigError(f"SAML sign-in is configured but cannot start: {e}") from e


def bootstrap_tenant(settings: Settings, tenant_id: str, admin_subject: str, operator: str) -> None:
    """Operator action: create a tenant and its first admin. Needs the admin connection; never reachable over HTTP."""
    if not settings.db_app_dsn or not settings.db_admin_dsn:
        raise ConfigError(
            "Creating a tenant needs EVALRY_DB_APP_DSN and EVALRY_DB_ADMIN_DSN (a PostgreSQL database, not the dev SQLite file)."
        )
    if not _TENANT_ID.fullmatch(tenant_id):
        raise ConfigError("Tenant ids use lowercase letters, digits and hyphens, up to 63 characters.")
    backend, audit = build_stores(settings)
    try:
        Store(audit, backend).bootstrap_tenant(tenant_id, admin_subject, operator=operator)
    finally:
        if isinstance(backend, PostgresBackend):
            backend.close()


def set_tenant_quota(
    settings: Settings, tenant_id: str, *, max_concurrent: int | None, max_queued: int | None, operator: str,
    max_monthly_spend_usd: float | None = None, max_storage_bytes: int | None = None,
) -> TenantQuota:  # fmt: skip
    """Operator action: set a tenant's limits. Never reachable over HTTP, so a tenant cannot raise its own."""
    backend, audit = build_stores(settings)
    try:
        return Store(audit, backend).set_tenant_quota(
            tenant_id, max_concurrent=max_concurrent, max_queued=max_queued, operator=operator,
            max_monthly_spend_usd=max_monthly_spend_usd, max_storage_bytes=max_storage_bytes,
        )  # fmt: skip
    finally:
        if isinstance(backend, PostgresBackend):
            backend.close()


def _pg_operator(settings: Settings) -> tuple[PostgresBackend, AuditLog]:
    if not settings.db_app_dsn or not settings.db_admin_dsn:
        raise ConfigError(
            "Binding a worker needs EVALRY_DB_APP_DSN and EVALRY_DB_ADMIN_DSN (a PostgreSQL database, not the dev SQLite file)."
        )
    backend, audit = build_stores(settings)
    assert isinstance(backend, PostgresBackend)
    return backend, audit


def bind_worker(settings: Settings, tenant_id: str, worker_id: str, login: str, operator: str) -> str | None:
    """Operator action: only database login ``login`` may complete jobs signed by ``worker_id``. Returns the login replaced."""
    backend, audit = _pg_operator(settings)
    try:
        try:
            previous = backend.bind_worker_login(tenant_id, worker_id, login)
        except ValueError as e:
            raise ConfigError(str(e)) from e
        audit.append(
            operator, "worker.bound", worker_id, source="operator", tenant_id=tenant_id,
            details={"login": login, "replaced": previous or ""},
        )  # fmt: skip
        return previous
    finally:
        backend.close()


def unbind_worker(settings: Settings, tenant_id: str, worker_id: str, operator: str) -> int | None:
    """Operator action: remove a binding. Returns the bindings the tenant has left, or None if there was none."""
    backend, audit = _pg_operator(settings)
    try:
        left = backend.unbind_worker_login(tenant_id, worker_id)
        if left is not None:
            audit.append(
                operator,
                "worker.unbound",
                worker_id,
                source="operator",
                tenant_id=tenant_id,
                details={"left": str(left)},
            )
        return left
    finally:
        backend.close()


def _operator_store(settings: Settings) -> tuple[Store, Backend]:
    backend, audit = build_stores(settings)
    return Store(audit, backend, build_objects(settings)), backend


def purge_retention(settings: Settings, tenants: list[str] | None, operator: str) -> list[PurgeResult]:
    """Operator action: delete expired run code across tenants. Never reachable over HTTP; run it on a schedule."""
    store, backend = _operator_store(settings)
    try:
        return store.purge_retention(tenants, operator=operator)
    finally:
        if isinstance(backend, PostgresBackend):
            backend.close()


def delete_content(
    settings: Settings, tenant_id: str, *, project: str | None, run: str | None, reason: str, operator: str
) -> tuple[int, int]:
    """Operator action: delete stored run code on a tenant's request. Never reachable over HTTP."""
    store, backend = _operator_store(settings)
    try:
        return store.delete_content(tenant_id, project=project, run=run, reason=reason, operator=operator)
    finally:
        if isinstance(backend, PostgresBackend):
            backend.close()


def erase_dataset(
    settings: Settings,
    tenant_id: str,
    project: str,
    dataset_id: str,
    version: str,
    *,
    reason: str,
    operator: str,
) -> tuple[DatasetErasure, bool]:
    """Operator action: erase a dataset version's content (and its suites') on a tenant's request. Never reachable over HTTP."""
    store, backend = _operator_store(settings)
    try:
        return store.erase_dataset(tenant_id, project, dataset_id, version, reason=reason, operator=operator)
    finally:
        if isinstance(backend, PostgresBackend):
            backend.close()


def main() -> None:
    try:
        settings = load_settings(os.environ)
        app = build_app(settings)
    except ConfigError as e:
        log.error("invalid configuration", error=str(e))
        log.flush()  # SystemExit follows; do not lose the record
        raise SystemExit(2) from e
    uvicorn.run(
        app, host=settings.host, port=settings.port, access_log=False
    )  # requests are logged by the app
