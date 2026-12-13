from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import DB, CurrentUser
from app.api.scopes import scope_guard
from app.core.security import create_access_token
from app.core.seeder import seed_default_categories
from app.models.user import User
from app.schemas.auth import AccountDeleteRequest, TokenResponse, UserLogin, UserProfileUpdate, UserRegister, UserResponse
from app.services.auth_service import auth_service

router = APIRouter()


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new account",
    operation_id="auth_register",
)
def register(data: UserRegister, db: Session = DB):
    if auth_service.get_by_email(db, data.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )
    user = auth_service.register(db, data)
    # Seed default categories for the new user
    seed_default_categories(db, user.id)
    token = create_access_token(user.id)
    return TokenResponse(access_token=token, user=UserResponse.model_validate(user))


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Log in and get an access token",
    operation_id="auth_login",
)
def login(data: UserLogin, db: Session = DB):
    user = auth_service.authenticate(db, data.email, data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    token = create_access_token(user.id)
    return TokenResponse(access_token=token, user=UserResponse.model_validate(user))


@router.get(
    "/me",
    response_model=UserResponse,
    dependencies=[Depends(scope_guard)],
    summary="Show the signed-in user",
    operation_id="auth_me",
)
def me(current_user: User = CurrentUser):
    return current_user


@router.patch(
    "/me",
    response_model=UserResponse,
    dependencies=[Depends(scope_guard)],
    summary="Update the signed-in user's email or password",
    operation_id="auth_update_me",
)
def update_me(data: UserProfileUpdate, db: Session = DB, current_user: User = CurrentUser):
    updated, error = auth_service.update_profile(db, current_user, data)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    return updated


@router.delete(
    "/me",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(scope_guard)],
    summary="Delete the account with all its data",
    operation_id="auth_delete_me",
)
def delete_me(data: AccountDeleteRequest, db: Session = DB, current_user: User = CurrentUser):
    error = auth_service.delete_account(db, current_user, data.password)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
