import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from evalry.api.server import ConfigError, bootstrap_tenant, build_app, build_stores, load_settings
from evalry.api.server import main as server_main
from evalry.cli import main as cli_main
from evalry.schemas import GraderScore, RunRecord, SampleResult
from evalry.storage.pgstore import PostgresBackend
from evalry.storage.sqlite import SQLiteBackend
from tests.conftest import PgDb

ISS, AUD = "https://issuer.test", "evalry-api"
SECRET_DSN_PASSWORD, SECRET_KEY = "s3cr3t-db-password", "s3cr3t-gate-key"


@pytest.fixture(scope="module")
def private_key() -> Any:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def key_file(tmp_path: Path, private_key: Any) -> Path:
    path = tmp_path / "issuer.pem"
    path.write_bytes(
        private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return path


def dev_env(key_file: Path, **extra: str) -> dict[str, str]:
    return {
        "EVALRY_ENV": "dev", "EVALRY_OIDC_ISSUER": ISS, "EVALRY_OIDC_AUDIENCE": AUD,
        "EVALRY_OIDC_PUBLIC_KEY_FILE": str(key_file), **({} if "EVALRY_DB_APP_DSN" in extra else {"EVALRY_DB_SQLITE": ":memory:"}), **extra,
    }  # fmt: skip


def token(private_key: Any, sub: str, tenant: str) -> dict[str, str]:
    claims = {"sub": sub, "iss": ISS, "aud": AUD, "exp": int(time.time()) + 300, "tenant_id": tenant}
    return {"Authorization": "Bearer " + jwt.encode(claims, private_key, algorithm="RS256")}


def run_json(run_id: str = "r1") -> dict[str, Any]:
    rec = RunRecord(
        run_id=run_id, suite_version="s1", started_at=datetime(2026, 11, 10, tzinfo=UTC),
        results=[SampleResult(
            task_id="t", task_hash="h", sample=0, generator_model="m", code="c", composite=1.0,
            scores=[GraderScore(grader="tests", grader_version="2", score=1.0)], isolation="rpc",
        )],
    )  # fmt: skip
    return rec.model_dump(mode="json")


# -- configuration ------------------------------------------------------------------------------------------------------


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ConfigError) as e:
        load_settings({})
    msg = str(e.value)
    for needle in ("EVALRY_ENV", "EVALRY_OIDC_ISSUER", "EVALRY_OIDC_AUDIENCE", "EVALRY_OIDC_JWKS_URL"):
        assert needle in msg


def test_production_and_staging_need_a_database_and_production_needs_a_key(key_file: Path) -> None:
    base = {
        "EVALRY_OIDC_ISSUER": ISS,
        "EVALRY_OIDC_AUDIENCE": AUD,
        "EVALRY_OIDC_JWKS_URL": "https://issuer.test/jwks.json",
    }
    with pytest.raises(ConfigError, match="EVALRY_DB_APP_DSN is required in staging"):
        load_settings({**base, "EVALRY_ENV": "staging"})
    with pytest.raises(ConfigError) as e:
        load_settings({**base, "EVALRY_ENV": "production"})
    assert "EVALRY_DB_APP_DSN" in str(e.value) and "EVALRY_GATE_KEY" in str(e.value)
    ok = load_settings(
        {
            **base,
            "EVALRY_ENV": "production",
            "EVALRY_DB_APP_DSN": "host=h",
            "EVALRY_GATE_KEY": "k",
            "EVALRY_S3_BUCKET": "b",
            "EVALRY_S3_ACCESS_KEY": "a",
            "EVALRY_S3_SECRET_KEY": "s",
        }
    )
    assert (ok.host, ok.port, ok.environment) == (
        "127.0.0.1",
        8000,
        "production",
    )  # loopback unless told otherwise


def test_dev_only_features_are_refused_elsewhere(key_file: Path) -> None:
    base = {
        "EVALRY_ENV": "staging",
        "EVALRY_OIDC_ISSUER": ISS,
        "EVALRY_OIDC_AUDIENCE": AUD,
        "EVALRY_DB_APP_DSN": "host=h",
    }
    with pytest.raises(ConfigError) as e:
        load_settings(
            {**base, "EVALRY_OIDC_PUBLIC_KEY_FILE": str(key_file), "EVALRY_DEV_TENANTS": "acme:alice"}
        )
    msg = str(e.value)
    assert "only allowed when EVALRY_ENV=dev" in msg and "EVALRY_DEV_TENANTS is only allowed" in msg


