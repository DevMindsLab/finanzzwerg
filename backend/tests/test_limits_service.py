"""Limits for the self-directed writes of an agent token: stored overrides, validated and merged with the defaults."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.config import AGENT_LIMITS
from app.services.limits_service import LIMIT_KEYS, effective_limits, validate_limits


def _token(limits):
    return SimpleNamespace(limits=limits, paused_at=None, id=1)


def test_defaults_apply_when_nothing_is_stored():
    assert effective_limits(_token(None)) == AGENT_LIMITS
    assert effective_limits(_token({})) == AGENT_LIMITS


def test_a_stored_value_replaces_its_default_and_null_removes_the_limit():
    limits = {"max_bulk": 10, "daily_writes": None, "allow_delete": True}

    effective = effective_limits(_token(limits))

    assert effective == {**AGENT_LIMITS, "max_bulk": 10, "daily_writes": None, "allow_delete": True}


def test_effective_limits_copies_the_defaults_instead_of_exposing_them():
    effective_limits(_token(None))["max_bulk"] = 1

    assert AGENT_LIMITS["max_bulk"] == 500


def test_validate_accepts_none_and_well_formed_overrides():
    assert validate_limits(None) is None
    assert validate_limits({}) == {}
    assert validate_limits({"max_bulk": 5, "daily_writes": None, "allow_delete": False}) == {
        "max_bulk": 5,
        "daily_writes": None,
        "allow_delete": False,
    }
    assert validate_limits({"budget_max_change_pct": 12.5, "budget_max_change_abs": "150.5"}) == {
        "budget_max_change_pct": 12.5,
        "budget_max_change_abs": "150.50",
    }


@pytest.mark.parametrize(
    "value, reason",
    [
        ("max_bulk", "must be a dict"),
        ([], "must be a dict"),
        ({"max_bulk": 0}, "at least 1"),
        ({"max_bulk": 2.5}, "a whole number"),
        ({"max_bulk": "5"}, "a whole number"),
        ({"max_bulk": True}, "a whole number"),
        ({"daily_writes": -1}, "at least 0"),
        ({"budget_max_change_pct": -1}, "at least 0"),
        ({"budget_max_change_abs": "abc"}, "an amount"),
        ({"budget_max_change_abs": "1,00"}, "an amount"),
        ({"allow_delete": "yes"}, "true or false"),
        ({"allow_delete": 1}, "true or false"),
        ({"no_such_limit": 1}, "Unknown limit"),
    ],
    ids=[
        "string", "list", "zero-bulk", "fractional-bulk", "string-bulk", "bool-bulk", "negative-writes",
        "negative-pct", "bad-amount", "grouped-amount", "string-bool", "int-bool", "unknown-key",
    ],
)
def test_validate_refuses_what_cannot_be_stored(value, reason):
    with pytest.raises(ValueError) as excinfo:
        validate_limits(value)

    assert reason in str(excinfo.value), str(excinfo.value)


def test_limit_keys_match_the_defaults():
    assert set(LIMIT_KEYS) == set(AGENT_LIMITS)


def test_paused_or_empty_token_rows_do_not_break_the_lookup():
    token = _token({"max_bulk": 3})
    token.paused_at = datetime(2026, 12, 13, 12, 0)

    assert effective_limits(token)["max_bulk"] == 3
