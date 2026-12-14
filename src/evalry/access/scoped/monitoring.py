"""Eval health and the production monitoring loop: signals, the monitor, and eval incidents."""

import uuid
from datetime import UTC, datetime, timedelta

from evalry.access.errors import Conflict, NotFound
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.evalops import health, monitoring
from evalry.storage.backend import awaits_reference_validation


class MonitoringMixin(ScopedBase):
    def eval_health(self, project_id: str, now: datetime | None = None) -> health.EvalHealth:
        """Derived from stored records, so any viewer may read it. Reads runs without fetching code blobs (digests suffice).

        shortcut: loads every run of the project; cap or pre-aggregate before a project has thousands.
        """
        self._resolve(project_id, Action.READ)
        t = self._p.tenant_id
        runs = [r for rid in self._b.list_runs(t, project_id) if (r := self._b.get_run(t, project_id, rid))]
        latest = max(runs, key=lambda r: r.started_at, default=None)
        suite = self._b.get_suite(t, project_id, latest.suite_version) if latest else None
        pairs = [
            (d, self._b.get_resolution(t, project_id, d.decision_id))
            for d in self._b.list_disputes(t, project_id)
        ]
        now = now or datetime.now(UTC)
        facts = self._dataset_facts(project_id)
        return health.compute(
            runs, {latest.suite_version: suite} if latest and suite else {}, self._b.list_calibrations(t, project_id),
            self._b.list_decisions(t, project_id), pairs, now, monitor=self.production_monitor(project_id, 30, now),
            open_incidents=len(self._open_incident_tasks(project_id)),
            baselines=self._b.list_baselines(t, project_id), datasets=facts,
            retirements={r.baseline_id: r for r in self._b.list_retirements(t, project_id)},
        )  # fmt: skip

    def _dataset_facts(self, project_id: str) -> list[health.DatasetFacts]:
        """One row per dataset version, from records only (no held-out item is read). Private like ``_open_incident_tasks``:
        it reads project data without a role check, so only ``eval_health`` calls it after resolving the role.

        shortcut: reads every version of the project; cap or pre-aggregate before a project has hundreds.
        """
        t = self._p.tenant_id
        facts: list[health.DatasetFacts] = []
        for dataset_id in self._b.list_datasets(t, project_id):
            for version in self._b.list_dataset_versions(t, project_id, dataset_id):
                record = self._b.get_dataset_record(t, project_id, dataset_id, version)
                events = self._b.list_dataset_events(t, project_id, dataset_id, version)
                if record is None or not events:
                    continue
                reports = self._b.list_check_reports(t, project_id, dataset_id, version)
                report = reports[-1] if reports else None
                state = events[-1].state
                facts.append(health.DatasetFacts(
                    dataset_id=dataset_id, version=version, state=state, since=events[-1].at,
                    waiting_validation=bool(report and state in ("draft", "review") and awaits_reference_validation(report)),
                    blockers=[b.split(" ", 1)[0] for b in report.blockers()] if report else [],
                    held_out_gradable=len(record.held_out_gradable),
                ))  # fmt: skip
        return facts

    # -- production monitoring loop ----------------------------------------------------------------------------------

    def ingest_signals(self, project_id: str, signals: list[monitoring.Signal]) -> dict[str, int]:
        """Masked production outcomes pushed by a producer holding the author role. Idempotent by signal id."""
        self._resolve(project_id, Action.SUBMIT)
        new = self._b.put_signals(self._p.tenant_id, project_id, signals)
        self._record(
            "production.signals_ingested", project_id, project_id, received=str(len(signals)), new=str(new)
        )
        return {"received": len(signals), "new": new}

    def _offline_scores(self, project_id: str) -> tuple[str | None, dict[str, float]]:
        t = self._p.tenant_id
        runs = [r for rid in self._b.list_runs(t, project_id) if (r := self._b.get_run(t, project_id, rid))]
        latest = max(runs, key=lambda r: r.started_at, default=None)
        if latest is None:
            return None, {}
        by_task: dict[str, list[float]] = {}
        for s in latest.results:
            by_task.setdefault(s.task_id, []).append(s.composite)
        return latest.run_id, {k: sum(v) / len(v) for k, v in by_task.items()}

    def _open_incident_tasks(self, project_id: str) -> set[str]:
        """Private on purpose: it reads project data without a role check, so only operations that resolved the role call it."""
        t = self._p.tenant_id
        closed = {c.incident_id for c in self._b.list_closures(t, project_id)}
        return {i.task_id for i in self._b.list_incidents(t, project_id) if i.incident_id not in closed}

    def production_monitor(
        self, project_id: str, days: int = 30, now: datetime | None = None
    ) -> monitoring.MonitorReport:
        self._resolve(project_id, Action.READ)
        now = now or datetime.now(UTC)
        run_id, offline = self._offline_scores(project_id)
        signals = self._b.list_signals(self._p.tenant_id, project_id, now - timedelta(days=days))
        return monitoring.compare(
            offline, signals, run_id=run_id, window_days=days, open_incident_tasks=self._open_incident_tasks(project_id), now=now
        )  # fmt: skip

    def open_incident(self, project_id: str, task_id: str, kind: str, note: str) -> monitoring.Incident:
        """Approver or higher records an eval incident, typically from a monitor finding. One open incident per task."""
        self._resolve(project_id, Action.APPROVE)
        if task_id in self._open_incident_tasks(project_id):
            raise Conflict(f"Task {task_id!r} already has an open incident. Close it before opening another.")
        incident = monitoring.Incident(
            incident_id=uuid.uuid4().hex, task_id=task_id, kind=kind,  # type: ignore[arg-type]
            note=note, opened_by=self._p.subject, created_at=datetime.now(UTC),
        )  # fmt: skip
        self._b.put_incident(self._p.tenant_id, project_id, incident)
        self._record("incident.opened", project_id, incident.incident_id, task_id=task_id, kind=kind)
        return incident

    def list_incidents(self, project_id: str) -> list[tuple[monitoring.Incident, monitoring.Closure | None]]:
        self._resolve(project_id, Action.READ)
        t = self._p.tenant_id
        closed = {c.incident_id: c for c in self._b.list_closures(t, project_id)}
        return [(i, closed.get(i.incident_id)) for i in self._b.list_incidents(t, project_id)]

    def close_incident(
        self, project_id: str, incident_id: str, body: monitoring.ClosureIn
    ) -> monitoring.Closure:
        """Close by adding tasks that reproduce the failure (they must exist in the named suite), or by saying why it is not
        an eval problem. Approver or higher."""
        self._resolve(project_id, Action.APPROVE)
        t = self._p.tenant_id
        if not any(i.incident_id == incident_id for i in self._b.list_incidents(t, project_id)):
            raise NotFound(f"Incident {incident_id!r} was not found in project {project_id!r}.")
        if body.outcome == "tasks_added":
            if not body.suite_version or not body.added_task_ids:
                raise ValueError(
                    "tasks_added needs suite_version and the added_task_ids that reproduce the failure."
                )
            suite = self._b.get_suite(t, project_id, body.suite_version)
            if suite is None:
                raise ValueError(
                    f"Suite {body.suite_version!r} does not exist in this project. Create it first."
                )
            if missing := sorted(set(body.added_task_ids) - {x.id for x in suite}):
                raise ValueError(f"Tasks {missing} are not in suite {body.suite_version!r}.")
        elif body.suite_version or body.added_task_ids:
            raise ValueError("not_an_eval_problem cannot carry added tasks.")
        closure = monitoring.Closure(
            incident_id=incident_id, outcome=body.outcome, rationale=body.rationale, suite_version=body.suite_version,
            added_task_ids=body.added_task_ids, closed_by=self._p.subject, created_at=datetime.now(UTC),
        )  # fmt: skip
        if not self._b.put_closure(t, project_id, closure):
            raise Conflict(f"Incident {incident_id!r} is already closed; closures are immutable.")
        self._record(
            "incident.closed",
            project_id,
            incident_id,
            outcome=body.outcome,
            added=str(len(body.added_task_ids)),
        )
        return closure
