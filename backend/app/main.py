import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.api.body_limit import BodySizeLimitMiddleware
from app.api.errors import RequestIdMiddleware, validation_error_response
from app.api.scopes import scope_guard
from app.api.v1 import analytics, audit, auth, budgets, categories, dashboard, imports, presets, rules, tokens, transactions
from app.config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Finanzzwerg API...")
    yield
    logger.info("Shutting down Finanzzwerg API.")


app = FastAPI(
    title="Finanzzwerg API",
    description="Self-hosted personal finance management — privacy-first.",
    version="0.3.1",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

# Rejected input is echoed in the usual 422 shape, but numbers JSON cannot
# express (inf, nan) become text instead of crashing the 422 into a 500.
app.add_exception_handler(RequestValidationError, validation_error_response)

# ── Request body size (innermost own middleware, so its 413 keeps the other headers) ──
app.add_middleware(BodySizeLimitMiddleware)

# ── Request ids and error bodies (inside CORS, so error responses keep the CORS headers) ──
app.add_middleware(RequestIdMiddleware)

# ── CORS ──────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────────────────────────
# Every router but auth runs behind the scope guard (users pass, agent tokens
# are checked per path). The auth router keeps register/login free of any
# credential check; its protected /me routes carry the guard themselves.
PREFIX = "/api/v1"
GUARD = [Depends(scope_guard)]

app.include_router(auth.router,         prefix=f"{PREFIX}/auth",         tags=["auth"])
app.include_router(transactions.router, prefix=f"{PREFIX}/transactions", tags=["transactions"], dependencies=GUARD)
app.include_router(categories.router,   prefix=f"{PREFIX}/categories",   tags=["categories"],   dependencies=GUARD)
app.include_router(rules.router,        prefix=f"{PREFIX}/rules",        tags=["rules"],        dependencies=GUARD)
app.include_router(imports.router,      prefix=f"{PREFIX}/imports",      tags=["imports"],      dependencies=GUARD)
app.include_router(presets.router,      prefix=f"{PREFIX}/presets",      tags=["presets"],      dependencies=GUARD)
app.include_router(budgets.router,      prefix=f"{PREFIX}/budgets",      tags=["budgets"],      dependencies=GUARD)
app.include_router(dashboard.router,    prefix=f"{PREFIX}/dashboard",    tags=["dashboard"],    dependencies=GUARD)
app.include_router(analytics.router,    prefix=f"{PREFIX}/analytics",    tags=["analytics"],    dependencies=GUARD)
app.include_router(audit.router,        prefix=f"{PREFIX}/audit",        tags=["audit"],        dependencies=GUARD)
app.include_router(tokens.router,       prefix=f"{PREFIX}/tokens",       tags=["tokens"],       dependencies=GUARD)


# ── Reserved prefixes ────────────────────────────────────────────────────────
# The token management and audit routers arrive in later tasks. Until then a
# guarded fallback keeps the scope guard in charge of these paths, so an agent
# token already answers 403 where everybody else gets the usual 404.
def _not_implemented(reserved_path: str = "") -> None:
    raise HTTPException(status_code=404)


for _prefix in ("/api/v1/tokens", "/api/v1/audit"):
    for _path in (_prefix, f"{_prefix}/{{reserved_path:path}}"):
        app.add_api_route(
            _path,
            _not_implemented,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            include_in_schema=False,
            dependencies=[Depends(scope_guard)],
        )


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok", "version": "0.3.1"}
