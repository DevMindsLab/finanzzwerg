from collections.abc import Generator

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.security import decode_access_token
from app.database import SessionLocal
from app.models.user import User
from app.services.category_service import category_service

_bearer = HTTPBearer()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_owned_category(db: Session, category_id: int, user_id: int) -> None:
    """Guard for requests that embed a category_id.

    A category of another user answers exactly like a missing one (404), so the
    check neither leaks existence nor lets foreign references into rules,
    budgets or transactions.
    """
    if not category_service.get_by_id(db, category_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found.")


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    token = credentials.credentials
    user_id = decode_access_token(token)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    from app.services.auth_service import auth_service
    user = auth_service.get_by_id(db, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


# Convenience dependency annotations
DB = Depends(get_db)
CurrentUser = Depends(get_current_user)
