"""Baselines: runs approved as the comparison point of regression gates (plan §6)."""

from datetime import UTC, datetime

from evalry.access.errors import Conflict, NotFound
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.gates.baseline import Baseline, Retirement
from evalry.gates.hard import Environment


class BaselinesMixin(ScopedBase):
    def put_baseline(
        self,
        project_id: str,
        baseline_id: str,
        run_id: str,
        *,
        environment: Environment,
        note: str = "",
        now: datetime | None = None,
    ) -> tuple[Baseline, bool]:
        """Approve a stored run as a baseline (approver or higher). Returns the baseline and whether it is new.

        Only a run the platform assembled from its own workers' results qualifies: an uploaded run is history and can never
        be a baseline (plan §18), and a baseline must have been graded with ``rpc`` isolation. The same request again is a
        safe retry; a different run, environment or note under the same id is a conflict, since a baseline never changes.
        """
        self._resolve(project_id, Action.APPROVE)
        run = self._b.get_run(self._p.tenant_id, project_id, run_id)
        if run is None:
            raise NotFound(f"Run {run_id!r} was not found in project {project_id!r}.")
        if not run.platform_graded:
            raise Conflict(
                f"Run {run_id!r} was not graded by the platform, so it cannot be a baseline: uploaded runs are history only. "
                "Request a run (POST .../run-requests) and approve that one."
            )
        weak = sorted({r.isolation or "unrecorded" for r in run.results} - {"rpc"})
        if weak or not run.results:
            raise Conflict(
                f"Run {run_id!r} cannot be a baseline: baselines need results graded with isolation 'rpc' "
                f"(found {weak or 'no results'})."
            )
        baseline = Baseline(
            baseline_id=baseline_id, run_id=run_id, suite_version=run.suite_version, dataset=run.dataset,
            environment=environment, approved_by=self._p.subject, approved_at=now or datetime.now(UTC), note=note,
        )  # fmt: skip
        if self._b.put_baseline(self._p.tenant_id, project_id, baseline):
            self._record(
                "baseline.approved", project_id, baseline_id, run_id=run_id, suite_version=run.suite_version,
                environment=environment,
            )  # fmt: skip
            return baseline, True
        existing = self._b.get_baseline(self._p.tenant_id, project_id, baseline_id)
        if existing and (existing.run_id, existing.environment, existing.note) == (run_id, environment, note):
            return existing, False
        raise Conflict(
            f"Baseline {baseline_id!r} already exists for a different run, environment or note; baselines are immutable. "
            "Use a new baseline id."
        )

    def get_baseline(self, project_id: str, baseline_id: str) -> Baseline:
        self._resolve(project_id, Action.READ)
        found = self._b.get_baseline(self._p.tenant_id, project_id, baseline_id)
        if found is None:
            raise NotFound(f"Baseline {baseline_id!r} was not found in project {project_id!r}.")
        return found

    def list_baselines(self, project_id: str) -> list[Baseline]:
        self._resolve(project_id, Action.READ)
        return self._b.list_baselines(self._p.tenant_id, project_id)

    def retire_baseline(
        self, project_id: str, baseline_id: str, reason: str, *, now: datetime | None = None
    ) -> tuple[Retirement, bool]:
        """Retire a baseline (approver or higher): it can no longer back a regression gate. Returns the retirement and whether it
        is new. Retiring happens once and cannot be undone, because a baseline names a run that never changes; approve a new
        baseline from a recent run instead. The same request again is a safe retry, and a different reason is a conflict. Gate
        decisions already made against the baseline are not touched."""
        self._resolve(project_id, Action.APPROVE)
        if self._b.get_baseline(self._p.tenant_id, project_id, baseline_id) is None:
            raise NotFound(f"Baseline {baseline_id!r} was not found in project {project_id!r}.")
        retirement = Retirement(
            baseline_id=baseline_id, retired_by=self._p.subject, retired_at=now or datetime.now(UTC), reason=reason
        )  # fmt: skip
        if self._b.put_retirement(self._p.tenant_id, project_id, retirement):
            self._record("baseline.retired", project_id, baseline_id, reason=reason[:200])
            return retirement, True
        existing = self._b.get_retirement(self._p.tenant_id, project_id, baseline_id)
        if existing and existing.reason == reason:
            return existing, False
        raise Conflict(
            f"Baseline {baseline_id!r} is already retired (by {existing.retired_by if existing else 'someone'}) with a different "
            "reason, and a retirement cannot change. Approve a new baseline instead."
        )

    def get_retirement(self, project_id: str, baseline_id: str) -> Retirement | None:
        """The retirement of a baseline, or None while it is in use."""
        self._resolve(project_id, Action.READ)
        return self._b.get_retirement(self._p.tenant_id, project_id, baseline_id)

    def list_retirements(self, project_id: str) -> dict[str, Retirement]:
        """Every retirement of the project, by baseline id."""
        self._resolve(project_id, Action.READ)
        return {r.baseline_id: r for r in self._b.list_retirements(self._p.tenant_id, project_id)}
