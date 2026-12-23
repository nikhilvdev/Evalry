"""Retention policy, legal hold and the purge of expired raw code (plan §8).

Setting a policy or a hold, and purging, decide what data survives, so all three need the tenant admin role and are audited.
Reading the policy needs only the read role. A hold stops every purge until a later setting releases it.
"""

from datetime import UTC, datetime

from pydantic import ValidationError

from evalry.access.errors import AccessError, Conflict, NotFound
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.retention import ContentDeletion, DatasetErasure, RetentionSetting, current


class RetentionMixin(ScopedBase):
    def _require_retention_admin(self, what: str, project_id: str) -> None:
        self._require_tenant_admin(
            what, project_id, "manage retention", "because it decides what data is kept or destroyed"
        )
        self._resolve(project_id, Action.READ)  # an unknown project is NotFound, not a silent no-op

    def get_retention(self, project_id: str) -> RetentionSetting | None:
        """The policy in force, or None if none was ever set (everything is kept)."""
        self._resolve(project_id, Action.READ)
        return current(self._b.list_retention(self._p.tenant_id, project_id))

    def retention_history(self, project_id: str) -> list[RetentionSetting]:
        self._resolve(project_id, Action.READ)
        return self._b.list_retention(self._p.tenant_id, project_id)

    def set_retention(
        self,
        project_id: str,
        *,
        code_days: int | None,
        hold: bool = False,
        reason: str = "",
        now: datetime | None = None,
    ) -> RetentionSetting:
        """Replace the policy (tenant admin). Each call adds a version; nothing is edited. Setting ``hold=False`` releases a hold."""
        self._require_retention_admin("set retention", project_id)
        self._resolve(project_id, Action.READ)  # an unknown project is NotFound, not a silent no-op
        t = self._p.tenant_id
        previous = current(self._b.list_retention(t, project_id))
        if previous and (previous.code_days, previous.hold, previous.reason) == (code_days, hold, reason):
            return previous  # the same request again is a safe retry, not a new version
        try:
            setting = RetentionSetting(
                version=(previous.version if previous else 0) + 1, code_days=code_days, hold=hold, reason=reason,
                set_by=self._p.subject, set_at=now or datetime.now(UTC),
            )  # fmt: skip
        except ValidationError as e:
            raise AccessError(e.errors()[0]["msg"].removeprefix("Value error, ")) from e
        if not self._b.put_retention(t, project_id, setting):
            raise Conflict(
                f"Retention for project {project_id!r} changed while you were saving. Read it again and retry."
            )
        self._record(
            "retention.set",
            project_id,
            str(setting.version),
            code_days=str(code_days),
            hold=str(hold),
            reason=reason[:200],
        )
        return setting

    def purge_expired_code(self, project_id: str, *, now: datetime | None = None) -> int:
        """Delete the stored code of runs past the window (tenant admin); returns how many objects went. Safe to repeat.

        Run records and scores stay, so aggregates, baselines and decisions survive. Under a hold, or with no window, nothing is
        deleted and the attempt is audited.
        """
        from evalry.retention.purge import (
            purge_expired,
        )  # inside: purge imports access.errors, so a top-level import would cycle

        self._require_retention_admin("purge retention", project_id)
        self._resolve(project_id, Action.READ)  # an unknown project is NotFound, not a silent no-op
        return purge_expired(
            self._b, self._s._objects, self._s._audit, self._p.tenant_id, project_id,
            actor=self._p.subject, source="access", now=now or datetime.now(UTC),
        )  # fmt: skip

    def delete_run_content(
        self, project_id: str, run_id: str, reason: str, *, now: datetime | None = None
    ) -> tuple[ContentDeletion, bool]:
        """Delete one run's stored code on request (tenant admin). Returns the record and whether it is new. Refused (409) under
        a legal hold. The run's scores and the audit log stay."""
        self._require_retention_admin("delete run content", project_id)
        self._resolve(project_id, Action.READ)
        return self._delete(project_id, run_id, reason, now)

    def delete_project_content(
        self, project_id: str, reason: str, *, now: datetime | None = None
    ) -> tuple[int, int]:
        """Delete the stored code of every run in the project (tenant admin): (runs newly deleted, objects removed)."""
        from evalry.retention.purge import delete_project_content  # lazy: see purge_expired_code

        self._require_retention_admin("delete project content", project_id)
        self._resolve(project_id, Action.READ)
        return delete_project_content(
            self._b, self._s._objects, self._s._audit, self._p.tenant_id, project_id,
            actor=self._p.subject, source="access", reason=_reason(reason), now=now or datetime.now(UTC),
        )  # fmt: skip

    def _delete(
        self, project_id: str, run_id: str, reason: str, now: datetime | None
    ) -> tuple[ContentDeletion, bool]:
        from evalry.retention.purge import delete_run_content  # lazy: see purge_expired_code

        return delete_run_content(
            self._b, self._s._objects, self._s._audit, self._p.tenant_id, project_id, run_id,
            actor=self._p.subject, source="access", reason=_reason(reason), now=now or datetime.now(UTC),
        )  # fmt: skip

    def content_deletion(self, project_id: str, run_id: str) -> ContentDeletion:
        """The record that a run's code was deleted on request (viewer or higher)."""
        self._resolve(project_id, Action.READ)
        found = next(
            (d for d in self._b.list_deletions(self._p.tenant_id, project_id) if d.run_id == run_id), None
        )
        if found is None:
            raise NotFound(f"The content of run {run_id!r} has not been deleted.")
        return found

    def erase_dataset(
        self, project_id: str, dataset_id: str, version: str, reason: str, *, now: datetime | None = None
    ) -> tuple[DatasetErasure, bool]:
        """Erase a dataset version's content and the task content of suites built from it (tenant admin). Returns the record and
        whether it is new. Refused under a legal hold; cannot be undone."""
        from evalry.retention.purge import erase_dataset  # lazy: see purge_expired_code

        self._require_retention_admin("erase dataset content", project_id)
        self._resolve(project_id, Action.READ)
        return erase_dataset(
            self._b, self._s._audit, self._p.tenant_id, project_id, dataset_id, version,
            actor=self._p.subject, source="access", reason=_reason(reason), now=now or datetime.now(UTC),
        )  # fmt: skip

    def dataset_erasure(self, project_id: str, dataset_id: str, version: str) -> DatasetErasure:
        """The record that a version's content was erased on request (viewer or higher)."""
        self._resolve(project_id, Action.READ)
        found = self._b.get_dataset_erasure(self._p.tenant_id, project_id, dataset_id, version)
        if found is None:
            raise NotFound(f"The content of dataset {dataset_id!r} version {version!r} has not been erased.")
        return found


def _reason(reason: str) -> str:
    if not reason.strip():
        raise AccessError("A deletion needs a reason: the request, ticket or case it answers.")
    return reason.strip()
