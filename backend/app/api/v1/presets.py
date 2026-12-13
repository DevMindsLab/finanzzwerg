from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context
from app.models.user import User
from app.schemas.import_job import CSVPresetCreate, CSVPresetResponse, CSVPresetUpdate
from app.services.agent_writes import agent_token, agent_transaction, audit_rows, capture_preset
from app.services.limits_service import check_daily_writes, check_delete
from app.services.preset_service import preset_service

router = APIRouter()


@router.get("/", response_model=list[CSVPresetResponse], summary="List the CSV presets", operation_id="presets_list")
def list_presets(db: Session = DB, current_user: User = CurrentUser):
    return preset_service.get_all(db, current_user.id)


@router.post(
    "/",
    response_model=CSVPresetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a CSV preset",
    operation_id="presets_create",
)
def create_preset(
    data: CSVPresetCreate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if preset_service.get_by_name(db, data.name, ctx.user.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A preset named '{data.name}' already exists.",
        )
    if ctx.actor == "user":
        return preset_service.create(db, data, ctx.user.id)
    with agent_transaction(db, ctx) as session:
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
        preset = preset_service.create(session, data, ctx.user.id)
        audit_rows(session, ctx, request, "preset.create", "preset", [(preset.id, None, capture_preset(preset))])
    return preset


@router.put(
    "/{preset_id}",
    response_model=CSVPresetResponse,
    summary="Update a CSV preset",
    operation_id="presets_update",
)
def update_preset(
    preset_id: int,
    data: CSVPresetUpdate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    preset = preset_service.get_by_id(db, preset_id, ctx.user.id)
    if not preset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found.")
    if data.name and data.name != preset.name:
        existing = preset_service.get_by_name(db, data.name, ctx.user.id)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A preset named '{data.name}' already exists.",
            )
    if ctx.actor == "user":
        return preset_service.update(db, preset, data)
    with agent_transaction(db, ctx) as session:
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
        before = capture_preset(preset)
        updated = preset_service.update(session, preset, data)
        audit_rows(session, ctx, request, "preset.update", "preset", [(preset_id, before, capture_preset(updated))])
    return updated


@router.post(
    "/{preset_id}/set-default",
    response_model=CSVPresetResponse,
    summary="Make a CSV preset the default",
    operation_id="presets_set_default",
)
def set_default_preset(preset_id: int, db: Session = DB, current_user: User = CurrentUser):
    preset = preset_service.get_by_id(db, preset_id, current_user.id)
    if not preset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found.")
    return preset_service.set_default(db, preset, current_user.id)


@router.delete(
    "/default",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove the default CSV preset",
    operation_id="presets_clear_default",
)
def clear_default_preset(db: Session = DB, current_user: User = CurrentUser):
    preset_service.clear_default(db, current_user.id)


@router.delete(
    "/{preset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a CSV preset",
    operation_id="presets_delete",
)
def delete_preset(preset_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    preset = preset_service.get_by_id(db, preset_id, ctx.user.id)
    if not preset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found.")
    if ctx.actor == "user":
        preset_service.delete(db, preset)
        return
    with agent_transaction(db, ctx) as session:
        token = agent_token(session, ctx)
        check_delete(token)
        check_daily_writes(session, ctx.token_id, token, 1)
        before = capture_preset(preset)
        preset_service.delete(session, preset)
        audit_rows(session, ctx, request, "preset.delete", "preset", [(preset_id, before, None)])
