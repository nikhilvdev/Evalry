"""Projects and who may do what in them."""

from fastapi import APIRouter, Response

from evalry.access import Role
from evalry.api.core.deps import Scope
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.schemas.projects import CreateProject, GrantRole
from evalry.api.services import projects as service

router = APIRouter()


@router.post("/v1/projects", status_code=201)
def create_project(body: CreateProject, scope: Scope) -> dict[str, str]:
    service.create_project(scope, body.project_id)
    return {"project_id": body.project_id}


@router.put("/v1/projects/{project_id}/members/{subject}", status_code=204)
def grant_role(project_id: ProjectId, subject: SubjectId, body: GrantRole, scope: Scope) -> Response:
    scope.grant(project_id, subject, Role[body.role.upper()])
    return Response(status_code=204)


@router.delete("/v1/projects/{project_id}/members/{subject}", status_code=204)
def revoke_role(project_id: ProjectId, subject: SubjectId, scope: Scope) -> Response:
    scope.revoke(project_id, subject)
    return Response(status_code=204)
