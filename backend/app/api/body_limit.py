"""Request body size limit that holds while the body arrives.

`BodySizeLimitMiddleware` counts the bytes of a request body as they are read.
Without it Starlette's multipart parser spools the whole body to a temporary file
before the endpoint gets a chance to reject the upload.
"""
from starlette import status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

_BODY_ALLOWANCE_BYTES = 1024 * 1024


class RequestBodyTooLarge(BaseException):
    """Raised from the wrapped receive once the body has exceeded the limit.

    Not an ``Exception``: FastAPI turns any ``Exception`` raised while it parses
    the body into a 400, and this one has to unwind up to the middleware.
    """


class BodySizeLimitMiddleware:
    """Answers 413 as soon as a request body exceeds the upload limit plus an allowance.

    Pure ASGI, so the limit is enforced while the bytes arrive and not after a
    parser has buffered them. The limit is read per request, so changing the
    setting takes effect without rebuilding the middleware stack.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Every method, not only POST/PUT/PATCH: FastAPI buffers a body before
        # the endpoint's dependencies run (DELETE /auth/me takes JSON and would
        # otherwise be readable unauthenticated). Bytes are only counted when
        # the app calls receive, so a request without a body pays nothing.

        limit_mb = settings.MAX_UPLOAD_SIZE_MB
        max_bytes = limit_mb * 1024 * 1024 + _BODY_ALLOWANCE_BYTES
        received = 0
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_bytes:
                    raise RequestBodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except RequestBodyTooLarge:
            if response_started:
                # A second response start would break the ASGI protocol; let the
                # server handle it like any other aborted request.
                raise
            response = JSONResponse(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                content={"detail": f"Request body exceeds the {limit_mb} MB limit."},
            )
            await response(scope, receive, send)
