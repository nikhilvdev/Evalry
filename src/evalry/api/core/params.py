"""Path parameter types shared by the routers."""

import re
from typing import Annotated

from fastapi import Path

from evalry import datasets
from evalry.schemas import WORKER_ID_PATTERN

PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ProjectId = Annotated[str, Path(pattern=PROJECT_ID.pattern)]
SubjectId = Annotated[str, Path(min_length=1, max_length=256)]
DatasetName = Annotated[str, Path(pattern=datasets.ID_PATTERN)]  # a dataset id or a version
WorkerId = Annotated[str, Path(pattern=WORKER_ID_PATTERN)]
