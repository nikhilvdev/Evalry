"""A local Evalry for trying things out: Postgres in Docker, the API in dev mode, and tokens you mint yourself.

Why it exists: the dataset checks that gate approval (`dataset-validate`) and the worker queue need Postgres, and the API only
accepts tokens signed by a key it trusts. This script starts both and signs tokens with a throwaway key, so a person can walk
the whole flow on one machine. Dev only: fixed local passwords, one trusted key on disk, no TLS. Never put real data in it.

    uv run python scripts/local_stack.py up               # start (first run creates the database and tenant "acme", admin "alice")
    uv run python scripts/local_stack.py project app      # project "app": alice admin, bob author, carol approver
    eval "$(uv run python scripts/local_stack.py env)"    # EVALRY_API, EVALRY_TOKEN (alice), EVALRY_DB_WORKER_DSN
    uv run python scripts/local_stack.py token carol      # a token for any subject
    uv run python scripts/local_stack.py down [--wipe]    # stop; --wipe also deletes the database and keys

State lives in `.evalry-local/` (override with EVALRY_LOCAL_DIR). Needs Docker.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent
STATE = Path(os.environ.get("EVALRY_LOCAL_DIR", ROOT / ".evalry-local")).resolve()
CONTAINER, VOLUME = "evalry-local-pg", "evalry-local-pgdata"
PG_PORT, API_PORT = 55432, 8765
PW = "local-trial-only"  # not a secret: this database only ever holds throwaway data
ISSUER, AUDIENCE, TENANT = "https://issuer.local", "evalry-api", "acme"
API = f"http://127.0.0.1:{API_PORT}"


def dsn(user: str) -> str:
    return f"host=127.0.0.1 port={PG_PORT} user={user} password={PW} dbname=evalry"


def run(*cmd: str, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        cmd, capture_output=True, text=True, env={**os.environ, **(env or {})}, cwd=ROOT, check=False
    )
    if check and r.returncode:
        sys.exit(
            f"error: `{' '.join(cmd[:3])}` failed ({r.returncode}).\n{r.stderr.strip() or r.stdout.strip()}"
        )
    return r


def postgres_image() -> str:
    """Use the digest-pinned image the production-like compose file uses, so there is one place to bump it."""
    m = re.search(r"image:\s*(postgres:\S+)", (ROOT / "deploy" / "docker-compose.yml").read_text())
    if not m:
        sys.exit(
            "error: no postgres image found in deploy/docker-compose.yml. Fix the file or edit scripts/local_stack.py."
        )
    return m.group(1)


def api_env() -> dict[str, str]:
    return {
        "EVALRY_ENV": "dev",
        "EVALRY_DB_APP_DSN": dsn("evalry_app"),
        "EVALRY_OIDC_ISSUER": ISSUER,
        "EVALRY_OIDC_AUDIENCE": AUDIENCE,
        "EVALRY_OIDC_PUBLIC_KEY_FILE": str(STATE / "oidc.pub"),
        "EVALRY_OBJECT_DIR": str(STATE / "objects"),
        "EVALRY_GATE_KEY": "local-trial-gate-key",
        "EVALRY_PORT": str(API_PORT),
        "EVALRY_AUDIT_FILE": str(STATE / "audit.jsonl"),
    }


def ensure_key() -> None:
    if (STATE / "oidc.key").exists():
        return
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (STATE / "oidc.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (STATE / "oidc.key").chmod(0o600)
    (STATE / "oidc.pub").write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )


def token(sub: str, hours: int = 8) -> str:
    if not (STATE / "oidc.key").exists():
        sys.exit("error: no local key yet. Run `uv run python scripts/local_stack.py up` first.")
    claims = {
        "sub": sub,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "tenant_id": TENANT,
        "exp": int(time.time()) + hours * 3600,
    }
    return jwt.encode(claims, (STATE / "oidc.key").read_bytes(), "RS256")


def healthy() -> bool:
    try:
        urllib.request.urlopen(API + "/healthz", timeout=2)
        return True
    except OSError:
        return False


def api_pid() -> int | None:
    try:
        pid = int((STATE / "api.pid").read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def up() -> None:
    if not shutil.which("docker"):
        sys.exit(
            "error: Docker is not installed or not on PATH. Install Docker, start it, and run this again."
        )
    STATE.mkdir(parents=True, exist_ok=True)
    ensure_key()
    exists = run("docker", "inspect", CONTAINER, check=False).returncode == 0
    if exists:
        run("docker", "start", CONTAINER)
    else:
        run(
            "docker", "run", "-d", "--name", CONTAINER, "-p", f"127.0.0.1:{PG_PORT}:5432",
            "-v", f"{VOLUME}:/var/lib/postgresql/data",
            "-v", f"{ROOT / 'deploy' / 'postgres-init'}:/docker-entrypoint-initdb.d:ro",
            "-e", f"POSTGRES_PASSWORD={PW}", "-e", "POSTGRES_DB=evalry",
            "-e", f"EVALRY_PG_APP_PASSWORD={PW}", "-e", f"EVALRY_PG_WORKER_PASSWORD={PW}",
            postgres_image(),
        )  # fmt: skip
    # TCP, not the socket: during first-time init Postgres runs a temporary server that only listens on the socket.
    for _ in range(150):
        if (
            run(
                "docker", "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-d", "evalry", check=False
            ).returncode
            == 0
        ):
            break
        time.sleep(0.4)
    else:
        sys.exit(f"error: Postgres did not become ready. See `docker logs {CONTAINER}`.")
    admin = {
        "EVALRY_ADMIN_DSN": dsn("postgres"),
        "EVALRY_DB_ADMIN_DSN": dsn("postgres"),
        "EVALRY_DB_APP_DSN": dsn("evalry_app"),
    }
    run("uv", "run", "evalry", "migrate", env=admin)
    made = run(
        "uv", "run", "evalry", "bootstrap-tenant", TENANT, "alice", env={**api_env(), **admin}, check=False
    )
    print(
        "tenant:",
        "created" if made.returncode == 0 else "already there (or see: " + made.stderr.strip()[-120:] + ")",
    )
    if not healthy():
        with open(STATE / "api.log", "ab") as log:
            p = subprocess.Popen(
                ["uv", "run", "evalry-api"], cwd=ROOT, env={**os.environ, **api_env()},
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )  # fmt: skip
        (STATE / "api.pid").write_text(str(p.pid))
        for _ in range(150):
            if healthy():
                break
            time.sleep(0.4)
        else:
            sys.exit(f"error: the API did not start. See {STATE / 'api.log'}.")
    print(
        f'up: API {API}, tenant {TENANT}, admin alice. Next: project app; then eval "$(uv run python scripts/local_stack.py env)"'
    )


def call(method: str, path: str, sub: str, body: object) -> int:
    req = urllib.request.Request(
        API + path, method=method, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token(sub)}", "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return int(r.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def project(name: str) -> None:
    if not healthy():
        sys.exit("error: the API is not running. Run `uv run python scripts/local_stack.py up` first.")
    code = call("POST", "/v1/projects", "alice", {"project_id": name})
    if code not in (201, 409):
        sys.exit(f"error: creating project {name!r} returned {code}. See {STATE / 'api.log'}.")
    for sub, role in (("bob", "author"), ("carol", "approver")):
        if (code := call("PUT", f"/v1/projects/{name}/members/{sub}", "alice", {"role": role})) != 204:
            sys.exit(f"error: granting {role} to {sub} returned {code}. See {STATE / 'api.log'}.")
    print(f"project {name}: alice admin, bob author, carol approver. Tokens: `token bob`, `token carol`.")


def down(wipe: bool) -> None:
    if (pid := api_pid()) is not None:
        os.kill(pid, signal.SIGTERM)
    if wipe:
        run("docker", "rm", "-f", CONTAINER, check=False)
        run("docker", "volume", "rm", VOLUME, check=False)
        shutil.rmtree(STATE, ignore_errors=True)
        print("stopped and wiped.")
    else:
        run("docker", "stop", CONTAINER, check=False)
        print("stopped. Data kept; `up` starts it again.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("up", help="start Postgres and the API")
    pr = sub.add_parser("project", help="create a project with demo users")
    pr.add_argument("name")
    t = sub.add_parser("token", help="print a token for a subject")
    t.add_argument("subject")
    sub.add_parser("env", help="print export lines for the CLI")
    d = sub.add_parser("down", help="stop everything")
    d.add_argument("--wipe", action="store_true", help="also delete the database, keys and objects")
    a = p.parse_args()
    if a.cmd == "up":
        up()
    elif a.cmd == "project":
        project(a.name)
    elif a.cmd == "token":
        print(token(a.subject))
    elif a.cmd == "env":
        print(
            f"export EVALRY_API={API}\nexport EVALRY_TOKEN={token('alice')}\nexport EVALRY_DB_WORKER_DSN='{dsn('evalry_worker')}'"
        )
    else:
        down(a.wipe)


if __name__ == "__main__":
    main()