@pytest.mark.parametrize(
    ("name", "value"),
    [("EVALRY_OIDC_JWKS_URL", "http://issuer.test/jwks"), ("EVALRY_PORT", "99999"), ("EVALRY_PORT", "abc"),
     ("EVALRY_DEV_TENANTS", "Bad Tenant:alice"), ("EVALRY_DEV_TENANTS", "acme")],
)  # fmt: skip
def test_malformed_values_are_rejected(key_file: Path, name: str, value: str) -> None:
    with pytest.raises(ConfigError):
        load_settings(dev_env(key_file, **{name: value}))


def test_error_messages_never_contain_secret_values(key_file: Path) -> None:
    env: Mapping[str, str] = {
        "EVALRY_ENV": "production", "EVALRY_DB_APP_DSN": f"host=h password={SECRET_DSN_PASSWORD}",
        "EVALRY_DB_ADMIN_DSN": f"host=h password={SECRET_DSN_PASSWORD}", "EVALRY_GATE_KEY": SECRET_KEY,
        "EVALRY_OIDC_JWKS_URL": "http://insecure", "EVALRY_PORT": "x",
    }  # fmt: skip
    with pytest.raises(ConfigError) as e:
        load_settings(env)
    assert SECRET_DSN_PASSWORD not in str(e.value) and SECRET_KEY not in str(e.value)


def test_main_exits_2_with_the_problems_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    for name in [k for k in list(__import__("os").environ) if k.startswith("EVALRY_")]:
        monkeypatch.delenv(name)
    with pytest.raises(SystemExit) as e:
        server_main()
    cap = capfd.readouterr()
    assert e.value.code == 2 and "EVALRY_ENV" in cap.out + cap.err  # the log record, on whichever stream


def test_sqlite_is_dev_only_and_excludes_postgres(key_file: Path, tmp_path: Path) -> None:
    db = str(tmp_path / "evalry.db")
    with pytest.raises(ConfigError, match="EVALRY_DB_SQLITE is only allowed when EVALRY_ENV=dev"):
        load_settings({**dev_env(key_file), "EVALRY_ENV": "staging", "EVALRY_DB_SQLITE": db})
    with pytest.raises(ConfigError, match="EVALRY_DB_SQLITE or EVALRY_DB_APP_DSN, not both"):
        load_settings(dev_env(key_file, EVALRY_DB_SQLITE=db, EVALRY_DB_APP_DSN="postgresql://x"))


def test_dev_sqlite_keeps_tenants_across_restarts(key_file: Path, tmp_path: Path) -> None:
    env = dev_env(
        key_file, EVALRY_DB_SQLITE=str(tmp_path / "evalry.db"), EVALRY_AUDIT_FILE=str(tmp_path / "a.jsonl")
    )
    first, _ = build_stores(load_settings(env))
    assert isinstance(first, SQLiteBackend)
    first.create_tenant("acme", "alice")
    first.close()
    second, _ = build_stores(load_settings(env))
    assert second.is_tenant_admin("acme", "alice")


def test_dev_defaults_to_a_sqlite_file_unless_a_database_is_set(key_file: Path) -> None:
    bare = {k: v for k, v in dev_env(key_file).items() if k != "EVALRY_DB_SQLITE"}
    assert load_settings(bare).sqlite_path == Path("evalry.db")
    assert load_settings({**bare, "EVALRY_DB_APP_DSN": "postgresql://x"}).sqlite_path is None
    assert load_settings({**bare, "EVALRY_DB_SQLITE": "other.db"}).sqlite_path == Path("other.db")


def test_restarting_dev_with_the_same_tenants_keeps_the_data(tmp_path: Path, key_file: Path) -> None:
    env = dev_env(
        key_file,
        EVALRY_DB_SQLITE=str(tmp_path / "evalry.db"),
        EVALRY_AUDIT_FILE=str(tmp_path / "a.jsonl"),
        EVALRY_DEV_TENANTS="acme:alice",
    )
    build_app(load_settings(env))
    build_app(load_settings(env))  # a second start must not fail on the tenant that is already there


