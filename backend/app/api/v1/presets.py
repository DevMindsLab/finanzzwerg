from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context
from app.models.csv_preset import CSVPreset
from app.models.user import User
from app.schemas.import_job import CSVPresetCreate, CSVPresetResponse, CSVPresetUpdate
from app.services.agent_writes import agent_token, agent_transaction, audit_rows, capture_preset
from app.services.limits_service import check_daily_writes, check_delete
from app.services.preset_service import preset_service

router = APIRouter()


def _owned_preset(db: Session, preset_id: int, user_id: int) -> CSVPreset:
    """The user's preset, or 404. An agent's request calls this inside its transaction (agent_writes): the row it
    gets is the one committed when the write is serialized, not one read before the request waited for the lock."""
    preset = preset_service.get_by_id(db, preset_id, user_id)
    if not preset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found.")
    return preset


def _refuse_taken_name(db: Session, data: CSVPresetUpdate, preset: CSVPreset, user_id: int) -> None:
    """Another of the user's presets carries the new name already."""
    if data.name and data.name != preset.name and preset_service.get_by_name(db, data.name, user_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A preset named '{data.name}' already exists.",
        )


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
    if ctx.actor == "user":
        preset = _owned_preset(db, preset_id, ctx.user.id)
        _refuse_taken_name(db, data, preset, ctx.user.id)
        return preset_service.update(db, preset, data)
    with agent_transaction(db, ctx) as session:
        preset = _owned_preset(session, preset_id, ctx.user.id)
        _refuse_taken_name(session, data, preset, ctx.user.id)
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
        before = capture_preset(preset)
        updated = preset_service.update(session, preset, data)
        after = capture_preset(updated)
        # Nothing changed, so there is nothing to record.
        if after != before:
            audit_rows(session, ctx, request, "preset.update", "preset", [(preset_id, before, after)])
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
    if ctx.actor == "user":
        preset_service.delete(db, _owned_preset(db, preset_id, ctx.user.id))
        return
    with agent_transaction(db, ctx) as session:
        preset = _owned_preset(session, preset_id, ctx.user.id)
        token = agent_token(session, ctx)
        check_delete(token)
        check_daily_writes(session, ctx.token_id, token, 1)
        before = capture_preset(preset)
        preset_service.delete(session, preset)
        audit_rows(session, ctx, request, "preset.delete", "preset", [(preset_id, before, None)])
