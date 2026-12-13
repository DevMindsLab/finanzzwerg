from datetime import date as Date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.transaction import TransactionStatus
from app.schemas.category import CategoryResponse
from app.schemas.guards import reject_nulls

# Numeric(12,2) holds ten digits before the decimal point; a larger amount
# overflows at the database (a 500), so the write schemas refuse it first.
AMOUNT_COLUMN_LIMIT = Decimal("10000000000")
AMOUNT_TOO_LARGE = "Amount must be below 9999999999.99."


def _amount_fits_column(value: Decimal | None) -> Decimal | None:
    """Refuse what the Numeric(12,2) column cannot hold and return the value as it is stored.

    Every write path gets the same two-decimal value the database keeps, so a
    tiny exponent such as 1E-1000027 (which slips past decimal_places) becomes
    0.00 here instead of overflowing PostgreSQL, and the zero check of the
    manual schema sees the stored value.
    """
    if value is None:
        return value
    try:
        # Quantise first, safely inside the decimal context or not at all: a
        # value with a huge exponent cannot be rounded to two places and is
        # refused below. copy_abs() is used for the bound because abs() would
        # apply the context to such a value and overflow.
        stored = value.quantize(Decimal("0.01"))
    except ArithmeticError as exc:
        raise ValueError(AMOUNT_TOO_LARGE) from exc
    # The bound is checked on the stored value: "9999999999.999..." is below the
    # limit before rounding and above it afterwards.
    if stored.copy_abs() >= AMOUNT_COLUMN_LIMIT:
        raise ValueError(AMOUNT_TOO_LARGE)
    return stored


class TransactionBase(BaseModel):
    date: Date
    amount: Decimal = Field(..., decimal_places=2)
    description: str = Field(..., min_length=1, max_length=500)


class TransactionCreate(TransactionBase):
    user_id: int
    category_id: int | None = None
    import_job_id: int | None = None
    raw_data: dict | None = None
    hash: str | None = None

    # The import builds these from CSV rows: an amount the column cannot hold is
    # refused here, so the import can skip that row instead of failing whole.
    _check_amount = field_validator("amount")(_amount_fits_column)


class TransactionUpdate(BaseModel):
    date: Date | None = None
    amount: Decimal | None = Field(default=None, decimal_places=2)
    description: str | None = Field(default=None, min_length=1, max_length=500)
    category_id: int | None = None
    status: TransactionStatus | None = None

    # category_id is nullable: null unlinks the transaction from its category.
    _required_fields = reject_nulls("date", "amount", "description", "status")
    _check_amount = field_validator("amount")(_amount_fits_column)

    @model_validator(mode="after")
    def _refuse_zero_amount(self) -> "TransactionUpdate":
        # The same rule as the manual create path, on the stored value: the amount
        # validator above has quantised it by now.
        if self.amount is not None and self.amount == 0:
            raise ValueError("Amount must not be zero.")
        return self


class TransactionCategorize(BaseModel):
    """Categorize a single transaction, optionally creating a rule."""

    category_id: int
    create_rule: bool = False
    rule_pattern: str | None = Field(default=None, min_length=1, max_length=200)


class BulkCategorize(BaseModel):
    transaction_ids: list[int] = Field(..., min_length=1, max_length=1000)
    category_id: int


class TransactionResponse(TransactionBase):
    id: int
    category_id: int | None
    category: CategoryResponse | None
    import_job_id: int | None
    status: TransactionStatus
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class TransactionListResponse(BaseModel):
    items: list[TransactionResponse]
    total: int
    page: int
    page_size: int
    pages: int


class TransactionResponseWithRaw(TransactionResponse):
    """List item with the import's original row; only sent when asked for."""

    raw_data: dict | None = None


class TransactionListResponseWithRaw(BaseModel):
    """Same shape as TransactionListResponse, items carry raw_data."""

    items: list[TransactionResponseWithRaw]
    total: int
    page: int
    page_size: int
    pages: int


class InboxCountResult(BaseModel):
    """GET /transactions/inbox/count: how many transactions wait in the inbox."""

    count: int


class BulkCategorizeResult(BaseModel):
    """POST /transactions/bulk-categorize: how many transactions were updated."""

    updated: int


class TransactionManualCreate(TransactionBase):
    """Body of POST /transactions/ — the manual entry dialog's payload."""

    category_id: int | None = None

    @field_validator("description", mode="before")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value

    _check_amount = field_validator("amount")(_amount_fits_column)

    @model_validator(mode="after")
    def _validate_manual_entry(self) -> "TransactionManualCreate":
        if self.amount == 0:
            raise ValueError("Amount must not be zero.")
        if not self.description:
            raise ValueError("Description must not be empty.")
        return self