# -- dev mode (memory store, local audit file) --------------------------------------------------------------------------


def test_dev_app_runs_end_to_end_with_dev_tenants(tmp_path: Path, key_file: Path, private_key: Any) -> None:
    settings = load_settings(
        dev_env(
            key_file,
            EVALRY_DEV_TENANTS="acme:alice,globex:bob",
            EVALRY_AUDIT_FILE=str(tmp_path / "audit.jsonl"),
        )
    )
    client = TestClient(build_app(settings))
    alice = token(private_key, "alice", "acme")
    assert client.get("/healthz").status_code == 200
    assert client.post("/v1/projects", json={"project_id": "app"}, headers=alice).status_code == 201
    assert client.get("/v1/projects/app/runs", headers=token(private_key, "bob", "globex")).status_code == 404
    assert (tmp_path / "audit.jsonl").read_text().count(
        "\n"
    ) >= 3  # tenants created, project created, access denied


# -- PostgreSQL: bootstrap, the API, the audit chain in the database, and an outage -------------------------------------


def pg_env(db: PgDb, key_file: Path, **extra: str) -> dict[str, str]:
    return dev_env(key_file, EVALRY_DB_APP_DSN=db.app_dsn, EVALRY_DB_ADMIN_DSN=db.admin_dsn, **extra)


