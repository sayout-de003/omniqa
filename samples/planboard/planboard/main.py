import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import api, db, pages
from .auth import LoginRequired
from .work import WorkError

HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    yield


app = FastAPI(title="Planboard", version="3.1.0", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.include_router(api.router)
app.include_router(pages.router)


@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in HEADERS.items():
        response.headers.setdefault(name, value)
    return response


def _error(request: Request, status: int, message: str, detail=None, extra: dict | None = None):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": detail or message}, status, extra)
    return pages.templates.TemplateResponse(request, "error.html", {"status": status, "message": message}, status)


@app.exception_handler(LoginRequired)
def login_required(request: Request, _e: LoginRequired):
    return RedirectResponse("/login", 303)


@app.exception_handler(WorkError)
def work_error(request: Request, e: WorkError):
    return _error(request, e.status, str(e))


@app.exception_handler(StarletteHTTPException)
def http_error(request: Request, e: StarletteHTTPException):
    message = "We could not find that page." if e.detail == "Not Found" else str(e.detail)
    return _error(request, e.status_code, message, extra=e.headers)


@app.exception_handler(RequestValidationError)
def validation_error(request: Request, e: RequestValidationError):
    detail = [{"loc": list(x["loc"]), "msg": x["msg"], "type": x["type"]} for x in e.errors()]
    return _error(request, 422, "Some of the values are not valid.", detail)


@app.exception_handler(Exception)
def server_error(request: Request, _e: Exception):
    return _error(request, 500, "Something went wrong.")


@app.post("/__test__/reset", include_in_schema=False, status_code=204)
def reset(request: Request) -> None:
    expected = os.environ.get("PLANBOARD_TEST_TOKEN", "")
    if not expected or not hmac.compare_digest(request.headers.get("x-test-token", ""), expected):
        raise HTTPException(404, "Not Found")
    db.reset()
