"""
Machine-readable errors.

Every response carries an `X-Request-ID` (echoed from the request when it is
well-formed, otherwise generated). `ApiError` answers with a stable `code`
next to the human-readable `detail`, so agents can branch on the code instead
of parsing text. Unhandled exceptions become a JSON 500 that carries the same
request id and are logged with their traceback.
"""
import logging
import math
import re
import uuid

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

# Only ids that are safe to echo and to put into log lines are accepted.
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class ApiError(Exception):
    """HTTP error with a machine-readable `code`, and optionally headers such as `Retry-After`."""

    def __init__(self, status_code: int, code: str, detail: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.headers = headers


def _as_text(value):
    """Replace numbers that JSON cannot express (inf, nan) by their text form, recursively."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {key: _as_text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_text(item) for item in value]
    return value


# Field names whose rejected value must never be echoed back in a 422: a client
# that sends a wrong request would otherwise get its own secret in the response
# body, where proxies, logs and browser devtools keep a copy of it. Matched as
# a suffix, so new_password and access_token are covered like password and token.
SECRET_FIELDS = ("password", "secret", "token", "token_hash")


def _is_secret(name) -> bool:
    return isinstance(name, str) and name.endswith(SECRET_FIELDS)


def _without_secrets(value):
    """A copy of an echoed body without its secret fields, at any depth."""
    if isinstance(value, dict):
        return {key: _without_secrets(item) for key, item in value.items() if not _is_secret(key)}
    if isinstance(value, (list, tuple)):
        return [_without_secrets(item) for item in value]
    return value


def _redacted(errors) -> list[dict]:
    """pydantic's error entries with the input of a secret field left out.

    An entry whose `loc` ends in a secret field loses its `input`: that is the
    secret itself. An entry that echoes a body that reaches validation as one string (a
    form post, plain text) loses its `input` as well: in one string a password
    cannot be told apart from the rest. Every other entry keeps its input as it was,
    except for the secret keys of an echoed object or list (a missing field).
    Nothing else is touched.
    """
    redacted = []
    for error in errors:
        loc = error.get("loc") or ()
        if loc and _is_secret(loc[-1]):
            error = {key: item for key, item in error.items() if key != "input"}
        elif isinstance(error.get("input"), (str, bytes)) and (
            error.get("type") == "json_invalid" or tuple(loc) == ("body",)
        ):
            # A body that reaches validation as one string (a form post, plain
            # text): a password in it cannot be told from the rest.
            error = {key: item for key, item in error.items() if key != "input"}
        elif isinstance(error.get("input"), (dict, list, tuple)):
            error = {**error, "input": _without_secrets(error["input"])}
        redacted.append(error)
    return redacted


async def validation_error_response(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 in FastAPI's usual shape, with the rejected input made writable and secrets left out.

    FastAPI's default handler echoes the rejected input as it arrived. A JSON
    literal such as 1e400 or NaN arrives as a float Python's JSON encoder may
    not write, so the 422 itself crashed into a 500. A rejected password would
    be echoed just the same, so it is dropped here.
    """
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(_as_text(_redacted(exc.errors())))})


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
                headers=exc.headers,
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
