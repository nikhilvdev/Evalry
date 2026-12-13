"""Queued runs."""

from typing import Literal

from pydantic import Field

from evalry.api.schemas.common import Body
from evalry.datasets import ID_PATTERN


class DatasetSelector(Body):
    dataset_id: str = Field(pattern=ID_PATTERN)
    version: str = Field(pattern=ID_PATTERN)


class RunRequest(Body):
    suite_version: str
    samples: int = Field(default=1, ge=1, le=100)
    priority: Literal["smoke", "nightly"] = "nightly"
    generator: str = "default"  # names the worker's generator configuration; part of every job key
    dataset: DatasetSelector | None = Field(
        default=None,
        description="The approved dataset version this run is built from. It must be approved now; the run records its hash, "
        "and a gate that pins a dataset blocks any run that did not declare exactly that one.",
    )


class RunStatus(Body):
    run_id: str
    state: Literal["running", "failed", "done"]
    jobs: dict[str, int]
    error: str = ""
    recorded: bool = False
