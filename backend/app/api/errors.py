"""
Machine-readable errors.

Every response carries an `X-Request-ID` (echoed from the request when it is
well-formed, otherwise generated). `ApiError` answers with a stable `code`
next to the human-readable `detail`, so agents can branch on the code instead
of parsing text. Unhandled exceptions become a JSON 500 that carries the same
request id and are logged with their traceback.
"""
import logging
import re
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

# Only ids that are safe to echo and to put into log lines are accepted.
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class ApiError(Exception):
    """HTTP error with a machine-readable `code`."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def request_id_from(request: Request) -> str:
    candidate = request.headers.get("X-Request-ID", "")
    return candidate if _REQUEST_ID_PATTERN.match(candidate) else uuid.uuid4().hex


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = request_id_from(request)
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        except ApiError as exc:
            response = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail, "code": exc.code, "request_id": request_id},
            )
        except Exception:
            logger.exception(
                "Unhandled error in %s %s (request_id %s)", request.method, request.url.path, request_id
            )
            response = JSONResponse(
                status_code=500,
                content={"detail": "Internal Server Error.", "code": "internal_error", "request_id": request_id},
            )
        response.headers["X-Request-ID"] = request_id
        return response
