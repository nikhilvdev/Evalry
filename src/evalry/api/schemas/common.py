"""Models every area shares: the strict base class and the page of ids."""

from pydantic import BaseModel, ConfigDict, Field


class Body(BaseModel):
    """Base of every request and response model: unknown fields are an error, so a typo never passes silently."""

    model_config = ConfigDict(extra="forbid")


NEXT = "Pass this as `cursor` to get the next page; null on the last page."


class IdPage(Body):
    """A page of ids, in ascending order."""

    items: list[str]
    next_cursor: str | None = Field(default=None, description=NEXT)
