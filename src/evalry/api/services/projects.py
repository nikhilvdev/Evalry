"""Projects."""

from evalry.access import AccessError, ScopedStore
from evalry.api.core.params import PROJECT_ID


def create_project(scope: ScopedStore, project_id: str) -> None:
    if PROJECT_ID.fullmatch(project_id) is None:
        raise AccessError("project_id must be lowercase letters, digits and hyphens, up to 63 characters.")
    scope.create_project(project_id)
