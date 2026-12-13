"""Response schemas for the analytics endpoints."""
from datetime import date
from decimal import Decimal

from pydantic import BaseModel


class SpendingEntry(BaseModel):
    key: str
    label: str
    total: Decimal
    count: int


class RecurringPayment(BaseModel):
    description: str
    normalized_description: str
    median_amount: Decimal
    occurrences: int
    first_date: date
    last_date: date
    average_interval_days: float
