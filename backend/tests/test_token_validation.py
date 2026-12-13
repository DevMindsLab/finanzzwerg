"""Expired, forged and malformed tokens are refused the same way, whoever signs the tokens."""
import base64
import hashlib
import hmac
import json
import time

from app.config import settings

from helpers import API, auth

FORGED_KEY = "not-the-signing-key"


def _hs256_token(payload: dict, key: str) -> str:
    """Sign a JWT by hand, so the test does not depend on the app's JWT library."""
    def b64(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    signing_input = b64(b'{"alg":"HS256","typ":"JWT"}') + b"." + b64(json.dumps(payload).encode())
    signature = hmac.new(key.encode(), signing_input, hashlib.sha256).digest()
    return f"{signing_input.decode()}.{b64(signature).decode()}"


def _me(client, token: str):
    return client.get(f"{API}/auth/me", headers=auth(token))


def test_token_signed_with_the_app_key_is_accepted(client, make_user):
    email, token = make_user()

    response = _me(client, token)

    assert response.status_code == 200
    assert response.json()["email"] == email


def test_expired_token_is_401_even_for_an_existing_user(client, make_user):
    _, _ = make_user()
    token = _hs256_token({"sub": "1", "exp": int(time.time()) - 60}, settings.SECRET_KEY)

    response = _me(client, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired token."


def test_token_signed_with_another_key_is_401(client):
    token = _hs256_token({"sub": "1", "exp": int(time.time()) + 600}, FORGED_KEY)

    response = _me(client, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired token."


def test_malformed_token_is_401(client):
    response = _me(client, "not.a.token")

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired token."


def test_token_without_expiry_is_401(client, make_user):
    # Even when signed with the real key, a token that never expires is refused:
    # the app always issues an expiry, so a missing one is not a session it made.
    make_user()
    token = _hs256_token({"sub": "1"}, settings.SECRET_KEY)

    response = _me(client, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired token."
