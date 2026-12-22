"""Why a request was refused. One base class, so an API handler can map them all (404, 403, 409, else 400)."""


class AccessError(Exception):
    """Base class: the request was refused."""


class NotFound(AccessError):
    """The project or record does not exist for this caller (which includes: it belongs to another tenant)."""


class PermissionDenied(AccessError):
    """The caller can see the project but their role does not allow this action."""


class Conflict(AccessError):
    """Results, decisions and suite versions are immutable: a record with this id already exists."""


class QuotaExceeded(AccessError):
    """The tenant is over a limit its operator set (for example too many queued jobs). Wait for work to finish, or ask the operator."""
