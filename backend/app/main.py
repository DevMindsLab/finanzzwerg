import logging
from contextlib import asynccontextmanager
from functools import partial

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.body_limit import BodySizeLimitMiddleware
from app.database import SessionLocal
from app.api.errors import RequestIdMiddleware, validation_error_response
from app.api.scopes import READ_METHODS, scope_guard
from app.api.v1 import analytics, audit, auth, budgets, categories, dashboard, imports, presets, rules, tokens, transactions
from app.config import settings
from app.schemas.meta import HealthResponse
from app.services.idempotency_service import (
    HEADER,
    REPLAYED_HEADER,
    IdempotencyClaim,
    IdempotentReplay,
    hashed_body,
    idempotency_service,
    request_hash,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)


async def replayed_answer(request: Request, exc: IdempotentReplay) -> Response:
    """The stored answer of an earlier request with the same key and the same request, marked as replayed.

    Registered for `IdempotentReplay`, which the write's transaction raised instead of writing again: it is
    not an error, so it does not go through the ApiError handler. The stored status and JSON come back with
    `Idempotent-Replayed: true`; an answer that had no body (a 204) comes back without one. The request id
    is this request's own, added by the request id middleware like for any response.
    """
    headers = {REPLAYED_HEADER: "true"}
    if exc.body is None:
        return Response(status_code=exc.status_code, headers=headers)
    return JSONResponse(status_code=exc.status_code, content=exc.body, headers=headers)


class IdempotencyMiddleware:
    """The `Idempotency-Key` of an agent's write (idempotency_service): the hash of the request before the app runs, in the
    threadpool; the stored answer as soon as the last of its bytes was sent.

    Pure ASGI. A write that carries the header has its body read here as a whole and hashed (method, path
    with query string, body — a multipart body by its parts, never by its boundary, `hashed_body`), in the
    threadpool (`_hash_the_request`): the hashing is CPU work in proportion to the body's size, and the event
    loop keeps answering other requests meanwhile. The key and the hash are left on `request.state` for
    `get_auth_context`, which judges the key for an agent and ignores it for a user session. Everything else —
    no header, a read — passes through untouched, and the app then reads the body from the buffer instead of
    the server. The body limit wraps this middleware: the bytes it reads here are counted there, and a body
    over the limit is refused as before.

    The request whose transaction committed the key row ends it as soon as the last of its answer's bytes was sent
    to the server: a 2xx stores status and JSON body, a 4xx releases the key (the route refused after its
    transaction, nothing was written); anything else leaves the row as it is. Not after the app call returned:
    that awaits the background tasks (an upload's import, which can take long or die) and never returns for a
    request that died in them — the answer is out and the transaction committed by the time of the last byte,
    and a retry during a long import must replay it, not get 409. A response body ends one time; the row is
    ended exactly once. A request that was rolled back owns no row (`agent_transaction` hands the row over
    only after its commit), whatever it answered. This runs in a session of its own and off the event loop; a
    failure is logged and never shown to the client, whose answer is out already. Only what the framework
    answers inside this middleware passes here: an `ApiError` (a limit, the rate limit, the key's own refusals)
    is answered by the error middleware outside, and never ends a row.

    Innermost own middleware: its exceptions (422 of the key, 409 in progress) unwind to the error
    middleware, and the replay answer of the exception handler passes back through it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        key = request.headers.get(HEADER)
        if key is None or scope["method"] in READ_METHODS:
            await self.app(scope, receive, send)
            return

        messages: list[Message] = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] == "http.disconnect" or not message.get("more_body", False):
                break
        request.state.idempotency_key = key
        chunks = [message.get("body", b"") for message in messages if message["type"] == "http.request"]
        # The hashing is CPU work in proportion to the body's size (tens of milliseconds for a large upload): off the
        # event loop, which keeps answering other requests meanwhile.
        request.state.idempotency_hash = await run_in_threadpool(
            _hash_the_request,
            scope["method"],
            scope["path"],
            scope["query_string"],
            request.headers.get("content-type"),
            chunks,
        )
        buffered = list(messages)
        status: int | None = None
        body = bytearray()
        ended = False

        async def buffered_receive() -> Message:
            """The body as it arrived, once; from then on whatever the server says (a disconnect)."""
            if buffered:
                return buffered.pop(0)
            return await receive()

        async def capturing_send(message: Message) -> None:
            nonlocal status, ended
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                # The answer is out — its last bytes went to the server —, so the key row is ended here and now: the
                # route's transaction committed before the answer, and what the app still does after this point (the
                # background import of an upload, which can take long or die) must not hold the stored answer back.
                # Exactly once: a response body ends one time, and `ended` keeps the call after the app returned from
                # repeating it.
                ended = True
                await self._end_the_key(request, status, bytes(body))

        await self.app(scope, buffered_receive, capturing_send)
        if not ended:
            await self._end_the_key(request, status, bytes(body))

    async def _end_the_key(self, request: Request, status: int | None, body: bytes) -> None:
        """Store the answer of the request that owns the key row, or release the key on a refusal."""
        ctx = getattr(request.state, "auth", None)
        claim = None if ctx is None else ctx.idempotency
        if claim is None or claim.row_id is None or status is None:
            return
        if 200 <= status < 300:
            end, verb = partial(idempotency_service.store, status_code=status, body=body), "stored"
        elif 400 <= status < 500:
            end, verb = idempotency_service.release, "released"
        else:
            return
        try:
            await run_in_threadpool(_end_the_key, end, claim)
        except Exception:
            logger.exception(
                "The answer of %s %s (request id %s) could not be %s for its Idempotency-Key",
                request.method,
                request.url.path,
                request.state.request_id,
                verb,
            )


def _hash_the_request(method: str, path: str, query: bytes, content_type: str | None, chunks: list[bytes]) -> str:
    """The hash of a keyed write: the body's chunks joined, a multipart body parsed into its parts, the bytes built
    and sha256'd (`request_hash`, `hashed_body`). Pure, and CPU work in proportion to the body's size, so the middleware
    runs it in the threadpool."""
    return request_hash(method, path, query, hashed_body(content_type, b"".join(chunks)))


def _end_the_key(end, claim: IdempotencyClaim) -> None:
    """In the threadpool, with a session of its own: the request's session is closed by then."""
    with SessionLocal() as session:
        end(session, claim)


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

# A replayed write answers the stored result of its first run: not an error, so not the ApiError handler.
app.add_exception_handler(IdempotentReplay, replayed_answer)

# ── Idempotency-Key of an agent's write (innermost own middleware: it reads the body through the body limit) ──
app.add_middleware(IdempotencyMiddleware)

# ── Request body size (around the idempotency middleware, so the body it buffers is counted; its 413 keeps the other headers) ──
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


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["meta"],
    summary="Report that the API is up",
    operation_id="health_check",
)
def health() -> HealthResponse:
    return HealthResponse(status="ok", version="0.3.1")
