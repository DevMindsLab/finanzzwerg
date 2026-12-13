"""The rate limit for agent tokens: a fixed one-minute window per token, in memory; user sessions never count."""
import re

import pytest

from app.api import deps
from app.config import AGENT_RATE_LIMIT_PER_MINUTE
from app.database import SessionLocal
from app.models import ApiToken
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.rate_limit_service import WINDOW_SECONDS, RateLimiter, rate_limiter
from app.services.token_service import token_service
from helpers import API, auth

PASSWORD = "test-password-123"


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


class Clock:
    """A clock the test moves: window arithmetic on round numbers, no sleeping."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def two_per_minute(clock, monkeypatch) -> RateLimiter:
    """The auth context counts with a fresh limiter: a limit of two, on the test's clock."""
    limiter = RateLimiter(clock=clock, limit=lambda: 2)
    monkeypatch.setattr(deps, "rate_limiter", limiter)
    return limiter


def agent_secret(db, email: str) -> tuple[int, str]:
    user = auth_service.get_by_email(db, email)
    token, secret = token_service.create(db, user.id, "agent", ["read"], None)
    return token.id, secret


def reads(client, secret: str):
    return client.get(f"{API}/transactions/", headers=auth(secret))


def test_requests_above_the_limit_answer_429_with_retry_after(client, make_user, db, two_per_minute):
    email, _ = make_user()
    token_id, secret = agent_secret(db, email)

    first, second = reads(client, secret), reads(client, secret)
    third = client.get(f"{API}/transactions/", headers={**auth(secret), "X-Request-ID": "req-limited-0001"})

    assert (first.status_code, second.status_code) == (200, 200), third.text
    assert third.status_code == 429, third.text
    assert third.json() == {"detail": "Rate limit exceeded.", "code": "rate_limited", "request_id": "req-limited-0001"}
    assert third.headers["X-Request-ID"] == "req-limited-0001"
    assert re.fullmatch(r"\d+", third.headers["Retry-After"])
    assert 0 < int(third.headers["Retry-After"]) <= 60
    assert third.json()["detail"] == "Rate limit exceeded."
    # Every further request of the window is refused the same way.
    assert reads(client, secret).status_code == 429


def test_the_next_window_admits_again_and_retry_after_counts_down(client, make_user, db, two_per_minute, clock):
    email, _ = make_user()
    _, secret = agent_secret(db, email)
    assert [reads(client, secret).status_code for _ in range(2)] == [200, 200]

    refused = reads(client, secret)
    assert (refused.status_code, refused.headers["Retry-After"]) == (429, "60")
    clock.advance(20)
    assert reads(client, secret).headers["Retry-After"] == "40"  # whole seconds until the window ends
    clock.advance(39.5)
    late = reads(client, secret)
    assert (late.status_code, late.headers["Retry-After"]) == (429, "1")
    clock.advance(0.5)  # the window is over: a new one starts with this request
    assert reads(client, secret).status_code == 200
    assert reads(client, secret).status_code == 200
    assert reads(client, secret).status_code == 429
    clock.advance(WINDOW_SECONDS)
    assert reads(client, secret).status_code == 200


def test_each_token_has_its_own_window(client, make_user, db, clock, monkeypatch):
    email, _ = make_user()
    monkeypatch.setattr(deps, "rate_limiter", RateLimiter(clock=clock, limit=lambda: 1))
    _, first = agent_secret(db, email)
    _, second = agent_secret(db, email)

    assert [reads(client, secret).status_code for secret in (first, first, second, second)] == [200, 429, 200, 429]


def test_the_limit_comes_from_the_config_and_is_read_per_request(client, make_user, db, clock, monkeypatch):
    email, _ = make_user()
    monkeypatch.setattr(deps, "rate_limiter", RateLimiter(clock=clock))  # the default: AGENT_RATE_LIMIT_PER_MINUTE
    _, secret = agent_secret(db, email)
    monkeypatch.setattr("app.config.AGENT_RATE_LIMIT_PER_MINUTE", 1)

    assert (reads(client, secret).status_code, reads(client, secret).status_code) == (200, 429)
    monkeypatch.setattr("app.config.AGENT_RATE_LIMIT_PER_MINUTE", 3)
    assert reads(client, secret).status_code == 200  # count 2 of 3 now
    assert reads(client, secret).status_code == 200
    assert reads(client, secret).status_code == 429


def test_the_configured_limit_admits_that_many_requests(client, make_user, db, clock, monkeypatch):
    email, _ = make_user()
    monkeypatch.setattr(deps, "rate_limiter", RateLimiter(clock=clock))
    _, secret = agent_secret(db, email)
    user = auth_service.get_by_email(db, email)

    statuses = [reads(client, secret).status_code for _ in range(AGENT_RATE_LIMIT_PER_MINUTE)]

    assert statuses == [200] * AGENT_RATE_LIMIT_PER_MINUTE
    assert reads(client, secret).status_code == 429
    assert user.is_active  # counting touched nothing but the window


def test_a_user_session_is_never_limited(client, make_user, two_per_minute):
    """Two per minute would stop the agent long before: the session goes through all 130 times."""
    _, jwt = make_user()

    statuses = [client.get(f"{API}/auth/me", headers=auth(jwt)).status_code for _ in range(130)]

    assert statuses == [200] * 130


def test_requests_that_fail_authentication_do_not_count(client, make_user, db, clock, monkeypatch):
    """A paused, unknown or revoked secret gets its 401 without touching the budget of a valid token."""
    email, jwt = make_user()
    token_id, secret = agent_secret(db, email)
    monkeypatch.setattr(deps, "rate_limiter", RateLimiter(clock=clock, limit=lambda: 1))
    token_service.pause_if_active(db, token_id, auth_service.get_by_email(db, email).id)

    for _ in range(3):
        assert (reads(client, secret).status_code, reads(client, "fzw_" + "x" * 40).status_code) == (401, 401)
    assert client.post(f"{API}/tokens/{token_id}/resume", headers=auth(jwt)).status_code == 200

    assert reads(client, secret).status_code == 200  # had the refusals counted, this would be the 429
    assert reads(client, secret).status_code == 429


def test_a_refused_request_does_not_extend_the_window(client, make_user, db, two_per_minute, clock):
    email, _ = make_user()
    _, secret = agent_secret(db, email)
    for _ in range(4):  # two admitted, two refused
        reads(client, secret)
    clock.advance(30)
    for _ in range(10):
        assert reads(client, secret).status_code == 429
    clock.advance(30)

    assert reads(client, secret).status_code == 200  # the window ends 60 seconds after its first request, no later


def test_the_window_store_forgets_tokens_whose_window_ended(clock):
    """Memory stays bounded by the tokens seen in the last window: an entry survives only until another token shows up after it ended."""
    limiter = RateLimiter(clock=clock, limit=lambda: 5)
    assert (limiter.check(1), limiter.check(2)) == (None, None)
    assert set(limiter._windows) == {1, 2}
    clock.advance(61)

    assert limiter.check(3) is None

    assert set(limiter._windows) == {3}
    clock.advance(1)
    assert limiter.check(1) is None  # seen again after its window: a fresh window, counted from zero
    assert set(limiter._windows) == {1, 3}


def test_the_app_limiter_uses_the_configured_limit(monkeypatch):
    """The app's own limiter reads the limit per call, so the config is the one place it lives."""
    assert rate_limiter.limit() == AGENT_RATE_LIMIT_PER_MINUTE
    monkeypatch.setattr("app.config.AGENT_RATE_LIMIT_PER_MINUTE", 7)
    assert rate_limiter.limit() == 7
    assert WINDOW_SECONDS == 60
