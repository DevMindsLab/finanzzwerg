"""Passwords that will be hashed are refused when bcrypt could not store them faithfully.

passlib raises for a NUL byte, which used to be a 500 on register, and bcrypt
silently truncates after 72 bytes, so a longer password would work with any
ending. Such passwords answer 422 where they are set; signing in with them is
not restricted, so nobody is locked out of an existing account.
"""
import pytest

from helpers import API, auth
from conftest import PASSWORD

SEVENTY_TWO = "a" * 72
NUL_PASSWORD = "valid-password\x00still-valid"


def test_register_refuses_a_nul_byte_in_the_password(client):
    response = client.post(f"{API}/auth/register", json={"email": "nul@example.com", "password": NUL_PASSWORD})

    assert response.status_code == 422, response.text
    assert "\x00" not in response.text
    login = client.post(f"{API}/auth/login", json={"email": "nul@example.com", "password": NUL_PASSWORD})
    assert login.status_code == 401  # nothing was created


@pytest.mark.parametrize(
    "password, label",
    [("a" * 73, "73 single-byte characters"), ("ü" * 37, "37 two-byte characters, 74 bytes")],
    ids=["73-bytes", "74-bytes-utf8"],
)
def test_register_refuses_a_password_longer_than_72_bytes(client, password, label):
    response = client.post(f"{API}/auth/register", json={"email": "long@example.com", "password": password})

    assert response.status_code == 422, label
    assert "72 bytes" in response.text


def test_register_accepts_a_password_of_exactly_72_bytes(client):
    response = client.post(f"{API}/auth/register", json={"email": "edge@example.com", "password": SEVENTY_TWO})

    assert response.status_code == 201, response.text
    login = client.post(f"{API}/auth/login", json={"email": "edge@example.com", "password": SEVENTY_TWO})
    assert login.status_code == 200


@pytest.mark.parametrize("new_password", [NUL_PASSWORD, "a" * 73], ids=["nul", "73-bytes"])
def test_password_change_refuses_what_register_refuses(client, make_user, new_password):
    _, token = make_user()

    response = client.patch(
        f"{API}/auth/me", headers=auth(token), json={"current_password": PASSWORD, "new_password": new_password}
    )

    assert response.status_code == 422, response.text
    assert new_password.strip("\x00") not in response.text
