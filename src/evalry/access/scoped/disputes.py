"""Disputes over blocking gate decisions: the decision stays as signed, the outcome is a separate record."""

from datetime import UTC, datetime

from evalry.access.errors import Conflict, NotFound, PermissionDenied
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.evalops import disputes
from evalry.gates.hard import GateException


class DisputesMixin(ScopedBase):
    def open_dispute(
        self, project_id: str, decision_id: str, reason: str, task_ids: list[str]
    ) -> disputes.Dispute:
        """A team member contests a blocking decision. One dispute per decision; the decision itself is never changed."""
        self._resolve(project_id, Action.SUBMIT)
        decision = self._b.get_decision(self._p.tenant_id, project_id, decision_id)
        if decision is None:
            raise NotFound(f"Decision {decision_id!r} was not found in project {project_id!r}.")
        if decision.outcome != "block":
            raise Conflict(f"Decision {decision_id!r} passed; only a blocking decision can be disputed.")
        run = self._b.get_run(self._p.tenant_id, project_id, decision.run_id)
        known = {r.task_id for r in run.results} if run else set()
        if unknown := sorted(set(task_ids) - known):
            raise ValueError(
                f"Tasks {unknown} are not in run {decision.run_id!r}. Contest tasks the run actually graded."
            )
        dispute = disputes.Dispute(
            decision_id=decision_id, run_id=decision.run_id, opened_by=self._p.subject, reason=reason,
            task_ids=task_ids, created_at=datetime.now(UTC),
        )  # fmt: skip
        if not self._b.put_dispute(self._p.tenant_id, project_id, dispute):
            raise Conflict(
                f"Decision {decision_id!r} already has a dispute. Re-gate the run to get a new decision."
            )
        self._record(
            "dispute.opened", project_id, decision_id, run_id=decision.run_id, tasks=",".join(task_ids)
        )
        return dispute

    def get_dispute(self, project_id: str, decision_id: str) -> disputes.DisputeView:
        self._resolve(project_id, Action.READ)
        dispute = self._b.get_dispute(self._p.tenant_id, project_id, decision_id)
        if dispute is None:
            raise NotFound(f"Decision {decision_id!r} has no dispute in project {project_id!r}.")
        resolution = self._b.get_resolution(self._p.tenant_id, project_id, decision_id)
        return disputes.DisputeView(
            dispute=dispute, resolution=resolution, state="resolved" if resolution else "open"
        )

    def list_disputes(self, project_id: str) -> list[disputes.DisputeView]:
        self._resolve(project_id, Action.READ)
        return [
            self.get_dispute(project_id, d.decision_id)
            for d in self._b.list_disputes(self._p.tenant_id, project_id)
        ]

    def resolve_dispute(
        self, project_id: str, decision_id: str, body: disputes.ResolutionIn
    ) -> disputes.Resolution:
        """Approver or higher, and not the person who opened it. The resolver is the named approver of any exception."""
        self._resolve(project_id, Action.APPROVE)
        dispute = self._b.get_dispute(self._p.tenant_id, project_id, decision_id)
        if dispute is None:
            raise NotFound(f"Decision {decision_id!r} has no dispute in project {project_id!r}.")
        try:
            resolution = disputes.resolve(dispute, body, resolver=self._p.subject, now=datetime.now(UTC))
        except PermissionError as e:
            self._deny(project_id, Action.APPROVE, "resolver opened the dispute")
            raise PermissionDenied(str(e)) from e
        if resolution.outcome == "task_corrected" and (
            self._b.get_suite(self._p.tenant_id, project_id, resolution.correction_ref or "") is None
        ):
            raise ValueError(
                f"Suite {resolution.correction_ref!r} does not exist in this project. Create the corrected suite first."
            )
        if not self._b.put_resolution(self._p.tenant_id, project_id, resolution):
            raise Conflict(
                f"The dispute on decision {decision_id!r} is already resolved; resolutions are immutable."
            )
        self._record(
            "dispute.resolved", project_id, decision_id, outcome=resolution.outcome,
            correction_ref=resolution.correction_ref or "", exceptions=str(len(resolution.exceptions)),
        )  # fmt: skip
        return resolution

    def dispute_exceptions(self, project_id: str, decision_id: str, run_id: str) -> list[GateException]:
        """Exceptions an approver granted when resolving this dispute, for re-gating the same run."""
        view = self.get_dispute(project_id, decision_id)
        if view.resolution is None or view.resolution.outcome != "exception_approved":
            raise Conflict(f"The dispute on decision {decision_id!r} has no approved exception to apply.")
        if view.dispute.run_id != run_id:
            raise Conflict(f"That dispute concerns run {view.dispute.run_id!r}, not {run_id!r}.")
        return view.resolution.exceptions
