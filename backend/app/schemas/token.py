from datetime import datetime
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    WithJsonSchema,
    computed_field,
    field_validator,
    model_validator,
)

from app.schemas.guards import reject_nulls
from app.services.limits_service import PCT_CAP, effective_limits

# Stripped before the length is measured: a name of blanks is refused, and one
# of 100 characters is still accepted with spaces around it.
TokenName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

# What limits_service takes for an amount, as the document states it per field.
AMOUNT_FORM = "A number or a plain decimal string (digits with an optional fraction; no exponent notation, sign, spaces or underscores)"


class TokenLimits(BaseModel):
    """The limits a token may override, as the document names them: every key optional, null removes the limit.

    The request body does not validate through this model (see TokenLimitsBody):
    the router hands the raw input to limits_service.validate_limits, whose
    message then is the 422, a plain string like the scope refusals. Validating
    here would let pydantic refuse an unknown key with its own text first.
    """

    model_config = ConfigDict(extra="forbid")

    max_bulk: StrictInt | None = Field(default=None, ge=1)
    budget_max_change_pct: float | None = Field(
        default=None,
        ge=0,
        le=PCT_CAP,
        description=f"{AMOUNT_FORM}, 0 to {PCT_CAP}. Stored as an integer when whole, else as a float.",
    )
    budget_max_change_abs: str | float | None = Field(
        default=None, description=f"{AMOUNT_FORM}, 0 or more. Stored as a decimal string with two places."
    )
    daily_writes: StrictInt | None = Field(default=None, ge=0)
    allow_delete: StrictBool | None = None


# The body's `limits`: a plain object or null for pydantic, documented with the keys and rules above.
TokenLimitsBody = Annotated[
    dict | None,
    Field(default=None, description="Overrides of the default limits; a null value removes that limit."),
    WithJsonSchema({"anyOf": [TokenLimits.model_json_schema(), {"type": "null"}], "default": None}),
]


class TokenCreate(BaseModel):
    name: TokenName
    # More than every scope there is, but not unbounded: a list of any length
    # would otherwise be sorted and de-duplicated on every request.
    scopes: list[str] = Field(..., min_length=1, max_length=20)
    # Strict on purpose: a client sends an integer or leaves the field out, and
    # "5", 5.0 or true are refused instead of being read as 5.
    expires_in_days: StrictInt | None = Field(default=None, ge=1, le=3650)  # None: never expires
    limits: TokenLimitsBody  # None: the defaults from config
    password: str


class TokenUpdate(BaseModel):
    """Body of PATCH /tokens/{token_id}: every field optional. Null leaves name and scopes as they are; `limits: null` means the defaults."""

    name: TokenName | None = None
    scopes: list[str] | None = Field(default=None, min_length=1, max_length=20)
    limits: TokenLimitsBody  # null: back to the defaults

    _required_fields = reject_nulls("name", "scopes")

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "TokenUpdate":
        if not self.model_fields_set:
            raise ValueError("Send at least one of name, scopes and limits.")
        return self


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
    limits: dict | None  # the stored overrides; None or a missing key means the default

    @field_validator("limits", mode="before")
    @classmethod
    def _stored_limits_or_none(cls, value: object) -> dict | None:
        # Only a direct DB write puts anything but a dict or null there; the
        # listing must not fail over it, it shows "no overrides" instead.
        return value if isinstance(value, dict) else None

    @computed_field  # not stored: derived from the overrides above and the defaults, so the two can never disagree
    @property
    def effective_limits(self) -> dict:
        """The limits that apply to the token: its overrides merged with the defaults from config."""
        return effective_limits(self)

    model_config = {"from_attributes": True}


class TokenCreatedResponse(TokenResponse):
    token: str  # the secret, shown exactly once in this response
