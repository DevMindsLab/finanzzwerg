"""Reusable guards for the update schemas."""
from typing import Any

from pydantic import BaseModel, model_validator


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
