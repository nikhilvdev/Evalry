"""Projects and their members."""

from evalry.access.errors import Conflict, PermissionDenied
from evalry.access.model import Action, Role
from evalry.access.scoped.base import ScopedBase


class ProjectsMixin(ScopedBase):
    def create_project(self, project_id: str) -> None:
        t = self._p.tenant_id
        if not self._b.is_tenant_admin(t, self._p.subject):
            self._deny(project_id, Action.ADMIN, "only tenant admins create projects")
            raise PermissionDenied("Only tenant admins can create projects. Ask a tenant admin.")
        if not self._b.create_project(t, project_id):
            raise Conflict(f"Project {project_id!r} already exists in your tenant.")
        self._record("project.created", project_id, project_id)

    def grant(self, project_id: str, subject: str, role: Role) -> None:
        self._resolve(project_id, Action.ADMIN)
        self._b.set_member(self._p.tenant_id, project_id, subject, int(role))
        self._record("member.granted", project_id, subject, role=role.name.lower())

    def revoke(self, project_id: str, subject: str) -> None:
        self._resolve(project_id, Action.ADMIN)
        removed = self._b.remove_member(self._p.tenant_id, project_id, subject)
        if removed is not None:
            self._record("member.revoked", project_id, subject, role=Role(removed).name.lower())
