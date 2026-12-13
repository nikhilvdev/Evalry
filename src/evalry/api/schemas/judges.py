"""Judge calibrations."""

from pydantic import Field

from evalry.api.schemas.common import NEXT, Body
from evalry.judge.calibration import CalibrationRecord


class CalibrationPage(Body):
    items: list[CalibrationRecord]
    next_cursor: str | None = Field(default=None, description=NEXT)
