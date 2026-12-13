"""Scope guard: user sessions pass, agent tokens are held to their scopes."""
import re

from fastapi import Depends, HTTPException, Request, status
from starlette.routing import get_route_path

from app.api.deps import AuthContext, get_auth_context

NEVER_FOR_AGENTS = ("/api/v1/auth", "/api/v1/tokens", "/api/v1/audit")
# Closed to agents for the named methods only, whatever the scopes: clearing the
# import history, and the default preset however it is changed (reading it stays
# a read). Matched with fullmatch against the routed path, with concrete ids;
# WRITE means every method that is not a read.
NEVER_FOR_AGENTS_BY_METHOD = (
    ("DELETE", re.compile(r"/api/v1/imports/")),
    ("WRITE", re.compile(r"/api/v1/presets/default")),
    ("WRITE", re.compile(r"/api/v1/presets/[^/]+/set-default")),
)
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


def _never_for_agent(method: str, path: str) -> bool:
    """Whether `NEVER_FOR_AGENTS_BY_METHOD` names this method and path; "WRITE" is every method but a read."""
    is_read = method in READ_METHODS
    return any(
        (method == methods or (methods == "WRITE" and not is_read)) and target.fullmatch(path)
        for methods, target in NEVER_FOR_AGENTS_BY_METHOD
    )


def scope_guard(request: Request, ctx: AuthContext = Depends(get_auth_context)) -> None:
    """Users pass; agents need `read` for reads and the resource scope for writes."""
    if ctx.actor == "user":
        return
    # The routed path, without a root_path the reverse proxy adds to request.url.path.
    path = get_route_path(request.scope)
    if path.startswith(NEVER_FOR_AGENTS) or _never_for_agent(request.method, path):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_FOR_AGENTS)
    if request.method in READ_METHODS:
        required = "read"
    else:
        required = next((scope for prefix, scope in SCOPE_BY_PREFIX if path.startswith(prefix)), None)
        if required is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_FOR_AGENTS)
    if not ctx.has(required):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Token lacks scope '{required}'.")
