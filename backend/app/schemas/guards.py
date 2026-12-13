"""Reusable guards for the update schemas."""
from typing import Any

from pydantic import BaseModel, field_validator, model_validator


def reject_nulls(*fields: str) -> Any:
    """Model validator for update schemas: the named fields may be omitted, but not null.

    Each field maps to a NOT NULL column. Omitting it leaves the stored value as
    it is; sending null would fail on the database with a 500, so it is answered
    with 422 "<field> cannot be null." instead. Returns a
    ``model_validator(mode="after")``-wrapped check to assign in the class body.
    """
    def check(model: BaseModel) -> BaseModel:
        for field in fields:
            if field in model.model_fields_set and getattr(model, field) is None:
                raise ValueError(f"{field} cannot be null.")
        return model

    return model_validator(mode="after")(check)


def bcrypt_storable_password(field: str) -> Any:
    """Field validator for a password that will be hashed with bcrypt.

    passlib raises for a NUL byte, which would end in a 500, and bcrypt ignores
    everything after 72 bytes, so a longer password would be accepted with any
    ending. Both answer 422 here. Returns a ``field_validator(mode="after")``
    for `field` to assign in the class body. Sign-in fields do not use it: an
    existing account must stay reachable whatever its password contains.
    """
    def check(value: str | None) -> str | None:
        if value is None:  # an omitted or explicitly null optional field is not ours to judge
            return value
        if "\x00" in value:
            raise ValueError("Password must not contain a NUL byte.")
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes.")
        return value

    return field_validator(field, mode="after")(check)
