"""One error schema for the whole API: {"error": {"code", "message", "details", "request_id"}}."""

from typing import Any


class AppError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, code: str | None = None, details: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code or self.code
        self.details = details


class Unauthenticated(AppError):
    status, code = 401, "unauthenticated"


class LimitExceeded(AppError):
    status, code = 402, "limit_exceeded"


class Forbidden(AppError):
    status, code = 403, "forbidden"


class NotFound(AppError):
    """Also used for another tenant's records, so that their existence is not disclosed."""

    status, code = 404, "not_found"


class Conflict(AppError):
    status, code = 409, "conflict"


class Invalid(AppError):
    status, code = 422, "invalid"


class RateLimited(AppError):
    status, code = 429, "rate_limited"


class Unavailable(AppError):
    status, code = 503, "unavailable"
