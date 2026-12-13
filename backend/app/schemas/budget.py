from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.schemas.category import CategoryResponse
from app.schemas.guards import reject_nulls
from app.schemas.transaction import _amount_fits_column


class BudgetCreate(BaseModel):
    category_id: int
    amount: Decimal = Field(..., gt=0, decimal_places=2)
    # What the Numeric(12,2) column holds, as for a transaction: more is a 422, not a DataError (a 500).
    _check_amount = field_validator("amount")(_amount_fits_column)


class BudgetUpdate(BaseModel):
    amount: Decimal | None = Field(..., gt=0, decimal_places=2)

    _required_fields = reject_nulls("amount")
    _check_amount = field_validator("amount")(_amount_fits_column)


class BudgetResponse(BaseModel):
    id: int
    category_id: int
    category: CategoryResponse
    amount: Decimal
    spent: Decimal        # absolute spending in the queried month
    remaining: Decimal    # amount - spent (negative = over budget)
    percentage: float     # spent / amount * 100, capped at 999 for display
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
