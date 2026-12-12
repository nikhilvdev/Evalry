"""The one shape of every error response, as the OpenAPI document describes it."""

from pydantic import BaseModel, Field


class Problem(BaseModel):
    field: str = Field(description="Where the problem is, for example body.items.0.tags.")
    message: str


class Error(BaseModel):
    """The one shape of every error response."""

    error: str = Field(description="What happened and what to do about it.")
    problems: list[Problem] | None = Field(default=None, description="Present on 422: each invalid field.")
