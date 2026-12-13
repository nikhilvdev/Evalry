"""Judge calibration records: the evidence that decides whether a judge may gate."""

from datetime import UTC, datetime

from evalry.access.errors import Conflict
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.judge.calibration import CalibrationRecord, passing_versions


class JudgesMixin(ScopedBase):
    def put_calibration(self, project_id: str, record: CalibrationRecord) -> None:
        """Record calibration evidence (approver or higher: the eval owner vouches for it). Immutable and audited."""
        self._resolve(project_id, Action.APPROVE)
        if not self._b.put_calibration(self._p.tenant_id, project_id, record):
            raise Conflict(
                f"Calibration {record.calibration_id!r} already exists; calibration records are immutable."
            )
        self._record(
            "judge.calibrated", project_id, record.judge_version, calibration_id=record.calibration_id,
            passed=str(record.passed), items=str(record.items), set_hash=record.set_hash,
        )  # fmt: skip

    def list_calibrations(self, project_id: str) -> list[CalibrationRecord]:
        self._resolve(project_id, Action.READ)
        return self._b.list_calibrations(self._p.tenant_id, project_id)

    def calibrated_judges(self, project_id: str, now: datetime | None = None) -> frozenset[str]:
        """Judge versions whose newest calibration passed and is still current."""
        self._resolve(project_id, Action.READ)
        return frozenset(
            passing_versions(
                self._b.list_calibrations(self._p.tenant_id, project_id), now or datetime.now(UTC)
            )
        )