def test_bootstrap_command_and_a_full_flow_on_postgres(
    pg_db: PgDb,
    key_file: Path,
    private_key: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for k, v in pg_env(pg_db, key_file).items():
        monkeypatch.setenv(k, v)
    assert cli_main(["bootstrap-tenant", "acme", "alice", "--operator", "ops"]) == 0
    assert cli_main(["bootstrap-tenant", "globex", "bob", "--operator", "ops"]) == 0
    assert (
        cli_main(["bootstrap-tenant", "acme", "carol"]) == 2 and "already exists" in capsys.readouterr().err
    )
    assert cli_main(["bootstrap-tenant", "Bad_Id", "x"]) == 2

    app = build_app(load_settings(pg_env(pg_db, key_file)))
    client = TestClient(app)
    alice, bob = token(private_key, "alice", "acme"), token(private_key, "bob", "globex")
    assert client.post("/v1/projects", json={"project_id": "app"}, headers=alice).status_code == 201
    assert (
        client.put("/v1/projects/app/members/dana", json={"role": "author"}, headers=alice).status_code == 204
    )
    assert (
        client.post(
            "/v1/projects/app/runs", json=run_json("r1"), headers=token(private_key, "dana", "acme")
        ).status_code
        == 201
    )
    assert client.get("/v1/projects/app/runs/r1", headers=alice).json()["run_id"] == "r1"
    assert (
        client.get("/v1/projects/app/runs/r1", headers=bob).status_code == 404
    )  # another tenant, same database
    rule = {"name": "g", "suite_version": "s1", "grader_version": "2"}
    assert client.post("/v1/projects/app/runs/r1/gate", json={"rule": rule}, headers=alice).status_code == 200

    with psycopg.connect(pg_db.admin_dsn) as c:
        chains: dict[str, int] = dict(
            c.execute("SELECT chain_id, count(*) FROM audit_events GROUP BY chain_id").fetchall()
        )
        actions = [
            r[0]
            for r in c.execute(
                "SELECT action FROM audit_events WHERE chain_id = 'acme' ORDER BY seq"
            ).fetchall()
        ]
    assert set(chains) == {"acme", "globex"}
    assert actions[:2] == ["tenant.created", "project.created"] and {
        "member.granted",
        "run.recorded",
        "gate.rehearsed",
        "decision.recorded",
    } <= set(actions)
    _, audit = build_stores(load_settings(pg_env(pg_db, key_file)))
    assert audit.verify(tenant_id="acme") == [] and audit.verify(tenant_id="globex") == []


def test_bootstrap_needs_a_database(key_file: Path) -> None:
    with pytest.raises(ConfigError, match="needs EVALRY_DB_APP_DSN and EVALRY_DB_ADMIN_DSN"):
        bootstrap_tenant(load_settings(dev_env(key_file)), "acme", "alice", "ops")


def test_a_database_outage_is_a_503_that_does_not_leak_the_dsn(
    pg_db: PgDb, key_file: Path, private_key: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(pg_env(pg_db, key_file))
    bootstrap_tenant(settings, "acme", "alice", "ops")
    client = TestClient(build_app(settings), raise_server_exceptions=False)

    def down(self: PostgresBackend, *a: object, **k: object) -> bool:
        raise psycopg.OperationalError(f"connection failed: {pg_db.app_dsn}")

    monkeypatch.setattr(PostgresBackend, "project_exists", down)
    r = client.get("/v1/projects/app/runs", headers=token(private_key, "alice", "acme"))
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert r.json() == {"error": "The database is unavailable. Try again shortly."}
    assert "app-test-pw" not in r.text


# -- SAML sign-in configuration -------------------------------------------------------------------------------------------


def saml_env(tmp_path: Path, key_file: Path, idp: Any, **extra: str) -> dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric import ec

    from tests.helpers.saml import ACS, IDP, SP, SSO

    cert, token_key = tmp_path / "idp.pem", tmp_path / "token-key.pem"
    cert.write_bytes(idp.cert_pem)
    token_key.write_bytes(
        ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return dev_env(
        key_file, EVALRY_DEV_TENANTS="acme:alice@example.com", EVALRY_SAML_IDP_ENTITY_ID=IDP, EVALRY_SAML_IDP_SSO_URL=SSO,
        EVALRY_SAML_IDP_CERT_FILE=str(cert), EVALRY_SAML_SP_ENTITY_ID=SP, EVALRY_SAML_ACS_URL=ACS,
        EVALRY_SAML_TOKEN_KEY_FILE=str(token_key), EVALRY_SAML_TENANT="acme", **extra,
    )  # fmt: skip


def test_saml_is_off_unless_an_identity_provider_is_named_and_then_everything_is_required(
    key_file: Path,
) -> None:
    assert load_settings(dev_env(key_file)).saml is None
    with pytest.raises(ConfigError) as e:
        load_settings(dev_env(key_file, EVALRY_SAML_IDP_ENTITY_ID="https://idp.example.com"))
    msg = str(e.value)
    for needle in (
        "EVALRY_SAML_IDP_SSO_URL",
        "EVALRY_SAML_IDP_CERT_FILE",
        "EVALRY_SAML_ACS_URL",
        "EVALRY_SAML_TOKEN_KEY_FILE",
        "EVALRY_SAML_TENANT",
    ):
        assert needle in msg


def test_a_server_with_saml_signs_users_in_and_still_accepts_oidc_tokens(
    tmp_path: Path, key_file: Path, private_key: Any
) -> None:
    from tests.helpers.saml import build_response, make_idp, relay_state_from, request_id_from

    idp = make_idp()
    client = TestClient(build_app(load_settings(saml_env(tmp_path, key_file, idp))), follow_redirects=False)
    login = client.get("/saml/login")
    rid, state = request_id_from(login.headers["location"]), relay_state_from(login.headers["location"])
    r = client.post(
        "/saml/acs", headers={"content-type": "application/x-www-form-urlencoded"},
        content=f"SAMLResponse={build_response(idp, rid).replace('+', '%2B')}&RelayState={state}",
    )  # fmt: skip
    assert r.status_code == 200, r.text
    saml_token = {"Authorization": "Bearer " + r.json()["access_token"]}
    assert (
        client.post("/v1/projects", json={"project_id": "from-saml"}, headers=saml_token).status_code == 201
    )
    assert (
        client.post(
            "/v1/projects",
            json={"project_id": "from-oidc"},
            headers=token(private_key, "alice@example.com", "acme"),
        ).status_code
        == 201
    )
    assert (
        client.get("/v1/projects/from-saml/runs", headers={"Authorization": "Bearer nonsense"}).status_code
        == 401
    )


def test_a_saml_setup_that_cannot_start_says_why(tmp_path: Path, key_file: Path) -> None:
    from tests.helpers.saml import make_idp

    env = saml_env(tmp_path, key_file, make_idp())
    with pytest.raises(ConfigError, match="cannot start"):
        build_app(load_settings({**env, "EVALRY_SAML_IDP_CERT_FILE": str(tmp_path / "missing.pem")}))
    with pytest.raises(ConfigError, match="https"):
        build_app(load_settings({**env, "EVALRY_SAML_IDP_SSO_URL": "http://idp.example.com/sso"}))


# -- scheduled purge and deletion on request (operator commands) -----------------------------------------------------------


def seeded(tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A dev SQLite store holding two old runs for acme, one in a project with a 30-day window; the env the commands read."""
    from datetime import timedelta

    from evalry.access import Principal, Role, Store
    from evalry.audit.chain import AuditLog
    from evalry.storage.objects import FileObjectStore

    env = dev_env(key_file, EVALRY_DB_SQLITE=str(tmp_path / "db.sqlite"), EVALRY_OBJECT_DIR=str(tmp_path / "objects"),
                  EVALRY_AUDIT_FILE=str(tmp_path / "audit.jsonl"))  # fmt: skip
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    store = Store(
        AuditLog(tmp_path / "audit.jsonl"),
        SQLiteBackend(tmp_path / "db.sqlite"),
        FileObjectStore(tmp_path / "objects"),
    )
    store.bootstrap_tenant("acme", "admin", operator="ops")
    admin = store.view(Principal("admin", "acme"))
    for project in ("app", "other"):
        admin.create_project(project)
        admin.grant(project, "author", Role.AUTHOR)
        record = RunRecord.model_validate(run_json(f"{project}-run"))
        record = record.model_copy(
            update={
                "started_at": datetime.now(UTC) - timedelta(days=90),
                "results": [record.results[0].model_copy(update={"code": f"code of {project}"})],
            }
        )
        store.view(Principal("author", "acme")).put_run(project, record)
    admin.set_retention("app", code_days=30)
    return store, admin


def test_the_scheduled_purge_command_deletes_expired_code_and_reports_a_clean_pass(
    tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, admin = seeded(tmp_path, key_file, monkeypatch)
    assert cli_main(["retention-purge", "--operator", "cron"]) == 0
    assert "purged 1 objects in 2 projects" in capsys.readouterr().out
    assert admin.get_run("app", "app-run").results[0].code == ""  # past its 30-day window
    assert admin.get_run("other", "other-run").results[0].code == "code of other"  # no window: kept


def test_the_purge_command_can_repeat_on_an_interval_until_stopped(
    tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import time

    seeded(tmp_path, key_file, monkeypatch)
    sleeps: list[int] = []

    def fake_sleep(seconds: int) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", fake_sleep)
    assert cli_main(["retention-purge", "--interval-s", "3600"]) == 0
    assert sleeps == [3600, 3600]
    assert sum(line.startswith("purged ") for line in capsys.readouterr().out.splitlines()) == 2


def test_delete_content_needs_confirmation_a_reason_and_respects_a_hold(
    tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, admin = seeded(tmp_path, key_file, monkeypatch)
    assert cli_main(["delete-content", "acme", "--reason", "ticket 1"]) == 2  # no --yes
    assert "--yes" in capsys.readouterr().err
    admin.set_retention("other", code_days=None, hold=True, reason="case 42")
    assert cli_main(["delete-content", "acme", "--reason", "ticket 1", "--yes"]) == 2  # `other` is held
    assert "legal hold" in capsys.readouterr().err
    admin.set_retention("other", code_days=None)
    assert cli_main(["delete-content", "acme", "--reason", "ticket 1", "--yes"]) == 0
    assert "run records and scores are kept" in capsys.readouterr().out
    assert admin.get_run("other", "other-run").results[0].code == ""
    assert cli_main(["delete-content", "nobody", "--reason", "x", "--yes"]) == 2


def test_tenant_quota_set_takes_spend_and_storage_limits(
    tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = seeded(tmp_path, key_file, monkeypatch)
    args = [
        "tenant-quota-set",
        "acme",
        "--max-monthly-spend-usd",
        "250.5",
        "--max-storage-mb",
        "2",
        "--operator",
        "ops",
    ]
    assert cli_main(args) == 0
    assert "max_monthly_spend_usd=250.5 max_storage_bytes=2097152" in capsys.readouterr().out
    quota = store._b.list_quotas("acme")[-1]
    assert (quota.max_monthly_spend_usd, quota.max_storage_bytes) == (250.5, 2 * 1024 * 1024)
    assert (
        cli_main(["tenant-quota-set", "acme", "--max-monthly-spend-usd", "0", "--operator", "ops"]) == 2
    )  # must be positive


def test_worker_bind_commands_on_postgres_refuse_bad_input_and_audit_each_change(
    pg_db: PgDb,
    key_file: Path,
    private_key: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from evalry.gates.attestation import new_keypair

    for k, v in pg_env(pg_db, key_file).items():
        monkeypatch.setenv(k, v)
    assert cli_main(["bootstrap-tenant", "acme", "alice", "--operator", "ops"]) == 0
    capsys.readouterr()
    bind = ["worker-bind", "acme", "w1", "evalry_w_acme", "--operator", "ops"]
    assert cli_main(bind) == 2 and "no registered key" in capsys.readouterr().err  # key first
    client = TestClient(build_app(load_settings(pg_env(pg_db, key_file))))
    put = client.put(
        "/v1/worker-keys/w1",
        json={"public_key": new_keypair()[1].decode()},
        headers=token(private_key, "alice", "acme"),
    )
    assert put.status_code == 201
    assert cli_main(["worker-bind", "acme", "w1", "no_such_role"]) == 2
    assert "cannot log in" in capsys.readouterr().err
    assert cli_main(bind) == 0 and "can now only be completed by the login bound" in capsys.readouterr().out
    assert cli_main(["worker-bind", "acme", "w1", "evalry_worker", "--operator", "ops"]) == 0
    assert "replacing 'evalry_w_acme'" in capsys.readouterr().out
    assert cli_main(["worker-unbind", "acme", "w1", "--operator", "ops"]) == 0
    assert "no longer checks logins" in capsys.readouterr().out
    assert cli_main(["worker-unbind", "acme", "w1"]) == 2 and "no login binding" in capsys.readouterr().err
    with psycopg.connect(pg_db.admin_dsn) as c:
        actions = [
            r[0] for r in c.execute("SELECT event->>'action' FROM audit_events WHERE chain_id = 'acme'")
        ]
    assert actions.count("worker.bound") == 2 and actions.count("worker.unbound") == 1


def test_dataset_erase_command_needs_confirmation_and_erases_on_request(
    tmp_path: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import date

    from evalry import datasets as ds
    from evalry.datasets.checks import run_checks

    store, admin = seeded(tmp_path, key_file, monkeypatch)
    item = ds.DatasetItem.model_validate({
        "id": "a", "content": {"kind": "code_task", "prompt": "p"}, "split": "dev",
        "provenance": {"source": "synthetic", "author": "t", "licence": "MIT", "created": date(2026, 12, 1), "synthetic": True},
    })  # fmt: skip
    version = ds.DatasetVersion(
        dataset_id="ds", version="v1", items=[item], created_by="author", created_at=datetime.now(UTC)
    )
    record, held = ds.split_version(version)
    first = ds.DatasetEvent(
        dataset_id="ds", version="v1", state="draft", actor="author", at=version.created_at
    )
    assert store._b.put_dataset_version("acme", "app", record, held, first, run_checks(version))

    args = ["dataset-erase", "acme", "app", "ds", "v1", "--reason", "ticket 3", "--operator", "ops"]
    assert cli_main(args) == 2 and "--yes" in capsys.readouterr().err  # no confirmation
    admin.set_retention("app", code_days=None, hold=True, reason="case 42")
    assert cli_main([*args, "--yes"]) == 2 and "legal hold" in capsys.readouterr().err
    admin.set_retention("app", code_days=None)
    assert cli_main([*args, "--yes"]) == 0
    assert "erased: 1 items of ds@v1" in capsys.readouterr().out
    assert cli_main([*args, "--yes"]) == 0 and "already erased" in capsys.readouterr().out
    assert admin.get_dataset("app", "ds", "v1").items == []
    assert cli_main(["dataset-erase", "acme", "app", "ds", "nope", "--reason", "x", "--yes"]) == 2
    assert cli_main(["dataset-erase", "nobody", "app", "ds", "v1", "--reason", "x", "--yes"]) == 2
