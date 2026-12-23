"""PostgreSQL implementation of ``Backend`` (plan §8).

Every call runs in one transaction that first binds ``evalry.tenant_id`` (row-level security) and every query also filters by
tenant_id explicitly, so a mistake in either layer alone does not cross tenants. The application connects as a least-privilege
role; creating tenants uses a separate admin connection because it is an operator action.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from evalry.audit.chain import GENESIS, AuditEvent
from evalry.billing.quota import TenantQuota
from evalry.datasets import DatasetEvent, DatasetItem, DatasetRecord
from evalry.datasets.checks import CheckReport
from evalry.evalops.disputes import Dispute, Resolution
from evalry.evalops.labeling import Label, LabelBatch
from evalry.evalops.monitoring import Closure, Incident, Signal
from evalry.gates.attestation import WorkerKey, WorkerKeyRevocation
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import GateDecision
from evalry.judge.calibration import CalibrationRecord
from evalry.retention import ContentDeletion, DatasetErasure, RetentionSetting
from evalry.schemas import RunRecord, SuiteSource, Task
from evalry.storage.backend import PendingValidation, suite_hash


class UnsafeConnection(Exception):
    """The application role would bypass row-level security. Connect as a plain role, see 0001_init.sql."""


class PostgresBackend:
    def __init__(self, app_dsn: str, *, admin_dsn: str | None = None, max_connections: int = 10) -> None:
        self._admin_dsn = admin_dsn
        self._pool = ConnectionPool(app_dsn, min_size=1, max_size=max_connections, open=True)
        try:
            with self._pool.connection() as conn:
                row = conn.execute(
                    "SELECT rolsuper OR rolbypassrls, current_user FROM pg_roles WHERE rolname = current_user"
                ).fetchone()
            if row is None or row[0]:
                raise UnsafeConnection(
                    f"Database role {row[1] if row else '?'!r} is a superuser or has BYPASSRLS, so tenant isolation in the "
                    "database would not apply. Connect the application as an ordinary role (evalry_app)."
                )
        except BaseException:
            self._pool.close()
            raise

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def _tx(self, tenant_id: str) -> Iterator[psycopg.Connection]:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "SELECT set_config('evalry.tenant_id', %s, true)", (tenant_id,)
            )  # true: this transaction only
            yield conn

    # -- tenants (operator) ----------------------------------------------------------------------------------------

    def create_tenant(self, tenant_id: str, admin_subject: str) -> bool:
        if self._admin_dsn is None:
            raise RuntimeError(
                "Creating a tenant needs an admin connection. Pass admin_dsn to PostgresBackend."
            )
        with psycopg.connect(self._admin_dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('evalry.tenant_id', %s, true)", (tenant_id,))
            if (
                conn.execute(
                    "INSERT INTO tenants (tenant_id) VALUES (%s) ON CONFLICT DO NOTHING", (tenant_id,)
                ).rowcount
                == 0
            ):
                return False
            conn.execute(
                "INSERT INTO tenant_admins (tenant_id, subject) VALUES (%s, %s)", (tenant_id, admin_subject)
            )
            return True

    def is_tenant_admin(self, tenant_id: str, subject: str) -> bool:
        with self._tx(tenant_id) as c:
            return (
                c.execute(
                    "SELECT 1 FROM tenant_admins WHERE tenant_id = %s AND subject = %s", (tenant_id, subject)
                ).fetchone()
                is not None
            )

    # -- projects and members --------------------------------------------------------------------------------------

    def project_exists(self, tenant_id: str, project_id: str) -> bool:
        with self._tx(tenant_id) as c:
            return (
                c.execute(
                    "SELECT 1 FROM projects WHERE tenant_id = %s AND project_id = %s", (tenant_id, project_id)
                ).fetchone()
                is not None
            )

    def create_project(self, tenant_id: str, project_id: str) -> bool:
        with self._tx(tenant_id) as c:
            return (
                c.execute(
                    "INSERT INTO projects (tenant_id, project_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (tenant_id, project_id),
                ).rowcount
                == 1
            )

    def member_role(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT role FROM project_members WHERE tenant_id = %s AND project_id = %s AND subject = %s",
                (tenant_id, project_id, subject),
            ).fetchone()
        return None if row is None else int(row[0])

    def set_member(self, tenant_id: str, project_id: str, subject: str, role: int) -> None:
        with self._tx(tenant_id) as c:
            c.execute(
                "INSERT INTO project_members (tenant_id, project_id, subject, role) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, project_id, subject) DO UPDATE SET role = EXCLUDED.role",
                (tenant_id, project_id, subject, role),
            )

    def remove_member(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "DELETE FROM project_members WHERE tenant_id = %s AND project_id = %s AND subject = %s RETURNING role",
                (tenant_id, project_id, subject),
            ).fetchone()
        return None if row is None else int(row[0])

    # -- runs and decisions (immutable) ----------------------------------------------------------------------------

    def put_run(self, tenant_id: str, project_id: str, record: RunRecord) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO runs (tenant_id, project_id, run_id, suite_version, started_at, record) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, record.run_id, record.suite_version, record.started_at,
                 Jsonb(record.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def get_run(self, tenant_id: str, project_id: str, run_id: str) -> RunRecord | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT record FROM runs WHERE tenant_id = %s AND project_id = %s AND run_id = %s",
                (tenant_id, project_id, run_id),
            ).fetchone()
        return None if row is None else RunRecord.model_validate(row[0])

    def list_runs(self, tenant_id: str, project_id: str) -> list[str]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT run_id FROM runs WHERE tenant_id = %s AND project_id = %s ORDER BY run_id COLLATE "C"',
                (tenant_id, project_id),
            ).fetchall()
        return [r[0] for r in rows]

    def put_decision(self, tenant_id: str, project_id: str, decision: GateDecision) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO gate_decisions (tenant_id, project_id, decision_id, run_id, outcome, environment, decision) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, decision.decision_id, decision.run_id, decision.outcome, decision.environment,
                 Jsonb(decision.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def get_decision(self, tenant_id: str, project_id: str, decision_id: str) -> GateDecision | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT decision FROM gate_decisions WHERE tenant_id = %s AND project_id = %s AND decision_id = %s",
                (tenant_id, project_id, decision_id),
            ).fetchone()
        return None if row is None else GateDecision.model_validate(row[0])

    def list_decisions(self, tenant_id: str, project_id: str) -> list[GateDecision]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT decision FROM gate_decisions WHERE tenant_id = %s AND project_id = %s ORDER BY recorded_at, decision_id",
                (tenant_id, project_id),
            ).fetchall()
        return [GateDecision.model_validate(r[0]) for r in rows]

    # -- judge calibrations (append-only) -----------------------------------------------------------------------------

    def put_baseline(self, tenant_id: str, project_id: str, baseline: Baseline) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO baselines (tenant_id, project_id, baseline_id, run_id, environment, baseline, approved_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, baseline.baseline_id, baseline.run_id, baseline.environment,
                 Jsonb(baseline.model_dump(mode="json")), baseline.approved_at),
            ).rowcount == 1  # fmt: skip

    def get_baseline(self, tenant_id: str, project_id: str, baseline_id: str) -> Baseline | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT baseline FROM baselines WHERE tenant_id = %s AND project_id = %s AND baseline_id = %s",
                (tenant_id, project_id, baseline_id),
            ).fetchone()
        return None if row is None else Baseline.model_validate(row[0])

    def list_baselines(self, tenant_id: str, project_id: str) -> list[Baseline]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT baseline FROM baselines WHERE tenant_id = %s AND project_id = %s ORDER BY baseline_id COLLATE "C"',
                (tenant_id, project_id),
            ).fetchall()
        return [Baseline.model_validate(r[0]) for r in rows]

    def put_retirement(self, tenant_id: str, project_id: str, retirement: Retirement) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO baseline_retirements (tenant_id, project_id, baseline_id, retired_at, retirement) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, retirement.baseline_id, retirement.retired_at, Jsonb(retirement.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def get_retirement(self, tenant_id: str, project_id: str, baseline_id: str) -> Retirement | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT retirement FROM baseline_retirements WHERE tenant_id = %s AND project_id = %s AND baseline_id = %s",
                (tenant_id, project_id, baseline_id),
            ).fetchone()
        return None if row is None else Retirement.model_validate(row[0])

    def list_retirements(self, tenant_id: str, project_id: str) -> list[Retirement]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT retirement FROM baseline_retirements WHERE tenant_id = %s AND project_id = %s ORDER BY baseline_id COLLATE "C"',
                (tenant_id, project_id),
            ).fetchall()
        return [Retirement.model_validate(r[0]) for r in rows]

    def bind_worker_login(self, tenant_id: str, worker_id: str, role_name: str) -> str | None:
        """Operator action: only the database login ``role_name`` may complete jobs signed by ``worker_id`` (migration 0026).
        Returns the login it replaces, if any. Needs the admin connection."""
        if self._admin_dsn is None:
            raise RuntimeError(
                "Binding a worker needs an admin connection. Pass admin_dsn to PostgresBackend."
            )
        with psycopg.connect(self._admin_dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('evalry.tenant_id', %s, true)", (tenant_id,))
            if not conn.execute(
                "SELECT 1 FROM worker_keys WHERE tenant_id = %s AND worker_id = %s", (tenant_id, worker_id)
            ).fetchone():
                raise ValueError(
                    f"Worker {worker_id!r} has no registered key in tenant {tenant_id!r}. Register it first (evalry worker-key-add)."
                )
            if not conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s AND rolcanlogin", (role_name,)
            ).fetchone():
                raise ValueError(
                    f"Database role {role_name!r} does not exist or cannot log in. Create the login first."
                )
            previous = conn.execute(
                "SELECT role_name FROM worker_logins WHERE tenant_id = %s AND worker_id = %s",
                (tenant_id, worker_id),
            ).fetchone()
            conn.execute(
                "INSERT INTO worker_logins VALUES (%s, %s, %s) "
                "ON CONFLICT (tenant_id, worker_id) DO UPDATE SET role_name = EXCLUDED.role_name",
                (tenant_id, worker_id, role_name),
            )
        return previous[0] if previous else None

    def unbind_worker_login(self, tenant_id: str, worker_id: str) -> int | None:
        """Operator action: remove a binding. Returns how many bindings the tenant has left (0 turns the check off for it),
        or None if the worker was not bound."""
        if self._admin_dsn is None:
            raise RuntimeError(
                "Unbinding a worker needs an admin connection. Pass admin_dsn to PostgresBackend."
            )
        with psycopg.connect(self._admin_dsn) as conn, conn.transaction():
            deleted = conn.execute(
                "DELETE FROM worker_logins WHERE tenant_id = %s AND worker_id = %s", (tenant_id, worker_id)
            ).rowcount
            if not deleted:
                return None
            row = conn.execute(
                "SELECT count(*) FROM worker_logins WHERE tenant_id = %s", (tenant_id,)
            ).fetchone()
        return int(row[0]) if row else 0

    def list_tenants(self) -> list[str]:
        if self._admin_dsn is None:
            raise RuntimeError(
                "Listing tenants needs an admin connection. Pass admin_dsn to PostgresBackend."
            )
        with psycopg.connect(self._admin_dsn) as conn:
            return [r[0] for r in conn.execute("SELECT tenant_id FROM tenants ORDER BY tenant_id")]

    def list_projects(self, tenant_id: str) -> list[str]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT project_id FROM projects WHERE tenant_id = %s ORDER BY project_id", (tenant_id,)
            ).fetchall()
        return [r[0] for r in rows]

    def erase_dataset(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str, *, requested_by: str, requested_at: datetime,
        reason: str,
    ) -> tuple[DatasetErasure, bool] | None:  # fmt: skip
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT evalry_erase_dataset(%s, %s, %s, %s, %s, %s)",
                (project_id, dataset_id, version, requested_by, requested_at, reason),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return DatasetErasure.model_validate(row[0]["erasure"]), bool(row[0]["new"])

    def get_dataset_erasure(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetErasure | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT erasure FROM dataset_erasures "
                "WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s AND version = %s",
                (tenant_id, project_id, dataset_id, version),
            ).fetchone()
        return DatasetErasure.model_validate(row[0]) if row else None

    def put_deletion(self, tenant_id: str, project_id: str, deletion: ContentDeletion) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO content_deletions (tenant_id, project_id, run_id, deletion) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (tenant_id, project_id, deletion.run_id, Jsonb(deletion.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def list_deletions(self, tenant_id: str, project_id: str) -> list[ContentDeletion]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT deletion FROM content_deletions WHERE tenant_id = %s AND project_id = %s ORDER BY run_id",
                (tenant_id, project_id),
            ).fetchall()
        return [ContentDeletion.model_validate(r[0]) for r in rows]

    def put_quota(self, tenant_id: str, quota: TenantQuota) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO tenant_quotas (tenant_id, version, quota) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, quota.version, Jsonb(quota.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def list_quotas(self, tenant_id: str) -> list[TenantQuota]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT quota FROM tenant_quotas WHERE tenant_id = %s ORDER BY version", (tenant_id,)
            ).fetchall()
        return [TenantQuota.model_validate(r[0]) for r in rows]

    def put_retention(self, tenant_id: str, project_id: str, setting: RetentionSetting) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO retention_settings (tenant_id, project_id, version, setting) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (tenant_id, project_id, setting.version, Jsonb(setting.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def list_retention(self, tenant_id: str, project_id: str) -> list[RetentionSetting]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT setting FROM retention_settings WHERE tenant_id = %s AND project_id = %s ORDER BY version",
                (tenant_id, project_id),
            ).fetchall()
        return [RetentionSetting.model_validate(r[0]) for r in rows]

    def put_worker_key(self, tenant_id: str, key: WorkerKey) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO worker_keys (tenant_id, worker_id, registered_at, worker_key) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (tenant_id, key.worker_id, key.registered_at, Jsonb(key.model_dump(mode="json"))),
            ).rowcount == 1  # fmt: skip

    def list_worker_keys(self, tenant_id: str) -> list[WorkerKey]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT worker_key FROM worker_keys WHERE tenant_id = %s ORDER BY worker_id COLLATE "C"',
                (tenant_id,),
            ).fetchall()
        return [WorkerKey.model_validate(r[0]) for r in rows]

    def put_worker_key_revocation(self, tenant_id: str, revocation: WorkerKeyRevocation) -> bool:
        with self._tx(
            tenant_id
        ) as c:  # selects from worker_keys so an unknown key is False, not a foreign-key error
            return c.execute(
                "INSERT INTO worker_key_revocations (tenant_id, worker_id, revoked_at, revocation) "
                "SELECT tenant_id, worker_id, %s, %s FROM worker_keys WHERE tenant_id = %s AND worker_id = %s "
                "ON CONFLICT DO NOTHING",
                (revocation.revoked_at, Jsonb(revocation.model_dump(mode="json")), tenant_id, revocation.worker_id),
            ).rowcount == 1  # fmt: skip

    def list_worker_key_revocations(self, tenant_id: str) -> list[WorkerKeyRevocation]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT revocation FROM worker_key_revocations WHERE tenant_id = %s ORDER BY worker_id COLLATE "C"',
                (tenant_id,),
            ).fetchall()
        return [WorkerKeyRevocation.model_validate(r[0]) for r in rows]

    def put_calibration(self, tenant_id: str, project_id: str, record: CalibrationRecord) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO judge_calibrations (tenant_id, project_id, calibration_id, judge_version, passed, record, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, record.calibration_id, record.judge_version, record.passed,
                 Jsonb(record.model_dump(mode="json")), record.created_at),
            ).rowcount == 1  # fmt: skip

    def list_calibrations(self, tenant_id: str, project_id: str) -> list[CalibrationRecord]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT record FROM judge_calibrations WHERE tenant_id = %s AND project_id = %s ORDER BY created_at, calibration_id",
                (tenant_id, project_id),
            ).fetchall()
        return [CalibrationRecord.model_validate(r[0]) for r in rows]

    # -- disputes (append-only) -----------------------------------------------------------------------------------------

    def put_dispute(self, tenant_id: str, project_id: str, dispute: Dispute) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO disputes (tenant_id, project_id, decision_id, dispute, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, dispute.decision_id, Jsonb(dispute.model_dump(mode="json")), dispute.created_at),
            ).rowcount == 1  # fmt: skip

    def get_dispute(self, tenant_id: str, project_id: str, decision_id: str) -> Dispute | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT dispute FROM disputes WHERE tenant_id = %s AND project_id = %s AND decision_id = %s",
                (tenant_id, project_id, decision_id),
            ).fetchone()
        return None if row is None else Dispute.model_validate(row[0])

    def list_disputes(self, tenant_id: str, project_id: str) -> list[Dispute]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT dispute FROM disputes WHERE tenant_id = %s AND project_id = %s ORDER BY created_at, decision_id",
                (tenant_id, project_id),
            ).fetchall()
        return [Dispute.model_validate(r[0]) for r in rows]

    def put_resolution(self, tenant_id: str, project_id: str, resolution: Resolution) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO dispute_resolutions (tenant_id, project_id, decision_id, resolution, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, resolution.decision_id, Jsonb(resolution.model_dump(mode="json")), resolution.created_at),
            ).rowcount == 1  # fmt: skip

    def get_resolution(self, tenant_id: str, project_id: str, decision_id: str) -> Resolution | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT resolution FROM dispute_resolutions WHERE tenant_id = %s AND project_id = %s AND decision_id = %s",
                (tenant_id, project_id, decision_id),
            ).fetchone()
        return None if row is None else Resolution.model_validate(row[0])

    # -- production monitoring (append-only) ----------------------------------------------------------------------------

    def put_signals(self, tenant_id: str, project_id: str, signals: list[Signal]) -> int:
        new = 0
        with self._tx(tenant_id) as c:
            for s in signals:
                new += c.execute(
                    "INSERT INTO production_signals (tenant_id, project_id, signal_id, task_id, kind, observed_at, signal) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (
                        tenant_id,
                        project_id,
                        s.signal_id,
                        s.task_id,
                        s.kind,
                        s.observed_at,
                        Jsonb(s.model_dump(mode="json")),
                    ),
                ).rowcount
        return new

    def list_signals(self, tenant_id: str, project_id: str, since: datetime) -> list[Signal]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT signal FROM production_signals WHERE tenant_id = %s AND project_id = %s AND observed_at >= %s",
                (tenant_id, project_id, since),
            ).fetchall()
        return [Signal.model_validate(r[0]) for r in rows]

    def put_incident(self, tenant_id: str, project_id: str, incident: Incident) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO eval_incidents (tenant_id, project_id, incident_id, task_id, incident, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, incident.incident_id, incident.task_id, Jsonb(incident.model_dump(mode="json")), incident.created_at),
            ).rowcount == 1  # fmt: skip

    def list_incidents(self, tenant_id: str, project_id: str) -> list[Incident]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT incident FROM eval_incidents WHERE tenant_id = %s AND project_id = %s ORDER BY created_at, incident_id",
                (tenant_id, project_id),
            ).fetchall()
        return [Incident.model_validate(r[0]) for r in rows]

    def put_closure(self, tenant_id: str, project_id: str, closure: Closure) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO incident_closures (tenant_id, project_id, incident_id, closure, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, closure.incident_id, Jsonb(closure.model_dump(mode="json")), closure.created_at),
            ).rowcount == 1  # fmt: skip

    def list_closures(self, tenant_id: str, project_id: str) -> list[Closure]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT closure FROM incident_closures WHERE tenant_id = %s AND project_id = %s",
                (tenant_id, project_id),
            ).fetchall()
        return [Closure.model_validate(r[0]) for r in rows]

    # -- human labeling (append-only) ---------------------------------------------------------------------------------

    def put_label_batch(self, tenant_id: str, project_id: str, batch: LabelBatch) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO label_batches (tenant_id, project_id, batch_id, batch, created_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, batch.batch_id, Jsonb(batch.model_dump(mode="json")), batch.created_at),
            ).rowcount == 1  # fmt: skip

    def get_label_batch(self, tenant_id: str, project_id: str, batch_id: str) -> LabelBatch | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT batch FROM label_batches WHERE tenant_id = %s AND project_id = %s AND batch_id = %s",
                (tenant_id, project_id, batch_id),
            ).fetchone()
        return None if row is None else LabelBatch.model_validate(row[0])

    def put_label(self, tenant_id: str, project_id: str, label: Label) -> bool:
        with self._tx(tenant_id) as c:
            return c.execute(
                "INSERT INTO labels (tenant_id, project_id, batch_id, item_id, reviewer, kind, label, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, project_id, label.batch_id, label.item_id, label.reviewer, label.kind,
                 Jsonb(label.model_dump(mode="json")), label.created_at),
            ).rowcount == 1  # fmt: skip

    def list_labels(self, tenant_id: str, project_id: str, batch_id: str) -> list[Label]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT label FROM labels WHERE tenant_id = %s AND project_id = %s AND batch_id = %s ORDER BY created_at, item_id",
                (tenant_id, project_id, batch_id),
            ).fetchall()
        return [Label.model_validate(r[0]) for r in rows]

    # -- datasets (immutable versions, append-only lifecycle, held-out items the API role cannot read) -------------------

    def put_dataset_version(
        self,
        tenant_id: str,
        project_id: str,
        record: DatasetRecord,
        held_out: list[DatasetItem],
        first_event: DatasetEvent,
        first_report: CheckReport,
    ) -> bool:
        with self._tx(tenant_id) as c:
            added = c.execute(
                "INSERT INTO dataset_versions (tenant_id, project_id, dataset_id, version, content_hash, sensitivity, "
                "items, held_out_count, held_out_gradable, held_out_tags, created_by, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (
                    tenant_id, project_id, record.dataset_id, record.version, record.content_hash, record.sensitivity,
                    Jsonb([i.model_dump(mode="json") for i in record.items]), record.held_out_count,
                    Jsonb(record.held_out_gradable), Jsonb(record.held_out_tags), record.created_by, record.created_at,
                ),
            ).rowcount  # fmt: skip
            if added != 1:
                return False
            # Write-only for the API role (migration 0011): it can store held-out items but never read them back.
            c.execute(
                "INSERT INTO dataset_held_out (tenant_id, project_id, dataset_id, version, items) VALUES (%s, %s, %s, %s, %s)",
                (
                    tenant_id, project_id, record.dataset_id, record.version,
                    Jsonb([i.model_dump(mode="json") for i in held_out]),
                ),
            )  # fmt: skip
            c.execute(
                "INSERT INTO dataset_events (tenant_id, project_id, dataset_id, version, event) VALUES (%s, %s, %s, %s, %s)",
                (
                    tenant_id,
                    project_id,
                    record.dataset_id,
                    record.version,
                    Jsonb(first_event.model_dump(mode="json")),
                ),
            )
            c.execute(
                "INSERT INTO dataset_check_reports (tenant_id, project_id, dataset_id, version, report) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    tenant_id,
                    project_id,
                    record.dataset_id,
                    record.version,
                    Jsonb(first_report.model_dump(mode="json")),
                ),
            )
        return True

    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetRecord | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT content_hash, sensitivity, items, held_out_count, created_by, created_at, held_out_gradable, held_out_tags "
                "FROM dataset_versions "
                "WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s AND version = %s",
                (tenant_id, project_id, dataset_id, version),
            ).fetchone()
        if row is None:
            return None
        return DatasetRecord(
            dataset_id=dataset_id, version=version, content_hash=row[0], sensitivity=row[1],
            items=[DatasetItem.model_validate(i) for i in row[2]], held_out_count=row[3],
            held_out_gradable=row[6], held_out_tags=row[7], created_by=row[4], created_at=row[5],
        )  # fmt: skip

    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetItem] | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT items FROM dataset_held_out "
                "WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s AND version = %s",
                (tenant_id, project_id, dataset_id, version),
            ).fetchone()
        return None if row is None else [DatasetItem.model_validate(i) for i in row[0]]

    def list_datasets(self, tenant_id: str, project_id: str) -> list[str]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT dataset_id FROM dataset_versions WHERE tenant_id = %s AND project_id = %s GROUP BY dataset_id ORDER BY dataset_id COLLATE "C"',
                (tenant_id, project_id),
            ).fetchall()
        return [r[0] for r in rows]

    def list_dataset_versions(self, tenant_id: str, project_id: str, dataset_id: str) -> list[str]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT version FROM dataset_versions WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s "
                'ORDER BY version COLLATE "C"',
                (tenant_id, project_id, dataset_id),
            ).fetchall()
        return [r[0] for r in rows]

    def put_dataset_event(self, tenant_id: str, project_id: str, event: DatasetEvent) -> bool:
        try:
            with self._tx(tenant_id) as c:
                c.execute(
                    "INSERT INTO dataset_events (tenant_id, project_id, dataset_id, version, event) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        tenant_id,
                        project_id,
                        event.dataset_id,
                        event.version,
                        Jsonb(event.model_dump(mode="json")),
                    ),
                )
        except psycopg.errors.ForeignKeyViolation:
            return False  # no such version
        return True

    def list_dataset_events(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetEvent]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT event FROM dataset_events WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s "
                "AND version = %s ORDER BY seq",
                (tenant_id, project_id, dataset_id, version),
            ).fetchall()
        return [DatasetEvent.model_validate(r[0]) for r in rows]

    def put_check_report(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        try:
            with self._tx(tenant_id) as c:
                c.execute(
                    "INSERT INTO dataset_check_reports (tenant_id, project_id, dataset_id, version, report) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        tenant_id,
                        project_id,
                        report.dataset_id,
                        report.version,
                        Jsonb(report.model_dump(mode="json")),
                    ),
                )
        except psycopg.errors.ForeignKeyViolation:
            return False  # no such version
        return True

    def list_check_reports(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[CheckReport]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                "SELECT report FROM dataset_check_reports WHERE tenant_id = %s AND project_id = %s AND dataset_id = %s "
                "AND version = %s ORDER BY seq",
                (tenant_id, project_id, dataset_id, version),
            ).fetchall()
        return [CheckReport.model_validate(r[0]) for r in rows]

    # The latest report of a version (aliased ``l``) still owes the reference-validation result.
    _WAITING = (
        "EXISTS (SELECT 1 FROM jsonb_array_elements(l.report -> 'results') e "
        "WHERE e ->> 'check' = 'reference_validation' AND e ->> 'status' = 'not_run')"
    )
    _LATEST = (
        "(SELECT report FROM dataset_check_reports r WHERE r.tenant_id = %s AND r.project_id = %s "
        "AND r.dataset_id = %s AND r.version = %s ORDER BY r.seq DESC LIMIT 1) l"
    )

    def list_pending_validations(self, limit: int) -> list[PendingValidation]:
        # No tenant is bound on purpose: the worker policies (migration 0014) decide which tenants this role may see.
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT v.tenant_id, v.project_id, v.dataset_id, v.version FROM dataset_versions v "
                "JOIN LATERAL (SELECT report FROM dataset_check_reports r WHERE r.tenant_id = v.tenant_id "
                "AND r.project_id = v.project_id AND r.dataset_id = v.dataset_id AND r.version = v.version "
                f"ORDER BY r.seq DESC LIMIT 1) l ON true WHERE {self._WAITING} ORDER BY v.created_at LIMIT %s",
                (limit,),
            ).fetchall()
        return [PendingValidation(*r) for r in rows]

    def complete_validation(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        key = (tenant_id, project_id, report.dataset_id, report.version)
        with self._tx(tenant_id) as c:
            # The lock serializes two workers on one version; the guard then sees the first one's committed report.
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("/".join(key),))
            return (
                c.execute(
                    "INSERT INTO dataset_check_reports (tenant_id, project_id, dataset_id, version, report) "
                    f"SELECT %s, %s, %s, %s, %s WHERE EXISTS (SELECT 1 FROM {self._LATEST} WHERE {self._WAITING})",
                    (*key, Jsonb(report.model_dump(mode="json")), *key),
                ).rowcount
                == 1
            )

    # -- suites (immutable versions) --------------------------------------------------------------------------------

    def put_suite(
        self,
        tenant_id: str,
        project_id: str,
        version: str,
        tasks: list[Task],
        created_by: str,
        source: SuiteSource | None = None,
    ) -> str | None:
        digest = suite_hash(tasks)
        with self._tx(tenant_id) as c:
            added = c.execute(
                "INSERT INTO suites (tenant_id, project_id, suite_version, content_hash, tasks, created_by, source) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (
                    tenant_id,
                    project_id,
                    version,
                    digest,
                    Jsonb([t.model_dump(mode="json") for t in tasks]),
                    created_by,
                    Jsonb(source.model_dump()) if source else None,
                ),
            ).rowcount
        return digest if added == 1 else None

    def get_suite_source(self, tenant_id: str, project_id: str, version: str) -> SuiteSource | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT source FROM suites WHERE tenant_id = %s AND project_id = %s AND suite_version = %s",
                (tenant_id, project_id, version),
            ).fetchone()
        return SuiteSource.model_validate(row[0]) if row and row[0] else None

    def get_suite(self, tenant_id: str, project_id: str, version: str) -> list[Task] | None:
        with self._tx(tenant_id) as c:
            row = c.execute(
                "SELECT tasks FROM suites WHERE tenant_id = %s AND project_id = %s AND suite_version = %s",
                (tenant_id, project_id, version),
            ).fetchone()
        return None if row is None else [Task.model_validate(t) for t in row[0]]

    def list_suites(self, tenant_id: str, project_id: str) -> list[str]:
        with self._tx(tenant_id) as c:
            rows = c.execute(
                'SELECT suite_version FROM suites WHERE tenant_id = %s AND project_id = %s ORDER BY suite_version COLLATE "C"',
                (tenant_id, project_id),
            ).fetchall()
        return [r[0] for r in rows]


class PostgresAuditSink:
    """Audit chains in PostgreSQL, one per tenant. Appends take a per-chain advisory lock inside the transaction, so
    concurrent writers (several API processes) extend the chain one after another instead of forking it."""

    def __init__(self, backend: PostgresBackend) -> None:
        self._pool = backend._pool

    def append(self, tenant_id: str | None, make: Callable[[int, str], AuditEvent]) -> AuditEvent:
        if not tenant_id:
            raise ValueError("Audit events in the database belong to a tenant. Pass tenant_id.")
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT set_config('evalry.tenant_id', %s, true)", (tenant_id,))
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (tenant_id,))
            last = conn.execute(
                "SELECT seq, hash FROM audit_events WHERE chain_id = %s ORDER BY seq DESC LIMIT 1",
                (tenant_id,),
            ).fetchone()
            event = make(0, GENESIS) if last is None else make(last[0] + 1, last[1])
            conn.execute(
                "INSERT INTO audit_events (chain_id, seq, ts, actor, action, target, project_id, hash, event) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, event.seq, event.ts, event.actor, event.action, event.target, event.project_id, event.hash,
                 Jsonb(event.model_dump(mode="json"))),
            )  # fmt: skip
            return event

    def events(self, tenant_id: str | None = None) -> list[AuditEvent]:
        if not tenant_id:
            raise ValueError("Audit events in the database belong to a tenant. Pass tenant_id.")
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT set_config('evalry.tenant_id', %s, true)", (tenant_id,))
            rows = conn.execute(
                "SELECT event FROM audit_events WHERE chain_id = %s ORDER BY seq", (tenant_id,)
            ).fetchall()
        return [AuditEvent.model_validate(r[0]) for r in rows]


class PostgresReplayCache:
    """One-time ids shared by every API instance, so a SAML response cannot be replayed once against each of them."""

    def __init__(self, backend: PostgresBackend) -> None:
        self._pool = backend._pool

    def claim(self, keys: dict[str, float], now: float) -> bool:
        """Claim every id, or none: False if any was already used (nothing is kept then, so a replay cannot burn a legitimate id).
        ``keys`` maps an id to the time (epoch seconds) after which it no longer needs remembering."""
        at, taken = datetime.fromtimestamp(now, UTC), True
        with self._pool.connection() as conn, conn.transaction() as tx:
            conn.execute("DELETE FROM saml_seen WHERE expires_at < %s", (at,))
            for key, until in keys.items():
                cur = conn.execute(
                    "INSERT INTO saml_seen (id, expires_at) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
                    (key, datetime.fromtimestamp(until, UTC)),
                )
                if cur.rowcount == 0:
                    taken = False
                    raise psycopg.Rollback(tx)  # undoes the ids claimed so far in this attempt
        return taken
