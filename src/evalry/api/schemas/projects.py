"""Projects and members."""

from typing import Literal

from evalry.api.schemas.common import Body


class CreateProject(Body):
    project_id: str


class GrantRole(Body):
    role: Literal["viewer", "author", "approver", "admin"]
