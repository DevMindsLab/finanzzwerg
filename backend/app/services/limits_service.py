"""Limits for the self-directed writes of an agent token.

The defaults live in `app.config.AGENT_LIMITS`. A token stores only its
overrides in `api_tokens.limits`; a stored null removes that limit, so
"autonomous without a cap" is always an explicit decision of the user.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from app.config import AGENT_LIMITS

LIMIT_KEYS = tuple(AGENT_LIMITS)
_COUNT_LIMITS = ("max_bulk", "daily_writes")
_AMOUNT_LIMITS = ("budget_max_change_pct", "budget_max_change_abs")
# The most a client may set the percentage to, judged on the Decimal before any int or float is
# made of it. Unbounded, a whole percentage became an int of any size, and from 4301 digits on
# neither Python's int-to-string conversion nor json.dumps would write it: a 500 on both routes.
PCT_CAP = 1_000_000
# A string amount is a plain decimal literal and nothing else: no whitespace, sign,
# underscores, exponent notation or digits outside ASCII (what Decimal() would still take).
_DECIMAL_LITERAL = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def validate_limits(value: dict | None) -> dict | None:
    """The storable form of `value`: None, or a dict with known keys and sound values.

    Raises ValueError with a message for the API (422) otherwise. The absolute amount
    comes back as a decimal string with two places, the percentage as a number.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Limits must be a dict with the named limits as keys.")
    cleaned: dict = {}
    for key, item in value.items():
        if key not in LIMIT_KEYS:
            raise ValueError(f"Unknown limit: {key}.")
        if item is None:
            cleaned[key] = None
        elif key in _COUNT_LIMITS:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(f"Limit {key} must be a whole number or null.")
            minimum = 1 if key == "max_bulk" else 0
            if item < minimum:
                raise ValueError(f"Limit {key} must be at least {minimum}.")
            cleaned[key] = item
        elif key in _AMOUNT_LIMITS:
            cleaned[key] = _as_amount(key, item)
        elif key == "allow_delete":
            if not isinstance(item, bool):
                raise ValueError("Limit allow_delete must be true or false (or null).")
            cleaned[key] = item
    return cleaned


def _as_amount(key: str, item: object) -> str | int | float:
    not_an_amount = f"Limit {key} must be an amount."
    try:
        if isinstance(item, bool) or not isinstance(item, (int, float, str, Decimal)):
            raise InvalidOperation
        if isinstance(item, str) and not _DECIMAL_LITERAL.fullmatch(item):
            raise InvalidOperation
        amount = Decimal(str(item))
    except (InvalidOperation, ValueError):
        raise ValueError(not_an_amount) from None
    if not amount.is_finite():
        raise ValueError(not_an_amount)
    if amount < 0:
        raise ValueError(f"Limit {key} must be at least 0.")
    if key == "budget_max_change_pct":
        if amount > PCT_CAP:
            raise ValueError(f"Limit {key} must be at most {PCT_CAP}.")
        # Stored as a float, as an int when that is whole (exact up to the cap). So the storable
        # form is a fixed point, which create relies on: it validates twice (the router, then the
        # service), update once. A float that is whole is an int whatever the literal looked like:
        # "0.99999999999999999" is 1 on both routes, never 1.0 on one of them.
        as_float = float(amount)
        return int(as_float) if as_float.is_integer() else as_float
    try:
        cents = amount.quantize(Decimal("0.01"))  # more digits than a decimal of this precision holds: not storable
    except InvalidOperation:
        raise ValueError(not_an_amount) from None
    return str(cents) if cents else "0.00"  # a -0.0 arrives here as -0.00; a zero is stored without a sign


def effective_limits(token) -> dict:
    """The limits that apply to `token`: its stored overrides over the defaults.

    Always a fresh dict, so callers may adapt it without touching the defaults.
    """
    stored = token.limits if isinstance(token.limits, dict) else {}
    return {key: stored.get(key, default) for key, default in AGENT_LIMITS.items()}
