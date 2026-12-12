"""Blind human labeling."""

from pydantic import Field

from evalry.api.schemas.common import Body
from evalry.evalops import labeling


class LabelBatchRequest(Body):
    guideline: str = Field(min_length=1, max_length=50_000)
    items: list[labeling.LabelItemIn] = Field(min_length=1, max_length=1000)
    double_share: float = Field(default=0.2, ge=0, le=1)


class NextLabelItem(Body):
    guideline: str
    item: labeling.LabelItem | None


class Score(Body):
    score: int = Field(ge=1, le=5)
