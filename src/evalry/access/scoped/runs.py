"""Run records and gate decisions. Both are immutable; a run's code goes to object storage when one is configured."""

from datetime import UTC, datetime

from evalry.access.errors import Conflict, NotFound, QuotaExceeded
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.billing.quota import current_quota
from evalry.gates.hard import GateDecision
from evalry.retention import current, expired
from evalry.schemas import RunRecord
from evalry.storage.objects import ObjectError


class RunsMixin(ScopedBase):
    def put_run(self, project_id: str, record: RunRecord) -> None:
        self._resolve(project_id, Action.SUBMIT)
        stored = self._offload(project_id, record)
        if not self._b.put_run(self._p.tenant_id, project_id, stored):
            raise Conflict(
                f"Run {record.run_id!r} already exists; run records are immutable. Use a new run id."
            )
        self._record("run.recorded", project_id, record.run_id, suite_version=record.suite_version)

    def get_run(self, project_id: str, run_id: str) -> RunRecord:
        self._resolve(project_id, Action.READ)
        found = self._b.get_run(self._p.tenant_id, project_id, run_id)
        if found is None:
            raise NotFound(f"Run {run_id!r} was not found in project {project_id!r}.")
        return self._rehydrate(project_id, found)

    def _offload(self, project_id: str, record: RunRecord) -> RunRecord:
        """Move each sample's code to object storage. Written before the row, so a failure leaves only unreferenced blobs."""
        if self._s._objects is None:
            return record
        t, objects = self._p.tenant_id, self._s._objects
        limit = (quota := current_quota(self._b.list_quotas(t))) and quota.max_storage_bytes
        if limit:
            wanted = sum(
                len(c.encode()) for c in {r.code for r in record.results}
            )  # counts code another run already stores too
            if (used := objects.usage(t)) + wanted > limit:
                raise QuotaExceeded(
                    f"Storing this run's code ({wanted:,} bytes) would take your tenant to {used + wanted:,} of its "
                    f"{limit:,}-byte storage limit. Delete content you no longer need, or ask your platform operator to raise the limit."
                )
        return record.model_copy(
            update={
                "results": [
                    r.model_copy(
                        update={"code": "", "code_digest": objects.put(t, project_id, r.code.encode())}
                    )
                    for r in record.results
                ]
            }
        )

    def _rehydrate(self, project_id: str, record: RunRecord) -> RunRecord:
        """Put code back from object storage. The caller's READ role was already checked by ``get_run``."""
        if all(r.code_digest is None for r in record.results):
            return record
        if self._s._objects is None:
            raise ObjectError("This run's code is in object storage, but no object store is configured.")
        t, objects = self._p.tenant_id, self._s._objects
        results = []
        for r in record.results:
            if r.code_digest is None:
                results.append(r)
                continue
            blob = objects.get(t, project_id, r.code_digest)
            if blob is None and (
                expired(current(self._b.list_retention(t, project_id)), record.started_at, datetime.now(UTC))
                or record.run_id in {d.run_id for d in self._b.list_deletions(t, project_id)}
            ):
                results.append(
                    r
                )  # purged by retention or deleted on request: the score stays, the code is gone
                continue
            if blob is None:
                raise ObjectError(
                    f"Code {r.code_digest} for run {record.run_id!r} is missing from object storage."
                )
            results.append(r.model_copy(update={"code": blob.decode()}))
        return record.model_copy(update={"results": results})

    def list_runs(self, project_id: str) -> list[str]:
        self._resolve(project_id, Action.READ)
        return self._b.list_runs(self._p.tenant_id, project_id)

    def put_decision(self, project_id: str, decision: GateDecision) -> None:
        self._resolve(project_id, Action.APPROVE)
        if self._b.get_run(self._p.tenant_id, project_id, decision.run_id) is None:
            raise NotFound(
                f"Run {decision.run_id!r} was not found in project {project_id!r}; a decision must reference a stored run."
            )
        if not self._b.put_decision(self._p.tenant_id, project_id, decision):
            raise Conflict(f"Decision {decision.decision_id!r} already exists; gate decisions are immutable.")
        self._record("decision.recorded", project_id, decision.decision_id, outcome=decision.outcome)

    def get_decision(self, project_id: str, decision_id: str) -> GateDecision:
        self._resolve(project_id, Action.READ)
        found = self._b.get_decision(self._p.tenant_id, project_id, decision_id)
        if found is None:
            raise NotFound(f"Decision {decision_id!r} was not found in project {project_id!r}.")
        return found
