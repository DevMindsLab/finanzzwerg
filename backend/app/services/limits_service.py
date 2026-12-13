"""Limits for the self-directed writes of an agent token.

The defaults live in `app.config.AGENT_LIMITS`. A token stores only its
overrides in `api_tokens.limits`; a stored null removes that limit, so
"autonomous without a cap" is always an explicit decision of the user.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.config import AGENT_LIMITS
from app.models.audit_log import AuditLog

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


# ── The checks in front of an agent write ────────────────────────────────────
# Each raises ApiError(422, "limit_exceeded", "Limit '<key>'.") naming every
# limit the write would break; a limit that is null does not apply.

def _exceeded(*keys: str) -> ApiError:
    return ApiError(422, "limit_exceeded", " ".join(f"Limit '{key}'." for key in keys))


def check_bulk(token, count: int) -> None:
    """More transactions in one bulk action than `max_bulk`."""
    maximum = effective_limits(token)["max_bulk"]
    if maximum is not None and count > maximum:
        raise _exceeded("max_bulk")


def check_delete(token) -> None:
    """A DELETE while `allow_delete` is false. A stored null means: not limited."""
    if effective_limits(token)["allow_delete"] is False:
        raise _exceeded("allow_delete")


def check_budget_change(token, old_amount, new_amount) -> None:
    """A budget amount may move by `budget_max_change_pct` percent of the old amount, or by `budget_max_change_abs`.

    Either limit is enough. A new budget (old None) has no percentage, so only
    the absolute limit applies to it; an unchanged amount is always allowed.
    """
    limits = effective_limits(token)
    if old_amount is not None and new_amount == old_amount:
        return
    old = None if old_amount is None else Decimal(str(old_amount))
    delta = abs(Decimal(str(new_amount)) - old) if old is not None else abs(Decimal(str(new_amount)))
    pct = limits["budget_max_change_pct"]
    absolute = limits["budget_max_change_abs"]
    applied = []
    if old is not None and pct is not None:
        applied.append(("budget_max_change_pct", delta * 100 <= old * Decimal(str(pct))))
    if absolute is not None:
        applied.append(("budget_max_change_abs", delta <= Decimal(str(absolute))))
    if not applied or any(kept for _, kept in applied):
        return
    # Every limit that applied was broken (the others did not apply), so each is named.
    raise _exceeded(*(key for key, _ in applied))


def check_daily_writes(db: Session, token_id: int, token, rows_about_to_be_written: int) -> None:
    """The audit rows this token wrote since the start of the current UTC day, plus the ones
    about to be written, must not exceed `daily_writes`.

    Counted are rows with actor 'agent' and this token whose action is not a
    `token.` one (creating or revoking tokens is bookkeeping, not a write).
    """
    limit = effective_limits(token)["daily_writes"]
    if limit is None:
        return
    since = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    used = (
        db.query(func.count(AuditLog.id))
        .filter(
            AuditLog.api_token_id == token_id,
            AuditLog.actor == "agent",
            AuditLog.action.not_like("token.%"),
            AuditLog.created_at >= since,
        )
        .scalar()
    )
    if used + rows_about_to_be_written > limit:
        raise _exceeded("daily_writes")
