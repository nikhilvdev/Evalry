"""Storage interface behind the access layer. Every method takes the tenant explicitly: there is no call that reads across
tenants, so a backend cannot be asked a cross-tenant question. Roles cross this boundary as small ints (viewer=1 ... admin=4).
"""

import hashlib
import json
import threading
from datetime import datetime
from typing import NamedTuple, Protocol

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


class PendingValidation(NamedTuple):
    """A dataset version that is waiting for the sandbox checks only a worker can run."""

    tenant_id: str
    project_id: str
    dataset_id: str
    version: str


def awaits_reference_validation(report: CheckReport) -> bool:
    """Does this report still owe the reference-validation result? (It says ``not_run``: no sandbox runner was available.)"""
    return any(r.check == "reference_validation" and r.status == "not_run" for r in report.results)


def suite_hash(tasks: list[Task]) -> str:
    """Hash of the exact suite content, in order. A gate can pin this instead of trusting a version label."""
    return hashlib.sha256(
        json.dumps([t.model_dump(mode="json") for t in tasks], sort_keys=True).encode()
    ).hexdigest()


class Backend(Protocol):
    def create_tenant(self, tenant_id: str, admin_subject: str) -> bool:
        """False if the tenant already exists."""
        ...

    def is_tenant_admin(self, tenant_id: str, subject: str) -> bool: ...
    def project_exists(self, tenant_id: str, project_id: str) -> bool: ...
    def create_project(self, tenant_id: str, project_id: str) -> bool:
        """False if it already exists."""
        ...

    def member_role(self, tenant_id: str, project_id: str, subject: str) -> int | None: ...
    def set_member(self, tenant_id: str, project_id: str, subject: str, role: int) -> None: ...
    def remove_member(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        """The role that was removed, or None if the subject was not a member."""
        ...

    def put_run(self, tenant_id: str, project_id: str, record: RunRecord) -> bool:
        """False if a run with this id already exists (runs are immutable)."""
        ...

    def get_run(self, tenant_id: str, project_id: str, run_id: str) -> RunRecord | None: ...
    def list_runs(self, tenant_id: str, project_id: str) -> list[str]: ...
    def put_decision(self, tenant_id: str, project_id: str, decision: GateDecision) -> bool: ...
    def put_suite(
        self,
        tenant_id: str,
        project_id: str,
        version: str,
        tasks: list[Task],
        created_by: str,
        source: SuiteSource | None = None,
    ) -> str | None:
        """Store an immutable suite version and return its content hash, or None if the version already exists.
        ``source`` is the approved dataset version the tasks were built from, if any."""
        ...

    def get_suite(self, tenant_id: str, project_id: str, version: str) -> list[Task] | None: ...
    def get_suite_source(self, tenant_id: str, project_id: str, version: str) -> SuiteSource | None: ...
    def list_suites(self, tenant_id: str, project_id: str) -> list[str]: ...
    def get_decision(self, tenant_id: str, project_id: str, decision_id: str) -> GateDecision | None: ...
    def list_decisions(self, tenant_id: str, project_id: str) -> list[GateDecision]:
        """Oldest first."""
        ...

    def put_baseline(self, tenant_id: str, project_id: str, baseline: Baseline) -> bool:
        """False if a baseline with this id already exists (baselines are immutable)."""
        ...

    def get_baseline(self, tenant_id: str, project_id: str, baseline_id: str) -> Baseline | None: ...
    def list_baselines(self, tenant_id: str, project_id: str) -> list[Baseline]: ...
    def put_retirement(self, tenant_id: str, project_id: str, retirement: Retirement) -> bool:
        """False if this baseline is already retired (a retirement is immutable and happens once)."""
        ...

    def get_retirement(self, tenant_id: str, project_id: str, baseline_id: str) -> Retirement | None: ...
    def list_retirements(self, tenant_id: str, project_id: str) -> list[Retirement]: ...
    def put_worker_key(self, tenant_id: str, key: WorkerKey) -> bool:
        """False if the tenant already has a key under this worker id (keys are immutable; a worker id is never reused)."""
        ...

    def list_worker_keys(self, tenant_id: str) -> list[WorkerKey]:
        """Every key the tenant ever registered, revoked or not, ordered by worker id."""
        ...

    def put_worker_key_revocation(self, tenant_id: str, revocation: WorkerKeyRevocation) -> bool:
        """False if the key is already revoked or the tenant has no such key (a revocation happens once and has no undo)."""
        ...

    def list_worker_key_revocations(self, tenant_id: str) -> list[WorkerKeyRevocation]: ...
    def list_tenants(self) -> list[str]:
        """Every tenant id (operator action: scheduled jobs that visit each tenant)."""
        ...

    def list_projects(self, tenant_id: str) -> list[str]: ...
    def erase_dataset(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str, *, requested_by: str, requested_at: datetime,
        reason: str,
    ) -> tuple[DatasetErasure, bool] | None:  # fmt: skip
        """Erase a version's items and held-out items and the task content of every suite built from it, in one step, keeping
        ids and hashes, and record why. Returns the record and whether it is new (asking again returns the first); None if the
        version does not exist."""
        ...

    def get_dataset_erasure(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetErasure | None: ...

    def put_deletion(self, tenant_id: str, project_id: str, deletion: ContentDeletion) -> bool:
        """False if this run's content was already deleted (the first record stands)."""
        ...

    def list_deletions(self, tenant_id: str, project_id: str) -> list[ContentDeletion]: ...
    def put_quota(self, tenant_id: str, quota: TenantQuota) -> bool:
        """False if this version already exists (a concurrent change won; the caller re-reads and retries)."""
        ...

    def list_quotas(self, tenant_id: str) -> list[TenantQuota]:
        """Every quota ever set for the tenant, by version."""
        ...

    def put_retention(self, tenant_id: str, project_id: str, setting: RetentionSetting) -> bool:
        """False if this version already exists (a concurrent change won; the caller re-reads and retries)."""
        ...

    def list_retention(self, tenant_id: str, project_id: str) -> list[RetentionSetting]:
        """Every setting ever made, by version."""
        ...

    def put_calibration(self, tenant_id: str, project_id: str, record: CalibrationRecord) -> bool:
        """False if a record with this id already exists (calibrations are immutable)."""
        ...

    def list_calibrations(self, tenant_id: str, project_id: str) -> list[CalibrationRecord]:
        """Oldest first."""
        ...

    def put_dispute(self, tenant_id: str, project_id: str, dispute: Dispute) -> bool:
        """False if this decision already has a dispute."""
        ...

    def get_dispute(self, tenant_id: str, project_id: str, decision_id: str) -> Dispute | None: ...
    def list_disputes(self, tenant_id: str, project_id: str) -> list[Dispute]: ...
    def put_resolution(self, tenant_id: str, project_id: str, resolution: Resolution) -> bool:
        """False if the dispute is already resolved."""
        ...

    def get_resolution(self, tenant_id: str, project_id: str, decision_id: str) -> Resolution | None: ...
    def put_signals(self, tenant_id: str, project_id: str, signals: list[Signal]) -> int:
        """Insert new signals (existing ids are skipped); returns how many were new."""
        ...

    def list_signals(self, tenant_id: str, project_id: str, since: datetime) -> list[Signal]: ...
    def put_incident(self, tenant_id: str, project_id: str, incident: Incident) -> bool: ...
    def list_incidents(self, tenant_id: str, project_id: str) -> list[Incident]: ...
    def put_closure(self, tenant_id: str, project_id: str, closure: Closure) -> bool:
        """False if the incident is already closed."""
        ...

    def list_closures(self, tenant_id: str, project_id: str) -> list[Closure]: ...
    def put_label_batch(self, tenant_id: str, project_id: str, batch: LabelBatch) -> bool: ...
    def get_label_batch(self, tenant_id: str, project_id: str, batch_id: str) -> LabelBatch | None: ...
    def put_label(self, tenant_id: str, project_id: str, label: Label) -> bool:
        """False if this reviewer already recorded this kind of label for the item."""
        ...

    def list_labels(self, tenant_id: str, project_id: str, batch_id: str) -> list[Label]:
        """Oldest first."""
        ...

    def put_dataset_version(
        self,
        tenant_id: str,
        project_id: str,
        record: DatasetRecord,
        held_out: list[DatasetItem],
        first_event: DatasetEvent,
        first_report: CheckReport,
    ) -> bool:
        """Store an immutable version, its held-out items, its first lifecycle event and its first check report together.
        False if the version already exists."""
        ...

    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetRecord | None:
        """Never includes held-out items."""
        ...

    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetItem] | None:
        """Runner side only: the Postgres API role is not allowed to read these."""
        ...

    def list_datasets(self, tenant_id: str, project_id: str) -> list[str]: ...
    def list_dataset_versions(self, tenant_id: str, project_id: str, dataset_id: str) -> list[str]: ...
    def put_dataset_event(self, tenant_id: str, project_id: str, event: DatasetEvent) -> bool:
        """False if the version does not exist."""
        ...

    def list_dataset_events(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetEvent]:
        """Oldest first."""
        ...

    def put_check_report(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        """Append a later run of the checks (the latest report governs approval). False if the version does not exist."""
        ...

    def list_check_reports(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[CheckReport]:
        """Oldest first."""
        ...

    def list_pending_validations(self, limit: int) -> list["PendingValidation"]:
        """Worker side: versions whose latest report says reference validation did not run, oldest first. A scoped worker sees
        only the tenants it serves; the API role sees none."""
        ...

    def complete_validation(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        """Append ``report`` only if the version is still waiting for reference validation. False when another worker filed
        first (or the version is not waiting), so two workers never record two verdicts."""
        ...


class MemoryBackend:
    """For tests, local development and fake-provider environments. State is lost on restart."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tenants: dict[str, set[str]] = {}
        self._projects: set[tuple[str, str]] = set()
        self._members: dict[tuple[str, str], dict[str, int]] = {}
        self._runs: dict[tuple[str, str, str], RunRecord] = {}
        self._decisions: dict[tuple[str, str, str], GateDecision] = {}
        self._suites: dict[tuple[str, str, str], list[Task]] = {}
        self._suite_sources: dict[tuple[str, str, str], SuiteSource] = {}
        self._calibrations: dict[tuple[str, str], list[CalibrationRecord]] = {}
        self._baselines: dict[tuple[str, str], dict[str, Baseline]] = {}
        self._retirements: dict[tuple[str, str], dict[str, Retirement]] = {}
        self._erasures: dict[tuple[str, str, str, str], DatasetErasure] = {}
        self._deletions: dict[tuple[str, str], dict[str, ContentDeletion]] = {}
        self._quotas: dict[str, dict[int, TenantQuota]] = {}
        self._retention: dict[tuple[str, str], dict[int, RetentionSetting]] = {}
        self._worker_keys: dict[str, dict[str, WorkerKey]] = {}
        self._worker_key_revocations: dict[str, dict[str, WorkerKeyRevocation]] = {}
        self._signals: dict[tuple[str, str, str], Signal] = {}
        self._incidents: dict[tuple[str, str, str], Incident] = {}
        self._closures: dict[tuple[str, str, str], Closure] = {}
        self._disputes: dict[tuple[str, str, str], Dispute] = {}
        self._resolutions: dict[tuple[str, str, str], Resolution] = {}
        self._batches: dict[tuple[str, str, str], LabelBatch] = {}
        self._labels: dict[tuple[str, str, str], list[Label]] = {}
        self._datasets: dict[tuple[str, str, str, str], DatasetRecord] = {}
        self._held_out: dict[tuple[str, str, str, str], list[DatasetItem]] = {}
        self._dataset_events: dict[tuple[str, str, str, str], list[DatasetEvent]] = {}
        self._check_reports: dict[tuple[str, str, str, str], list[CheckReport]] = {}

    def create_tenant(self, tenant_id: str, admin_subject: str) -> bool:
        with self._lock:
            if tenant_id in self._tenants:
                return False
            self._tenants[tenant_id] = {admin_subject}
            return True

    def is_tenant_admin(self, tenant_id: str, subject: str) -> bool:
        with self._lock:
            return subject in self._tenants.get(tenant_id, ())

    def project_exists(self, tenant_id: str, project_id: str) -> bool:
        with self._lock:
            return (tenant_id, project_id) in self._projects

    def create_project(self, tenant_id: str, project_id: str) -> bool:
        with self._lock:
            if (tenant_id, project_id) in self._projects:
                return False
            self._projects.add((tenant_id, project_id))
            self._members[(tenant_id, project_id)] = {}
            return True

    def member_role(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        with self._lock:
            return self._members.get((tenant_id, project_id), {}).get(subject)

    def set_member(self, tenant_id: str, project_id: str, subject: str, role: int) -> None:
        with self._lock:
            self._members[(tenant_id, project_id)][subject] = role

    def remove_member(self, tenant_id: str, project_id: str, subject: str) -> int | None:
        with self._lock:
            return self._members[(tenant_id, project_id)].pop(subject, None)

    def put_run(self, tenant_id: str, project_id: str, record: RunRecord) -> bool:
        with self._lock:
            key = (tenant_id, project_id, record.run_id)
            if key in self._runs:
                return False
            self._runs[key] = record
            return True

    def get_run(self, tenant_id: str, project_id: str, run_id: str) -> RunRecord | None:
        with self._lock:
            return self._runs.get((tenant_id, project_id, run_id))

    def list_runs(self, tenant_id: str, project_id: str) -> list[str]:
        with self._lock:
            return sorted(r for (t, p, r) in self._runs if t == tenant_id and p == project_id)

    def put_decision(self, tenant_id: str, project_id: str, decision: GateDecision) -> bool:
        with self._lock:
            key = (tenant_id, project_id, decision.decision_id)
            if key in self._decisions:
                return False
            self._decisions[key] = decision
            return True

    def get_decision(self, tenant_id: str, project_id: str, decision_id: str) -> GateDecision | None:
        with self._lock:
            return self._decisions.get((tenant_id, project_id, decision_id))

    def put_suite(
        self,
        tenant_id: str,
        project_id: str,
        version: str,
        tasks: list[Task],
        created_by: str,
        source: SuiteSource | None = None,
    ) -> str | None:
        with self._lock:
            key = (tenant_id, project_id, version)
            if key in self._suites:
                return None
            self._suites[key] = list(tasks)
            if source:
                self._suite_sources[key] = source
            return suite_hash(tasks)

    def get_suite_source(self, tenant_id: str, project_id: str, version: str) -> SuiteSource | None:
        with self._lock:
            return self._suite_sources.get((tenant_id, project_id, version))

    def get_suite(self, tenant_id: str, project_id: str, version: str) -> list[Task] | None:
        with self._lock:
            found = self._suites.get((tenant_id, project_id, version))
            return None if found is None else list(found)

    def list_suites(self, tenant_id: str, project_id: str) -> list[str]:
        with self._lock:
            return sorted(v for (t, p, v) in self._suites if t == tenant_id and p == project_id)

    def put_baseline(self, tenant_id: str, project_id: str, baseline: Baseline) -> bool:
        with self._lock:
            found = self._baselines.setdefault((tenant_id, project_id), {})
            if baseline.baseline_id in found:
                return False
            found[baseline.baseline_id] = baseline
            return True

    def get_baseline(self, tenant_id: str, project_id: str, baseline_id: str) -> Baseline | None:
        with self._lock:
            return self._baselines.get((tenant_id, project_id), {}).get(baseline_id)

    def list_baselines(self, tenant_id: str, project_id: str) -> list[Baseline]:
        with self._lock:
            return sorted(
                self._baselines.get((tenant_id, project_id), {}).values(), key=lambda x: x.baseline_id
            )

    def put_retirement(self, tenant_id: str, project_id: str, retirement: Retirement) -> bool:
        with self._lock:
            found = self._retirements.setdefault((tenant_id, project_id), {})
            if retirement.baseline_id in found or retirement.baseline_id not in self._baselines.get(
                (tenant_id, project_id), {}
            ):
                return False
            found[retirement.baseline_id] = retirement
            return True

    def get_retirement(self, tenant_id: str, project_id: str, baseline_id: str) -> Retirement | None:
        with self._lock:
            return self._retirements.get((tenant_id, project_id), {}).get(baseline_id)

    def list_retirements(self, tenant_id: str, project_id: str) -> list[Retirement]:
        with self._lock:
            return sorted(
                self._retirements.get((tenant_id, project_id), {}).values(), key=lambda r: r.baseline_id
            )

    def list_tenants(self) -> list[str]:
        with self._lock:
            return sorted(self._tenants)

    def list_projects(self, tenant_id: str) -> list[str]:
        with self._lock:
            return sorted(p for t, p in self._projects if t == tenant_id)

    def erase_dataset(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str, *, requested_by: str, requested_at: datetime,
        reason: str,
    ) -> tuple[DatasetErasure, bool] | None:  # fmt: skip
        with self._lock:
            key = (tenant_id, project_id, dataset_id, version)
            record = self._datasets.get(key)
            if record is None:
                return None
            if key in self._erasures:
                return self._erasures[key], False
            suites = sorted(
                v for (t, p, v), src in self._suite_sources.items()
                if (t, p) == (tenant_id, project_id) and (src.dataset_id, src.version) == (dataset_id, version)
            )  # fmt: skip
            erasure = DatasetErasure(
                dataset_id=dataset_id, version=version, content_hash=record.content_hash, requested_by=requested_by,
                requested_at=requested_at, reason=reason, suites=suites,
                items=len(record.items) + len(self._held_out.get(key, [])),
            )  # fmt: skip
            self._erasures[key] = erasure
            self._datasets[key] = record.model_copy(
                update={"items": [], "held_out_gradable": [], "held_out_tags": {}}
            )
            self._held_out[key] = []
            for v in suites:
                self._suites[(tenant_id, project_id, v)] = []
            return erasure, True

    def get_dataset_erasure(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetErasure | None:
        with self._lock:
            return self._erasures.get((tenant_id, project_id, dataset_id, version))

    def put_deletion(self, tenant_id: str, project_id: str, deletion: ContentDeletion) -> bool:
        with self._lock:
            found = self._deletions.setdefault((tenant_id, project_id), {})
            if deletion.run_id in found:
                return False
            found[deletion.run_id] = deletion
            return True

    def list_deletions(self, tenant_id: str, project_id: str) -> list[ContentDeletion]:
        with self._lock:
            return sorted(self._deletions.get((tenant_id, project_id), {}).values(), key=lambda d: d.run_id)

    def put_quota(self, tenant_id: str, quota: TenantQuota) -> bool:
        with self._lock:
            found = self._quotas.setdefault(tenant_id, {})
            if quota.version in found:
                return False
            found[quota.version] = quota
            return True

    def list_quotas(self, tenant_id: str) -> list[TenantQuota]:
        with self._lock:
            return sorted(self._quotas.get(tenant_id, {}).values(), key=lambda q: q.version)

    def put_retention(self, tenant_id: str, project_id: str, setting: RetentionSetting) -> bool:
        with self._lock:
            found = self._retention.setdefault((tenant_id, project_id), {})
            if setting.version in found:
                return False
            found[setting.version] = setting
            return True

    def list_retention(self, tenant_id: str, project_id: str) -> list[RetentionSetting]:
        with self._lock:
            return sorted(self._retention.get((tenant_id, project_id), {}).values(), key=lambda s: s.version)

    def put_worker_key(self, tenant_id: str, key: WorkerKey) -> bool:
        with self._lock:
            found = self._worker_keys.setdefault(tenant_id, {})
            if key.worker_id in found:
                return False
            found[key.worker_id] = key
            return True

    def list_worker_keys(self, tenant_id: str) -> list[WorkerKey]:
        with self._lock:
            return sorted(self._worker_keys.get(tenant_id, {}).values(), key=lambda k: k.worker_id)

    def put_worker_key_revocation(self, tenant_id: str, revocation: WorkerKeyRevocation) -> bool:
        with self._lock:
            found = self._worker_key_revocations.setdefault(tenant_id, {})
            if revocation.worker_id in found or revocation.worker_id not in self._worker_keys.get(
                tenant_id, {}
            ):
                return False
            found[revocation.worker_id] = revocation
            return True

    def list_worker_key_revocations(self, tenant_id: str) -> list[WorkerKeyRevocation]:
        with self._lock:
            return sorted(self._worker_key_revocations.get(tenant_id, {}).values(), key=lambda r: r.worker_id)

    def put_calibration(self, tenant_id: str, project_id: str, record: CalibrationRecord) -> bool:
        with self._lock:
            records = self._calibrations.setdefault((tenant_id, project_id), [])
            if any(r.calibration_id == record.calibration_id for r in records):
                return False
            records.append(record)
            return True

    def list_calibrations(self, tenant_id: str, project_id: str) -> list[CalibrationRecord]:
        with self._lock:
            return list(self._calibrations.get((tenant_id, project_id), []))

    def put_label_batch(self, tenant_id: str, project_id: str, batch: LabelBatch) -> bool:
        with self._lock:
            key = (tenant_id, project_id, batch.batch_id)
            if key in self._batches:
                return False
            self._batches[key] = batch
            return True

    def get_label_batch(self, tenant_id: str, project_id: str, batch_id: str) -> LabelBatch | None:
        with self._lock:
            return self._batches.get((tenant_id, project_id, batch_id))

    def put_label(self, tenant_id: str, project_id: str, label: Label) -> bool:
        with self._lock:
            labels = self._labels.setdefault((tenant_id, project_id, label.batch_id), [])
            if any(
                (x.item_id, x.reviewer, x.kind) == (label.item_id, label.reviewer, label.kind) for x in labels
            ):
                return False
            labels.append(label)
            return True

    def list_labels(self, tenant_id: str, project_id: str, batch_id: str) -> list[Label]:
        with self._lock:
            return list(self._labels.get((tenant_id, project_id, batch_id), []))

    def put_dataset_version(
        self,
        tenant_id: str,
        project_id: str,
        record: DatasetRecord,
        held_out: list[DatasetItem],
        first_event: DatasetEvent,
        first_report: CheckReport,
    ) -> bool:
        with self._lock:
            key = (tenant_id, project_id, record.dataset_id, record.version)
            if key in self._datasets:
                return False
            self._datasets[key] = record
            self._held_out[key] = list(held_out)
            self._dataset_events[key] = [first_event]
            self._check_reports[key] = [first_report]
            return True

    def get_dataset_record(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> DatasetRecord | None:
        with self._lock:
            return self._datasets.get((tenant_id, project_id, dataset_id, version))

    def get_held_out_items(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetItem] | None:
        with self._lock:
            found = self._held_out.get((tenant_id, project_id, dataset_id, version))
            return None if found is None else list(found)

    def list_datasets(self, tenant_id: str, project_id: str) -> list[str]:
        with self._lock:
            return sorted({d for (t, p, d, _) in self._datasets if (t, p) == (tenant_id, project_id)})

    def list_dataset_versions(self, tenant_id: str, project_id: str, dataset_id: str) -> list[str]:
        with self._lock:
            return sorted(
                v for (t, p, d, v) in self._datasets if (t, p, d) == (tenant_id, project_id, dataset_id)
            )

    def put_dataset_event(self, tenant_id: str, project_id: str, event: DatasetEvent) -> bool:
        with self._lock:
            events = self._dataset_events.get((tenant_id, project_id, event.dataset_id, event.version))
            if events is None:
                return False
            events.append(event)
            return True

    def list_dataset_events(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[DatasetEvent]:
        with self._lock:
            return list(self._dataset_events.get((tenant_id, project_id, dataset_id, version), []))

    def put_check_report(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        with self._lock:
            reports = self._check_reports.get((tenant_id, project_id, report.dataset_id, report.version))
            if reports is None:
                return False
            reports.append(report)
            return True

    def list_check_reports(
        self, tenant_id: str, project_id: str, dataset_id: str, version: str
    ) -> list[CheckReport]:
        with self._lock:
            return list(self._check_reports.get((tenant_id, project_id, dataset_id, version), []))

    def _waiting(self, key: tuple[str, str, str, str]) -> bool:
        reports = self._check_reports.get(key)
        return bool(reports and awaits_reference_validation(reports[-1]))

    def list_pending_validations(self, limit: int) -> list["PendingValidation"]:
        with self._lock:
            waiting = [k for k in self._datasets if self._waiting(k)]
            waiting.sort(key=lambda k: self._datasets[k].created_at)
            return [PendingValidation(*k) for k in waiting[:limit]]

    def complete_validation(self, tenant_id: str, project_id: str, report: CheckReport) -> bool:
        with self._lock:
            key = (tenant_id, project_id, report.dataset_id, report.version)
            if not self._waiting(key):
                return False
            self._check_reports[key].append(report)
            return True

    def list_decisions(self, tenant_id: str, project_id: str) -> list[GateDecision]:
        with self._lock:
            found = [d for (t, p, _), d in self._decisions.items() if (t, p) == (tenant_id, project_id)]
        return sorted(found, key=lambda d: d.decided_at)

    def put_dispute(self, tenant_id: str, project_id: str, dispute: Dispute) -> bool:
        with self._lock:
            key = (tenant_id, project_id, dispute.decision_id)
            if key in self._disputes:
                return False
            self._disputes[key] = dispute
            return True

    def get_dispute(self, tenant_id: str, project_id: str, decision_id: str) -> Dispute | None:
        with self._lock:
            return self._disputes.get((tenant_id, project_id, decision_id))

    def list_disputes(self, tenant_id: str, project_id: str) -> list[Dispute]:
        with self._lock:
            return [d for (t, p, _), d in self._disputes.items() if (t, p) == (tenant_id, project_id)]

    def put_resolution(self, tenant_id: str, project_id: str, resolution: Resolution) -> bool:
        with self._lock:
            key = (tenant_id, project_id, resolution.decision_id)
            if key in self._resolutions:
                return False
            self._resolutions[key] = resolution
            return True

    def get_resolution(self, tenant_id: str, project_id: str, decision_id: str) -> Resolution | None:
        with self._lock:
            return self._resolutions.get((tenant_id, project_id, decision_id))

    def put_signals(self, tenant_id: str, project_id: str, signals: list[Signal]) -> int:
        with self._lock:
            new = 0
            for s in signals:
                key = (tenant_id, project_id, s.signal_id)
                if key not in self._signals:
                    self._signals[key] = s
                    new += 1
            return new

    def list_signals(self, tenant_id: str, project_id: str, since: datetime) -> list[Signal]:
        with self._lock:
            return [
                s
                for (t, p, _), s in self._signals.items()
                if (t, p) == (tenant_id, project_id) and s.observed_at >= since
            ]

    def put_incident(self, tenant_id: str, project_id: str, incident: Incident) -> bool:
        with self._lock:
            key = (tenant_id, project_id, incident.incident_id)
            if key in self._incidents:
                return False
            self._incidents[key] = incident
            return True

    def list_incidents(self, tenant_id: str, project_id: str) -> list[Incident]:
        with self._lock:
            found = [i for (t, p, _), i in self._incidents.items() if (t, p) == (tenant_id, project_id)]
        return sorted(found, key=lambda i: i.created_at)

    def put_closure(self, tenant_id: str, project_id: str, closure: Closure) -> bool:
        with self._lock:
            key = (tenant_id, project_id, closure.incident_id)
            if key in self._closures:
                return False
            self._closures[key] = closure
            return True

    def list_closures(self, tenant_id: str, project_id: str) -> list[Closure]:
        with self._lock:
            return [c for (t, p, _), c in self._closures.items() if (t, p) == (tenant_id, project_id)]
