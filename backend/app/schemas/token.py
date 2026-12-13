from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StrictInt, StringConstraints

# Stripped before the length is measured: a name of blanks is refused, and one
# of 100 characters is still accepted with spaces around it.
TokenName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class TokenCreate(BaseModel):
    name: TokenName
    # More than every scope there is, but not unbounded: a list of any length
    # would otherwise be sorted and de-duplicated on every request.
    scopes: list[str] = Field(..., min_length=1, max_length=20)
    # Strict on purpose: a client sends an integer or leaves the field out, and
    # "5", 5.0 or true are refused instead of being read as 5.
    expires_in_days: StrictInt | None = Field(default=None, ge=1, le=3650)  # None: never expires
    password: str


class TokenResponse(BaseModel):
    """A token as listed. Never the hash: only the secret returned once by POST can authenticate."""

    id: int
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    paused_at: datetime | None

    model_config = {"from_attributes": True}


class TokenCreatedResponse(TokenResponse):
    token: str  # the secret, shown exactly once in this response
