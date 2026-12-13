"""The vocabulary of access control: who is calling, what they may do, and what creating an immutable version returns."""

from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import NamedTuple


class Role(IntEnum):
    VIEWER = 1
    AUTHOR = 2
    APPROVER = 3
    ADMIN = 4


class Action(StrEnum):
    READ = "read"  # see runs and decisions
    SUBMIT = "submit"  # start runs, record results
    APPROVE = "approve"  # record gate decisions
    ADMIN = "admin"  # manage members


NEEDS: dict[Action, Role] = {
    Action.READ: Role.VIEWER,
    Action.SUBMIT: Role.AUTHOR,
    Action.APPROVE: Role.APPROVER,
    Action.ADMIN: Role.ADMIN,
}


class Created(NamedTuple):
    """Outcome of creating an immutable version. Sending the same content again is not an error (so a retry after a lost
    response is safe): it returns the same hash with ``created`` False. Different content under the same name is a Conflict."""

    content_hash: str
    created: bool


@dataclass(frozen=True)
class Principal:
    """Who is calling. ``tenant_id`` comes from the verified identity token, never from the request body."""

    subject: str
    tenant_id: str
