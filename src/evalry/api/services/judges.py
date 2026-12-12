"""Judge calibration records."""

import uuid
from datetime import UTC, datetime

from evalry.access import AccessError, ScopedStore
from evalry.judge.calibration import MIN_ITEMS, CalibrationRecord, CalibrationReport, meets_targets


def record_calibration(scope: ScopedStore, project_id: str, body: CalibrationReport) -> CalibrationRecord:
    """Record the result of ``evalry judge-calibrate`` (approver or higher). ``passed`` is recomputed here from the numbers
    against the plan's targets, never taken from the caller. shortcut: the numbers themselves are the approver's word."""
    if body.items < MIN_ITEMS:
        raise AccessError(
            f"A calibration needs at least {MIN_ITEMS} human-labeled solutions; this one has {body.items}."
        )
    record = CalibrationRecord(
        **body.model_dump(exclude={"passed"}),
        passed=meets_targets(body.items, body.agreement_within_one, body.stability, body.injection_resistant),
        calibration_id=uuid.uuid4().hex, created_at=datetime.now(UTC), created_by=scope.subject,
    )  # fmt: skip
    scope.put_calibration(project_id, record)
    return record
