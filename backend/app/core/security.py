"""
JWT creation / verification and password hashing.
"""

from datetime import datetime, timedelta, timezone

import jwt
from passlib.context import CryptContext

from app.config import settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

ALGORITHM = "HS256"


def hash_password(plain: str) -> str:
    return pwd_context.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """False for a wrong password, and for one bcrypt cannot check (a NUL byte, more than 72 bytes)."""
    try:
        return pwd_context.verify(plain, hashed)
    except ValueError:
        # passlib's PasswordValueError / PasswordSizeError: nothing was compared,
        # so the password is simply not the right one.
        return False


def create_access_token(user_id: int) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=settings.ACCESS_TOKEN_EXPIRE_DAYS)
    payload = {"sub": str(user_id), "exp": expire}
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> int | None:
    """Return user_id from a valid token, or None if invalid/expired."""
    try:
        # `require` refuses tokens without expiry: the app always issues one, so a
        # token that never expires is not a session it created.
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
        sub = payload.get("sub")
        return int(sub) if sub is not None else None
    except (jwt.PyJWTError, ValueError):
        # PyJWTError covers every refusal (expired, forged, malformed, missing
        # required claims). ValueError covers a `sub` that is not an integer.
        return None
