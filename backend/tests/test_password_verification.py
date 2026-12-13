"""Passwords bcrypt cannot check (a NUL byte, more than 72 bytes) are wrong passwords, never a 500."""
import pytest

from app.core.security import hash_password, verify_password
from helpers import API, auth

PASSWORD = "test-password-123"  # what conftest's make_user registers with
UNCHECKABLE = [pytest.param("with\x00nul", id="nul byte"), pytest.param("x" * 73, id="more than 72 bytes")]


def test_verify_password_refuses_what_bcrypt_cannot_check():
    hashed = hash_password(PASSWORD)

    assert verify_password(PASSWORD, hashed) is True
    for plain in ("with\x00nul", "x" * 73):
        assert verify_password(plain, hashed) is False


@pytest.mark.parametrize("password", UNCHECKABLE)
def test_login_with_such_a_password_is_401(client, make_user, password):
    email, _ = make_user()

    response = client.post(f"{API}/auth/login", json={"email": email, "password": password})

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Invalid email or password."


@pytest.mark.parametrize("password", UNCHECKABLE)
def test_token_creation_with_such_a_password_is_400(client, make_user, password):
    _, jwt = make_user()

    response = client.post(
        f"{API}/tokens/",
        headers=auth(jwt),
        json={"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": password},
    )

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Wrong password."
