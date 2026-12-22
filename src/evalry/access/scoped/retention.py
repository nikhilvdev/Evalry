"""Retention policy, legal hold and the purge of expired raw code (plan §8).

Setting a policy or a hold, and purging, decide what data survives, so all three need the tenant admin role and are audited.
Reading the policy needs only the read role. A hold stops every purge until a later setting releases it.
"""

from datetime import UTC, datetime

from pydantic import ValidationError

from evalry.access.errors import AccessError, Conflict
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.retention import RetentionSetting, current, purgeable_digests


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
        self._require_retention_admin("purge retention", project_id)
        self._resolve(project_id, Action.READ)  # an unknown project is NotFound, not a silent no-op
        t, now = self._p.tenant_id, now or datetime.now(UTC)
        setting = current(self._b.list_retention(t, project_id))
        if setting is None or setting.hold or setting.code_days is None:
            self._record(
                "retention.purge_skipped",
                project_id,
                "-",
                why="hold" if setting and setting.hold else "no window",
            )
            return 0
        if self._s._objects is None:
            raise AccessError("No object store is configured, so there is no stored code to purge.")
        runs = [
            r
            for rid in self._b.list_runs(t, project_id)
            if (r := self._b.get_run(t, project_id, rid)) is not None
        ]
        removed = sum(
            self._s._objects.delete(t, project_id, d) for d in purgeable_digests(setting, runs, now)
        )
        self._record("retention.purged", project_id, str(setting.version), objects=str(removed))
        return removed
