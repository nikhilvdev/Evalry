"""The shared base of every scoped operation: the caller, the backend, and the one choke point that checks the role.

Isolation is structural: every record is keyed by (tenant, project), and a caller can only build keys from their own tenant,
so another tenant's projects do not exist for them. A project the caller cannot see and one that does not exist produce the
same error, so ids cannot be probed. Every denial, grant and write is recorded in the audit log.
"""

from typing import TYPE_CHECKING

from evalry.access.errors import NotFound, PermissionDenied
from evalry.access.model import NEEDS, Action, Principal, Role
from evalry.storage.backend import Backend

if TYPE_CHECKING:
    from evalry.access.store import Store


def _missing(project_id: str) -> NotFound:
    return NotFound(f"Project {project_id!r} was not found. Check the id, or ask a project admin for access.")


class ScopedBase:
    _s: "Store"
    _b: Backend
    _p: Principal

    def __init__(self, store: "Store", principal: Principal) -> None:
        self._s = store
        self._b = store._b
        self._p = principal

    @property
    def tenant_id(self) -> str:
        return self._p.tenant_id

    @property
    def subject(self) -> str:
        return self._p.subject

    def require(self, project_id: str, action: Action) -> None:
        """Fail fast, before any work starts, if the caller may not ``action`` this project."""
        self._resolve(project_id, action)

    def holds_at_least(self, project_id: str, subject: str, role: Role) -> bool:
        """Does another subject hold ``role`` or higher here? For checking a named approver; needs the approve action."""
        self._resolve(project_id, Action.APPROVE)
        if self._b.is_tenant_admin(self._p.tenant_id, subject):
            return True
        held = self._b.member_role(self._p.tenant_id, project_id, subject)
        return held is not None and held >= role

    def _require_tenant_admin(self, what: str, target: str, can: str, because: str) -> None:
        """Tenant-wide settings belong to the tenant admin. A refusal is audited, naming ``what`` was tried on ``target``."""
        if not self._b.is_tenant_admin(self._p.tenant_id, self._p.subject):
            self._s._audit.append(
                self._p.subject, "access.denied", target, source="access", tenant_id=self._p.tenant_id,
                details={"action": what, "why": f"only tenant admins {can}"},
            )  # fmt: skip
            raise PermissionDenied(f"Only tenant admins can {can}, {because}. Ask a tenant admin.")

    # -- the choke point -------------------------------------------------------------------------------------------

    def role_of(self, project_id: str) -> Role | None:
        t, who = self._p.tenant_id, self._p.subject
        if not self._b.project_exists(t, project_id):
            return None
        if self._b.is_tenant_admin(t, who):
            return Role.ADMIN
        held = self._b.member_role(t, project_id, who)
        return None if held is None else Role(held)

    def _resolve(self, project_id: str, action: Action) -> None:
        """Raise unless the caller may do ``action`` on the project; audit every refusal."""
        role = self.role_of(project_id)
        if role is None:
            self._deny(project_id, action, "no access or no such project")
            raise _missing(project_id)
        if role < NEEDS[action]:
            self._deny(project_id, action, f"role {role.name.lower()} cannot {action.value}")
            raise PermissionDenied(
                f"Your role on project {project_id!r} is {role.name.lower()}; {action.value} needs "
                f"{NEEDS[action].name.lower()} or higher. Ask a project admin."
            )

    def _deny(self, project_id: str, action: Action, why: str) -> None:
        self._s._audit.append(
            self._p.subject, "access.denied", project_id, source="access", tenant_id=self._p.tenant_id,
            project_id=project_id, details={"action": action.value, "why": why},
        )  # fmt: skip

    def _record(self, action: str, project_id: str, target: str, **details: str) -> None:
        self._s._audit.append(
            self._p.subject, action, target, source="access", tenant_id=self._p.tenant_id,
            project_id=project_id, details=details,
        )  # fmt: skip
