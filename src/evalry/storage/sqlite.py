"""SQLite backend: one file, no server, so state survives a restart on a laptop or in a dev container.

Dev and local use only (``build_stores`` refuses it outside ``EVALRY_ENV=dev``). It has none of PostgreSQL's row-level
security, least-privilege roles or concurrent writers; tenant isolation here rests on every query filtering by tenant and
project, which the shared ``backend`` test fixture checks. Records are JSON rows in one table that triggers keep append-only,
so an immutable record cannot be rewritten even by a bug in this file.
"""

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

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
from evalry.storage.backend import PendingValidation, awaits_reference_validation, suite_hash

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (tenant_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS tenant_admins (tenant_id TEXT NOT NULL, subject TEXT NOT NULL, PRIMARY KEY (tenant_id, subject));
CREATE TABLE IF NOT EXISTS projects (tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, PRIMARY KEY (tenant_id, project_id));
CREATE TABLE IF NOT EXISTS members (
    tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, subject TEXT NOT NULL, role INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, project_id, subject));
CREATE TABLE IF NOT EXISTS records (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, kind TEXT NOT NULL, scope TEXT NOT NULL, ident TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, kind, scope, ident));
DROP TRIGGER IF EXISTS records_no_update;
-- shortcut: dev only. Dataset, held-out and suite rows may change once the project holds an erasure record (erase_dataset writes
-- it first, in the same transaction); PostgreSQL scopes this to the one version and its suites.
CREATE TRIGGER records_no_update BEFORE UPDATE ON records
    WHEN NOT (OLD.kind IN ('dataset', 'held_out', 'suite') AND EXISTS (
        SELECT 1 FROM records e
        WHERE e.kind = 'dataset_erasure' AND e.tenant_id = OLD.tenant_id AND e.project_id = OLD.project_id))
    BEGIN SELECT RAISE(ABORT, 'records are immutable'); END;
CREATE TRIGGER IF NOT EXISTS records_no_delete BEFORE DELETE ON records
    BEGIN SELECT RAISE(ABORT, 'records are immutable'); END;
