"""Suite versions."""

from typing import Literal

from pydantic import Field

from evalry.api.schemas.common import Body
from evalry.datasets import ID_PATTERN
from evalry.schemas import SuiteSource, Task


class SuiteBody(Body):
    tasks: list[Task]


class SuiteCreated(Body):
    suite_version: str
    content_hash: str = Field(description="Hash of the exact suite content; a gate can pin it.")


class SuiteFromDataset(Body):
    dataset_id: str = Field(pattern=ID_PATTERN)
    version: str = Field(pattern=ID_PATTERN, description="The dataset version; it must be approved.")
    splits: list[Literal["dev", "validation", "held_out"]] = Field(
        default=["dev", "validation"],
        min_length=1,
        description="Which splits the suite covers. dev and validation items become the suite's tasks. held_out adds the "
        "version's held-out code tasks: the suite stores none of their content, a worker reads them when a run is graded, "
        "and their results carry scores and generated code but not grader evidence.",
    )


class SkippedItem(Body):
    item_id: str
    why: str


class SuiteFromDatasetCreated(SuiteCreated):
    source: SuiteSource
    tasks: int
    held_out_tasks: int = Field(
        description="Held-out code tasks a run of the suite will also grade (their ids only)."
    )
    held_out_skipped: int = Field(
        description="Held-out items that are not code tasks with tests, so no run grades them."
    )
    skipped: list[SkippedItem] = Field(
        description="Items in the chosen splits that could not become tasks, and why."
    )
