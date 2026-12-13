"""Scope guard: user sessions pass, agent tokens are held to their scopes."""
from fastapi import Depends, HTTPException, Request, status
from starlette.routing import get_route_path

from app.api.deps import AuthContext, get_auth_context

NEVER_FOR_AGENTS = ("/api/v1/auth", "/api/v1/tokens", "/api/v1/audit")
SCOPE_BY_PREFIX = (
    ("/api/v1/proposals", "propose"),
    ("/api/v1/transactions", "write:transactions"),
    ("/api/v1/rules", "write:rules"),
    ("/api/v1/categories", "write:categories"),
    ("/api/v1/budgets", "write:budgets"),
    ("/api/v1/imports", "write:imports"),
    ("/api/v1/presets", "write:imports"),
)
READ_METHODS = ("GET", "HEAD", "OPTIONS")
NOT_FOR_AGENTS = "Not allowed with an agent token."


def scope_guard(request: Request, ctx: AuthContext = Depends(get_auth_context)) -> None:
    """Users pass; agents need `read` for reads and the resource scope for writes."""
    if ctx.actor == "user":
        return
    # The routed path, without a root_path the reverse proxy adds to request.url.path.
    path = get_route_path(request.scope)
    if path.startswith(NEVER_FOR_AGENTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_FOR_AGENTS)
    if request.method in READ_METHODS:
        required = "read"
    else:
        required = next((scope for prefix, scope in SCOPE_BY_PREFIX if path.startswith(prefix)), None)
        if required is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_FOR_AGENTS)
    if not ctx.has(required):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Token lacks scope '{required}'.")