"""


def _dump(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"))


def _load[M: BaseModel](cls: type[M], body: str) -> M:
    return cls.model_validate(json.loads(body))


class SQLiteBackend:
    def __init__(self, path: str | Path) -> None:
        self._lock = threading.RLock()
        # autocommit mode: ``_tx`` opens explicit transactions, so a multi-row write is all or nothing.
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _rows(self, sql: str, *args: Any) -> list[Any]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- generic record helpers: every one filters by tenant and project -------------------------------------------------

    @staticmethod
    def _add(c: sqlite3.Connection, t: str, p: str, kind: str, scope: str, ident: str, body: str) -> bool:
        return (
            c.execute(
                "INSERT OR IGNORE INTO records (tenant_id, project_id, kind, scope, ident, body) VALUES (?,?,?,?,?,?)",
                (t, p, kind, scope, ident, body),
            ).rowcount
            == 1
        )

    @staticmethod
    def _has(c: sqlite3.Connection, t: str, p: str, kind: str, scope: str, ident: str) -> bool:
        return (
            c.execute(
                "SELECT 1 FROM records WHERE tenant_id=? AND project_id=? AND kind=? AND scope=? AND ident=?",
                (t, p, kind, scope, ident),
            ).fetchone()
            is not None
        )

    def _body(self, t: str, p: str, kind: str, scope: str, ident: str) -> str | None:
        rows = self._rows(
            "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind=? AND scope=? AND ident=?",
            t, p, kind, scope, ident,
        )  # fmt: skip
        return rows[0][0] if rows else None

    def _bodies(self, t: str, p: str, kind: str, scope: str | None = None) -> list[str]:
        """Insertion order; ``scope=None`` means every scope of that kind."""
        if scope is None:
            rows = self._rows(
                "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind=? ORDER BY seq",
                t,
                p,
                kind,
            )
        else:
            rows = self._rows(
                "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind=? AND scope=? ORDER BY seq",
                t, p, kind, scope,
            )  # fmt: skip
        return [r[0] for r in rows]

    def _idents(self, t: str, p: str, kind: str, scope: str = "") -> list[str]:
        rows = self._rows(
            "SELECT ident FROM records WHERE tenant_id=? AND project_id=? AND kind=? AND scope=?",
            t,
            p,
            kind,
            scope,
        )
        return sorted(r[0] for r in rows)

    def _put(self, t: str, p: str, kind: str, ident: str, model: BaseModel, scope: str = "") -> bool:
        with self._tx() as c:
            return self._add(c, t, p, kind, scope, ident, _dump(model))

    def _get[M: BaseModel](
        self, cls: type[M], t: str, p: str, kind: str, ident: str, scope: str = ""
    ) -> M | None:
        body = self._body(t, p, kind, scope, ident)
        return None if body is None else _load(cls, body)

    def _list[M: BaseModel](
        self, cls: type[M], t: str, p: str, kind: str, scope: str | None = None
    ) -> list[M]:
        return [_load(cls, b) for b in self._bodies(t, p, kind, scope)]

    # -- tenants, projects, members -------------------------------------------------------------------------------------

    def create_tenant(self, tenant_id: str, admin_subject: str) -> bool:
        with self._tx() as c:
            if c.execute("INSERT OR IGNORE INTO tenants VALUES (?)", (tenant_id,)).rowcount != 1:
                return False
            c.execute("INSERT INTO tenant_admins VALUES (?, ?)", (tenant_id, admin_subject))
            return True

    def is_tenant_admin(self, tenant_id: str, subject: str) -> bool:
        return bool(
            self._rows("SELECT 1 FROM tenant_admins WHERE tenant_id=? AND subject=?", tenant_id, subject)
        )

    def project_exists(self, tenant_id: str, project_id: str) -> bool:
        return bool(
            self._rows("SELECT 1 FROM projects WHERE tenant_id=? AND project_id=?", tenant_id, project_id)
        )

    def create_project(self, tenant_id: str, project_id: str) -> bool:
        with self._tx() as c:
            return (
                c.execute("INSERT OR IGNORE INTO projects VALUES (?, ?)", (tenant_id, project_id)).rowcount
                == 1
            )

    def member_role(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        rows = self._rows(
            "SELECT role FROM members WHERE tenant_id=? AND project_id=? AND subject=?",
            tenant_id,
            project_id,
            subject,
        )
        return int(rows[0][0]) if rows else None

    def set_member(self, tenant_id: str, project_id: str, subject: str, role: int) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO members VALUES (?, ?, ?, ?)", (tenant_id, project_id, subject, role)
            )

    def remove_member(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        with self._tx() as c:
            row = c.execute(
                "SELECT role FROM members WHERE tenant_id=? AND project_id=? AND subject=?",
                (tenant_id, project_id, subject),
            ).fetchone()
            c.execute(
                "DELETE FROM members WHERE tenant_id=? AND project_id=? AND subject=?",
                (tenant_id, project_id, subject),
            )
        return None if row is None else int(row[0])

    # -- runs and gate decisions ----------------------------------------------------------------------------------------

    def put_run(self, tenant_id: str, project_id: str, record: RunRecord) -> bool:
        return self._put(tenant_id, project_id, "run", record.run_id, record)

    def get_run(self, tenant_id: str, project_id: str, run_id: str) -> RunRecord | None:
        return self._get(RunRecord, tenant_id, project_id, "run", run_id)

    def list_runs(self, tenant_id: str, project_id: str) -> list[str]:
        return self._idents(tenant_id, project_id, "run")

    def put_decision(self, tenant_id: str, project_id: str, decision: GateDecision) -> bool:
        return self._put(tenant_id, project_id, "decision", decision.decision_id, decision)

    def get_decision(self, tenant_id: str, project_id: str, decision_id: str) -> GateDecision | None:
        return self._get(GateDecision, tenant_id, project_id, "decision", decision_id)

    def list_decisions(self, tenant_id: str, project_id: str) -> list[GateDecision]:
        return sorted(self._list(GateDecision, tenant_id, project_id, "decision"), key=lambda d: d.decided_at)

    # -- suites ---------------------------------------------------------------------------------------------------------

    def put_suite(
        self,
        tenant_id: str,
        project_id: str,
        version: str,
        tasks: list[Task],
        created_by: str,
        source: SuiteSource | None = None,
    ) -> str | None:
        body = json.dumps([t.model_dump(mode="json") for t in tasks])
        with self._tx() as c:
            if not self._add(c, tenant_id, project_id, "suite", "", version, body):
                return None
            if source:
                self._add(c, tenant_id, project_id, "suite_source", "", version, _dump(source))
        return suite_hash(tasks)

    def get_suite(self, tenant_id: str, project_id: str, version: str) -> list[Task] | None:
        body = self._body(tenant_id, project_id, "suite", "", version)
        return None if body is None else [Task.model_validate(t) for t in json.loads(body)]

    def get_suite_source(self, tenant_id: str, project_id: str, version: str) -> SuiteSource | None:
        return self._get(SuiteSource, tenant_id, project_id, "suite_source", version)

    def list_suites(self, tenant_id: str, project_id: str) -> list[str]:
        return self._idents(tenant_id, project_id, "suite")

    # -- baselines, calibration -----------------------------------------------------------------------------------------

    def put_baseline(self, tenant_id: str, project_id: str, baseline: Baseline) -> bool:
        return self._put(tenant_id, project_id, "baseline", baseline.baseline_id, baseline)

    def get_baseline(self, tenant_id: str, project_id: str, baseline_id: str) -> Baseline | None:
        return self._get(Baseline, tenant_id, project_id, "baseline", baseline_id)

    def list_baselines(self, tenant_id: str, project_id: str) -> list[Baseline]:
        return sorted(self._list(Baseline, tenant_id, project_id, "baseline"), key=lambda b: b.baseline_id)

    def put_retirement(self, tenant_id: str, project_id: str, retirement: Retirement) -> bool:
        with self._tx() as c:
            if not self._has(c, tenant_id, project_id, "baseline", "", retirement.baseline_id):
                return False
            return self._add(
                c, tenant_id, project_id, "retirement", "", retirement.baseline_id, _dump(retirement)
            )

    def get_retirement(self, tenant_id: str, project_id: str, baseline_id: str) -> Retirement | None:
        return self._get(Retirement, tenant_id, project_id, "retirement", baseline_id)

    def list_retirements(self, tenant_id: str, project_id: str) -> list[Retirement]:
        return sorted(
            self._list(Retirement, tenant_id, project_id, "retirement"), key=lambda r: r.baseline_id
        )

    # Worker keys belong to the tenant, not a project, so they are stored with an empty project id.

    def list_tenants(self) -> list[str]:
        return sorted(r[0] for r in self._rows("SELECT tenant_id FROM tenants"))

    def list_projects(self, tenant_id: str) -> list[str]:
        return sorted(
            r[0] for r in self._rows("SELECT project_id FROM projects WHERE tenant_id=?", tenant_id)
        )

    def erase_dataset(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str, *, requested_by: str, requested_at: datetime,
        reason: str,
    ) -> tuple[DatasetErasure, bool] | None:  # fmt: skip
        t, p = tenant_id, project_id
        with self._tx() as c:  # the record and every erasure or none
            row = c.execute(
                "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind='dataset' AND scope=? AND ident=?",
                (t, p, dataset_id, version),
            ).fetchone()
            if row is None:
                return None
            record = _load(DatasetRecord, row[0])
            done = c.execute(
                "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind='dataset_erasure' AND scope=? AND ident=?",
                (t, p, dataset_id, version),
            ).fetchone()
            if done:
                return _load(DatasetErasure, done[0]), False
            held = c.execute(
                "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind='held_out' AND scope=? AND ident=?",
                (t, p, dataset_id, version),
            ).fetchone()
            suites = sorted(
                r[0] for r in c.execute(
                    "SELECT ident, body FROM records WHERE tenant_id=? AND project_id=? AND kind='suite_source'", (t, p)
                ).fetchall()
                if (src := _load(SuiteSource, r[1])).dataset_id == dataset_id and src.version == version
            )  # fmt: skip
            erasure = DatasetErasure(
                dataset_id=dataset_id, version=version, content_hash=record.content_hash, requested_by=requested_by,
                requested_at=requested_at, reason=reason, suites=suites,
                items=len(record.items) + (len(json.loads(held[0])) if held else 0),
            )  # fmt: skip
            self._add(c, t, p, "dataset_erasure", dataset_id, version, _dump(erasure))
            blank = _dump(
                record.model_copy(update={"items": [], "held_out_gradable": [], "held_out_tags": {}})
            )
            sql = "UPDATE records SET body=? WHERE tenant_id=? AND project_id=? AND kind=? AND scope=? AND ident=?"
            c.execute(sql, (blank, t, p, "dataset", dataset_id, version))
            c.execute(sql, ("[]", t, p, "held_out", dataset_id, version))
            for v in suites:
                c.execute(sql, ("[]", t, p, "suite", "", v))
            return erasure, True

    def get_dataset_erasure(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetErasure | None:
        return self._get(DatasetErasure, tenant_id, project_id, "dataset_erasure", version, scope=dataset_id)

    def put_deletion(self, tenant_id: str, project_id: str, deletion: ContentDeletion) -> bool:
        return self._put(tenant_id, project_id, "deletion", deletion.run_id, deletion)

    def list_deletions(self, tenant_id: str, project_id: str) -> list[ContentDeletion]:
        return sorted(self._list(ContentDeletion, tenant_id, project_id, "deletion"), key=lambda d: d.run_id)

    def put_quota(self, tenant_id: str, quota: TenantQuota) -> bool:
        return self._put(tenant_id, "", "quota", str(quota.version), quota)

    def list_quotas(self, tenant_id: str) -> list[TenantQuota]:
        return sorted(self._list(TenantQuota, tenant_id, "", "quota"), key=lambda q: q.version)

    def put_retention(self, tenant_id: str, project_id: str, setting: RetentionSetting) -> bool:
        return self._put(tenant_id, project_id, "retention", str(setting.version), setting)

    def list_retention(self, tenant_id: str, project_id: str) -> list[RetentionSetting]:
        return sorted(
            self._list(RetentionSetting, tenant_id, project_id, "retention"), key=lambda s: s.version
        )

    def put_worker_key(self, tenant_id: str, key: WorkerKey) -> bool:
        return self._put(tenant_id, "", "worker_key", key.worker_id, key)

    def list_worker_keys(self, tenant_id: str) -> list[WorkerKey]:
        return sorted(self._list(WorkerKey, tenant_id, "", "worker_key"), key=lambda k: k.worker_id)

    def put_worker_key_revocation(self, tenant_id: str, revocation: WorkerKeyRevocation) -> bool:
        with self._tx() as c:
            if not self._has(c, tenant_id, "", "worker_key", "", revocation.worker_id):
                return False
            return self._add(
                c, tenant_id, "", "worker_key_revocation", "", revocation.worker_id, _dump(revocation)
            )

    def list_worker_key_revocations(self, tenant_id: str) -> list[WorkerKeyRevocation]:
        return sorted(
            self._list(WorkerKeyRevocation, tenant_id, "", "worker_key_revocation"), key=lambda r: r.worker_id
        )

    def put_calibration(self, tenant_id: str, project_id: str, record: CalibrationRecord) -> bool:
        return self._put(tenant_id, project_id, "calibration", record.calibration_id, record)

    def list_calibrations(self, tenant_id: str, project_id: str) -> list[CalibrationRecord]:
        return self._list(CalibrationRecord, tenant_id, project_id, "calibration")

    # -- disputes -------------------------------------------------------------------------------------------------------

    def put_dispute(self, tenant_id: str, project_id: str, dispute: Dispute) -> bool:
        return self._put(tenant_id, project_id, "dispute", dispute.decision_id, dispute)

    def get_dispute(self, tenant_id: str, project_id: str, decision_id: str) -> Dispute | None:
        return self._get(Dispute, tenant_id, project_id, "dispute", decision_id)

    def list_disputes(self, tenant_id: str, project_id: str) -> list[Dispute]:
        return self._list(Dispute, tenant_id, project_id, "dispute")

    def put_resolution(self, tenant_id: str, project_id: str, resolution: Resolution) -> bool:
        return self._put(tenant_id, project_id, "resolution", resolution.decision_id, resolution)

    def get_resolution(self, tenant_id: str, project_id: str, decision_id: str) -> Resolution | None:
        return self._get(Resolution, tenant_id, project_id, "resolution", decision_id)

    # -- production monitoring ------------------------------------------------------------------------------------------

    def put_signals(self, tenant_id: str, project_id: str, signals: list[Signal]) -> int:
        with self._tx() as c:
            return sum(
                self._add(c, tenant_id, project_id, "signal", "", s.signal_id, _dump(s)) for s in signals
            )

    def list_signals(self, tenant_id: str, project_id: str, since: datetime) -> list[Signal]:
        return [s for s in self._list(Signal, tenant_id, project_id, "signal") if s.observed_at >= since]

    def put_incident(self, tenant_id: str, project_id: str, incident: Incident) -> bool:
        return self._put(tenant_id, project_id, "incident", incident.incident_id, incident)

    def list_incidents(self, tenant_id: str, project_id: str) -> list[Incident]:
        return sorted(self._list(Incident, tenant_id, project_id, "incident"), key=lambda i: i.created_at)

    def put_closure(self, tenant_id: str, project_id: str, closure: Closure) -> bool:
        return self._put(tenant_id, project_id, "closure", closure.incident_id, closure)

    def list_closures(self, tenant_id: str, project_id: str) -> list[Closure]:
        return self._list(Closure, tenant_id, project_id, "closure")

    # -- labeling -------------------------------------------------------------------------------------------------------

    def put_label_batch(self, tenant_id: str, project_id: str, batch: LabelBatch) -> bool:
        return self._put(tenant_id, project_id, "label_batch", batch.batch_id, batch)

    def get_label_batch(self, tenant_id: str, project_id: str, batch_id: str) -> LabelBatch | None:
        return self._get(LabelBatch, tenant_id, project_id, "label_batch", batch_id)

    def put_label(self, tenant_id: str, project_id: str, label: Label) -> bool:
        ident = json.dumps([label.item_id, label.reviewer, label.kind])
        return self._put(tenant_id, project_id, "label", ident, label, scope=label.batch_id)

    def list_labels(self, tenant_id: str, project_id: str, batch_id: str) -> list[Label]:
        return self._list(Label, tenant_id, project_id, "label", batch_id)

    # -- datasets -------------------------------------------------------------------------------------------------------

    @staticmethod
    def _history(dataset_id: str, version: str) -> str:
        return json.dumps([dataset_id, version])

    def put_dataset_version(
        self,
        tenant_id: str,
        project_id: str,
        record: DatasetRecord,
        held_out: list[DatasetItem],
        first_event: DatasetEvent,
        first_report: CheckReport,
    ) -> bool:
        t, p, d, v = tenant_id, project_id, record.dataset_id, record.version
        with self._tx() as c:  # all four rows or none
            if not self._add(c, t, p, "dataset", d, v, _dump(record)):
                return False
            held = json.dumps([i.model_dump(mode="json") for i in held_out])
            self._add(c, t, p, "held_out", d, v, held)
            self._add(c, t, p, "dataset_event", self._history(d, v), uuid.uuid4().hex, _dump(first_event))
            self._add(c, t, p, "check_report", self._history(d, v), uuid.uuid4().hex, _dump(first_report))
            return True

    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetRecord | None:
        return self._get(DatasetRecord, tenant_id, project_id, "dataset", version, scope=dataset_id)

    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetItem] | None:
        body = self._body(tenant_id, project_id, "held_out", dataset_id, version)
        return None if body is None else [DatasetItem.model_validate(i) for i in json.loads(body)]

    def list_datasets(self, tenant_id: str, project_id: str) -> list[str]:
        rows = self._rows(
            "SELECT DISTINCT scope FROM records WHERE tenant_id=? AND project_id=? AND kind='dataset'",
            tenant_id, project_id,
        )  # fmt: skip
        return sorted(r[0] for r in rows)

    def list_dataset_versions(self, tenant_id: str, project_id: str, dataset_id: str) -> list[str]:
        return self._idents(tenant_id, project_id, "dataset", dataset_id)

    def put_dataset_event(self, tenant_id: str, project_id: str, event: DatasetEvent) -> bool:
        return self._append(tenant_id, project_id, event.dataset_id, event.version, "dataset_event", event)

    def list_dataset_events(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetEvent]:
        return self._list(
            DatasetEvent, tenant_id, project_id, "dataset_event", self._history(dataset_id, version)
        )

    def put_check_report(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        return self._append(tenant_id, project_id, report.dataset_id, report.version, "check_report", report)

    def list_check_reports(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[CheckReport]:
        return self._list(
            CheckReport, tenant_id, project_id, "check_report", self._history(dataset_id, version)
        )

    def _append(self, t: str, p: str, dataset_id: str, version: str, kind: str, model: BaseModel) -> bool:
        """Append to a version's history; False if the version does not exist."""
        with self._tx() as c:
            if not self._has(c, t, p, "dataset", dataset_id, version):
                return False
            return self._add(
                c, t, p, kind, self._history(dataset_id, version), uuid.uuid4().hex, _dump(model)
            )

    def _latest_report(self, t: str, p: str, dataset_id: str, version: str) -> CheckReport | None:
        rows = self._rows(
            "SELECT body FROM records WHERE tenant_id=? AND project_id=? AND kind='check_report' AND scope=? "
            "ORDER BY seq DESC LIMIT 1",
            t, p, self._history(dataset_id, version),
        )  # fmt: skip
        return _load(CheckReport, rows[0][0]) if rows else None

    def list_pending_validations(self, limit: int) -> list[PendingValidation]:
        # shortcut: scans every dataset version in the file, fine for a dev database, not for a shared one.
        rows = self._rows(
            "SELECT tenant_id, project_id, scope, ident, body FROM records WHERE kind='dataset'"
        )
        waiting: list[tuple[datetime, PendingValidation]] = []
        for t, p, d, v, body in rows:
            latest = self._latest_report(t, p, d, v)
            if latest and awaits_reference_validation(latest):
                waiting.append((_load(DatasetRecord, body).created_at, PendingValidation(t, p, d, v)))
        return [w for _, w in sorted(waiting, key=lambda x: x[0])[:limit]]

    def complete_validation(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        t, p, d, v = tenant_id, project_id, report.dataset_id, report.version
        with self._tx() as c:  # the write lock means a second worker sees the first one's report
            latest = self._latest_report(t, p, d, v)
            if not (latest and awaits_reference_validation(latest)):
                return False
            return self._add(c, t, p, "check_report", self._history(d, v), uuid.uuid4().hex, _dump(report))
