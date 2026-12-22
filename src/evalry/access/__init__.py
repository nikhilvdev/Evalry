"""Roles, tenant and project scoping, and the one data-access layer every request goes through (plan §2, §9).

``Store`` owns the state; ``Store.view(principal)`` returns a ``ScopedStore`` bound to one caller. ``errors`` says why a request
is refused, ``model`` holds the vocabulary (roles, actions, principals), and ``service`` the request-level operations.
"""

from evalry.access.errors import AccessError, Conflict, NotFound, PermissionDenied, QuotaExceeded
from evalry.access.model import Action, Created, Principal, Role
from evalry.access.scoped import ScopedStore
from evalry.access.store import Store

__all__ = [
    "AccessError", "Action", "Conflict", "Created", "NotFound", "PermissionDenied", "Principal", "QuotaExceeded", "Role", "ScopedStore",
    "Store",
]  # fmt: skip
