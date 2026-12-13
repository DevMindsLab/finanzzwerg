"""The checks in front of every agent write: what each one refuses, and the 422 it raises."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.api.deps import AuthContext
from app.api.errors import ApiError
from app.database import SessionLocal
from app.models import AuditLog
from app.schemas.auth import UserRegister
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.limits_service import check_budget_change, check_bulk, check_daily_writes, check_delete, validate_limits
from app.services.token_service import token_service

PASSWORD = "test-password-123"
D = Decimal


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def user(db):
    return auth_service.register(db, UserRegister(email="limits@example.com", password=PASSWORD))


def _token(**overrides) -> SimpleNamespace:
    """A token row stand-in: the stored overrides as validate_limits would keep them."""
    return SimpleNamespace(id=1, limits=validate_limits(overrides) if overrides else None)


def _refused(check, *args, detail: str) -> None:
    with pytest.raises(ApiError) as excinfo:
        check(*args)

    error = excinfo.value
    assert (error.status_code, error.code, error.detail) == (422, "limit_exceeded", detail)


# ── max_bulk ─────────────────────────────────────────────────────────────────


def test_bulk_above_max_bulk_is_refused_and_the_limit_itself_passes():
    _refused(check_bulk, _token(max_bulk=2), 3, detail="Limit 'max_bulk'.")
    check_bulk(_token(max_bulk=2), 2)
    check_bulk(_token(max_bulk=2), 0)


def test_bulk_uses_the_default_of_500_when_nothing_is_stored():
    check_bulk(_token(), 500)

    _refused(check_bulk, _token(), 501, detail="Limit 'max_bulk'.")


def test_bulk_limit_removed_by_a_stored_null():
    check_bulk(_token(max_bulk=None), 10**6)


# ── allow_delete ─────────────────────────────────────────────────────────────


def test_delete_is_refused_while_allow_delete_is_false():
    _refused(check_delete, _token(), detail="Limit 'allow_delete'.")
    _refused(check_delete, _token(allow_delete=False), detail="Limit 'allow_delete'.")


def test_delete_passes_when_allowed_or_when_the_limit_is_removed():
    check_delete(_token(allow_delete=True))
    check_delete(_token(allow_delete=None))


# ── budget_max_change_pct / budget_max_change_abs ────────────────────────────


@pytest.mark.parametrize(
    "old, new, detail",
    [
        pytest.param(D("1000.00"), D("1300.00"), "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.", id="30-percent-names-both-limits"),
        pytest.param(D("1000.00"), D("700.00"), "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.", id="downwards-counts-the-same"),
        pytest.param(D("10000.00"), D("13000.00"), "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.", id="large-budget"),
        pytest.param(D("1000.00"), D("5000.00"), "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.", id="fivefold"),
    ],
)
def test_budget_change_over_both_limits_is_refused(old, new, detail):
    _refused(check_budget_change, _token(), old, new, detail=detail)


@pytest.mark.parametrize(
    "old, new",
    [
        pytest.param(D("1000.00"), D("1150.00"), id="15-percent"),
        pytest.param(D("1000.00"), D("1200.00"), id="exactly-20-percent-and-200"),
        pytest.param(D("1000.00"), D("800.00"), id="downwards"),
        pytest.param(D("100.00"), D("250.00"), id="over-the-percentage-but-within-200"),
        pytest.param(D("10000.00"), D("12000.00"), id="over-200-but-within-20-percent"),
    ],
)
def test_budget_change_within_either_limit_is_allowed(old, new):
    check_budget_change(_token(), old, new)


def test_new_budget_has_no_percentage_so_only_the_absolute_limit_applies():
    check_budget_change(_token(), None, D("200.00"))

    _refused(check_budget_change, _token(), None, D("200.01"), detail="Limit 'budget_max_change_abs'.")
    check_budget_change(_token(budget_max_change_abs=None), None, D("999999.99"))


def test_a_null_limit_does_not_apply():
    check_budget_change(_token(budget_max_change_pct=None), D("1000.00"), D("1100.00"))  # within 200
    _refused(
        check_budget_change, _token(budget_max_change_pct=None), D("1000.00"), D("1300.00"),
        detail="Limit 'budget_max_change_abs'.",
    )
    check_budget_change(_token(budget_max_change_abs=None), D("100.00"), D("120.00"))  # exactly 20 percent
    _refused(
        check_budget_change, _token(budget_max_change_abs=None), D("1000.00"), D("1300.00"),
        detail="Limit 'budget_max_change_pct'.",
    )
    # Neither limit applies: nothing to refuse.
    check_budget_change(_token(budget_max_change_pct=None, budget_max_change_abs=None), D("1000.00"), D("999999.99"))


def test_an_unchanged_amount_is_always_allowed():
    check_budget_change(_token(budget_max_change_pct=0, budget_max_change_abs="0.00"), D("1000.00"), D("1000.00"))
    check_budget_change(_token(budget_max_change_pct=None, budget_max_change_abs=None), D("1000.00"), D("1000.00"))


def test_a_stored_fractional_percentage_is_honoured():
    check_budget_change(_token(budget_max_change_pct=12.5), D("200.00"), D("225.00"))

    _refused(
        check_budget_change, _token(budget_max_change_pct=12.5, budget_max_change_abs=None), D("200.00"), D("225.01"),
        detail="Limit 'budget_max_change_pct'.",
    )


# ── daily_writes ─────────────────────────────────────────────────────────────


def _entry(db, user, token_id: int, *, actor: str = "agent", action: str = "transaction.create", created_at=None) -> None:
    db.add(
        AuditLog(
            user_id=user.id,
            actor=actor,
            api_token_id=token_id,
            action=action,
            resource_type="transaction",
            resource_id="1",
            before=None,
            after={"amount": "-1.00"},
            request_id="req-entry-0001",
            created_at=created_at,
        )
    )
    db.commit()


def _day_start() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def test_daily_writes_counts_this_tokens_write_rows_since_the_utc_day_start(db, user):
    token, _ = token_service.create(db, user.id, "agent", ["read"], None)
    other, _ = token_service.create(db, user.id, "other", ["read"], None)
    limits = SimpleNamespace(id=token.id, limits={"daily_writes": 3})

    _entry(db, user, token.id)  # today, this token: counts
    _entry(db, user, token.id)  # counts
    _entry(db, user, other.id)  # another token of the same user: not this token's budget
    _entry(db, user, token.id, created_at=_day_start() - timedelta(seconds=1))  # yesterday: a new day, a new budget
    _entry(db, user, token.id, action="token.create")  # token bookkeeping is not a write
    _entry(db, user, token.id, actor="user")  # the user's own rows never count

    check_daily_writes(db, token.id, limits, 1)  # 2 + 1 = 3: fits
    _refused(check_daily_writes, db, token.id, limits, 2, detail="Limit 'daily_writes'.")


def test_daily_writes_limit_removed_by_a_stored_null(db, user):
    token, _ = token_service.create(db, user.id, "agent", ["read"], None)
    for _ in range(3):
        _entry(db, user, token.id)

    check_daily_writes(db, token.id, SimpleNamespace(id=token.id, limits={"daily_writes": None}), 10**6)


def test_daily_writes_counts_uncommitted_rows_of_the_same_session(db, user):
    """The rows the request is about to add are its own `rows_about_to_be_written`; what is already in the session counts too."""
    token, _ = token_service.create(db, user.id, "agent", ["read"], None)
    ctx = AuthContext(user=user, actor="agent", token_id=token.id, scopes=frozenset({"read"}))
    audit_service.record(db, ctx, "transaction.update", "transaction", 1, None, {"status": "categorized"}, "req-entry-0001")
    db.flush()

    _refused(
        check_daily_writes, db, token.id, SimpleNamespace(id=token.id, limits={"daily_writes": 1}), 1,
        detail="Limit 'daily_writes'.",
    )
