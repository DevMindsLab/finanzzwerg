from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.guards import reject_nulls


# What the columns hold (models/category.py): a longer value would be a DataError answered as a 500.
ICON_MAX_LENGTH = 50


class CategoryBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    color: str = Field(default="#6b7280", pattern=r"^#[0-9a-fA-F]{6}$")
    icon: str | None = Field(default=None, max_length=ICON_MAX_LENGTH)
    is_income: bool = False


class CategoryCreate(CategoryBase):
    pass


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    icon: str | None = Field(default=None, max_length=ICON_MAX_LENGTH)
    is_income: bool | None = None

    _required_fields = reject_nulls("name", "color", "is_income")


class CategoryResponse(CategoryBase):
    id: int
    is_default: bool
    created_at: datetime
    transaction_count: int = 0

    model_config = {"from_attributes": True}
