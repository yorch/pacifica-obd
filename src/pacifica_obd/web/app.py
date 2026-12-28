"""FastAPI application factory for the pacifica-obd web UI.

Responsibilities kept here (so the route modules stay thin):

* the async↔worker wiring — ``app.state.worker`` is the only thing that ever
  touches the adapter;
* the **guard middleware**: Host validation (DNS-rebinding), bearer-token auth
  (optional), same-origin checks plus the ``X-Pacifica-Request`` header on every
  request that is not a plain read, and security headers including a strict CSP. No
  CORS middleware is ever added, so the app is same-origin only;
* the **error envelope** handlers;
* the static mount (build-free front end served straight from the source tree).

Read-only is structural: :data:`READ_ONLY` is a constant, ``app.state.read_only``
is set True, and no write route exists to be disabled.
"""

from __future__ import annotations

import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from pacifica_obd.capture import tool_version
from pacifica_obd.diag_session import HOLD_LIMIT_S
from pacifica_obd.store import Store, db_path
from pacifica_obd.web import errors
from pacifica_obd.web.bus import BusWorker
from pacifica_obd.web.confirm import ConfirmTokenStore
from pacifica_obd.web.deps import build_worker
from pacifica_obd.web.reports import ReportRegistry
from pacifica_obd.security import SecurityLeaseStore
from pacifica_obd.web.settings import Settings

STATIC_DIR = Path(__file__).parent / "static"

# The safe default. A server started with --allow-writes sets
# ``app.state.read_only = False``; the routes are then registered. This constant
# stays True so an accidental import cannot enable writes.
READ_ONLY = True

_CSP = (
    "default-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "style-src 'self'; script-src 'self'; font-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# Report HTML is a self-contained, JS-free document meant for an iframe/new tab.
_REPORT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
)


def _hostname(header: str | None) -> str:
    """Strip the port from a Host header, handling ``[::1]:8765``."""
    if not header:
        return ""
    header = header.strip()
    if header.startswith("["):
        end = header.find("]")
        return header[1:end].lower() if end != -1 else header.lower()
    return header.rsplit(":", 1)[0].lower() if ":" in header else header.lower()


def _envelope(exc: errors.ApiError, redact) -> JSONResponse:
    return JSONResponse(exc.envelope(redact=redact), status_code=exc.http_status)


def _report_document_path(path: str) -> bool:
    """Report documents are addressed by an unguessable 128-bit id, not by token.

    A browser cannot send an ``Authorization`` header on an iframe/anchor
    navigation, so the review HTML and its downloads rely on the report id being
    an unguessable capability (plus loopback-only binding, the Host/Origin checks,
    and ``Referrer-Policy: no-referrer``). Everything that can *act* still needs
    the token; only reading one already-generated report does not.
    """
    parts = path.strip("/").split("/")
    if len(parts) < 4 or parts[0] != "api" or parts[1] != "reports":
        return False
    report_id, action = parts[2], parts[3]
    if not re.fullmatch(r"[0-9a-f]{32}", report_id):
        return False
    return action in ("html", "zip") or (action == "download" and len(parts) == 5)


def _refusal(request: Request, settings: Settings) -> errors.ApiError | None:
    """Why this request may not reach a route, or None if it may."""
    path = request.url.path
    headers = request.headers
    if not settings.allow_remote \
            and _hostname(headers.get("host")) not in ("127.0.0.1", "localhost", "::1"):
        return errors.ApiError(
            "foreign_host", "auth", "Host header is not a loopback address", http_status=403,
            status="rejected", detail={"hint": "bind 127.0.0.1; use --allow-remote to relax"})
    if not path.startswith("/api"):
        return None
    # Some GETs talk to the car or to a paid provider, and any page can make a browser
    # send a GET. Browsers name the requesting site; other clients leave this out.
    if headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        return errors.ApiError("cross_site", "auth", "request from another site refused",
                               http_status=403, status="rejected")
    if settings.auth_required and not _report_document_path(path):
        header = headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        # Bytes: compare_digest raises on non-ASCII text. Header text is latin-1.
        if not secrets.compare_digest(token.encode("latin-1", "replace"),
                                      (settings.token or "").encode("utf-8")):
            return errors.ApiError("auth_required", "auth", "missing or invalid bearer token",
                                   status="rejected")
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = headers.get("origin")
    if origin and not settings.origin_allowed(origin, headers.get("host")):
        return errors.ApiError("bad_origin", "auth", "cross-origin request refused",
                               http_status=403, status="rejected", detail={"origin": origin})
    # A form on another page cannot set a custom header, so requiring one on every
    # change is a second, independent check.
    if headers.get("x-pacifica-request") != "1":
        return errors.ApiError(
            "missing_request_header", "auth",
            "this operation requires the X-Pacifica-Request header", http_status=403,
            status="rejected")
    return None


def _ai_redactor():
    """A redactor that knows the configured key literals (read lazily)."""
    def _redact(value):
        text = "" if value is None else str(value)
        try:
            from pacifica_obd.web.ai.keys import KeyStore, redact_text

            store = KeyStore()
            return redact_text(text, store.literals())
        except Exception:  # noqa: BLE001 - redaction must never raise
            return text

    return _redact


def create_app(settings: Settings | None = None, *, worker: BusWorker | None = None) -> FastAPI:
    settings = settings or Settings()
    if settings.demo and not os.environ.get("PACIFICA_OBD_HOME"):
        # The launcher isolates every demo. This covers a direct caller that did not
        # choose a folder: demo data must never end up in the user's own history.
        from pacifica_obd.web.demo import isolate_data

        isolate_data()
    # Scrub key-shaped material from every log record before it can be emitted.
    try:
        from pacifica_obd.web.ai.keys import install_logging_filter

        install_logging_filter()
    except Exception:  # noqa: BLE001 - redaction setup must never break startup
        pass
    token_redact = errors.redactor(settings.token)
    ai_redact = _ai_redactor()

    def redact(value):
        return ai_redact(token_redact(value))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not app.state.worker.running:
            app.state.worker.start()
        try:
            yield
        finally:
            app.state.worker.stop()
            if settings.demo:
                from pacifica_obd.web.demo import discard_data

                discard_data()

    app = FastAPI(
        title="pacifica-obd web",
        version=tool_version(),
        docs_url=None,  # Swagger UI loads from a CDN, which the CSP rightly blocks
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.read_only = bool(settings.read_only)
    app.state.reports = ReportRegistry()
    app.state.security = SecurityLeaseStore(ttl_s=HOLD_LIMIT_S)
    app.state.confirm = ConfirmTokenStore(ttl_s=120.0)
    app.state.ai_rate_limiter = None  # created lazily by the AI routes

    if worker is None:
        worker = build_worker(settings)
    app.state.worker = worker

    if settings.demo:
        from pacifica_obd.web.demo import seed_store

        seed_store(worker.store())
    elif db_path().exists():
        # Opened once for writing, so that a database of an older version is brought up
        # to date before the read-only screens use it.
        Store().close()

    # The worker is started eagerly so a non-lifespan ASGI test client still has
    # one; the lifespan handler is idempotent.
    worker.start()

    # -- guard middleware --------------------------------------------------
    @app.middleware("http")
    async def guard(request: Request, call_next):
        refusal = _refusal(request, request.app.state.settings)
        response = _envelope(refusal, redact) if refusal else await call_next(request)
        path = request.url.path
        is_report_html = path.endswith("/html") and "/reports/" in path
        response.headers["Content-Security-Policy"] = _REPORT_CSP if is_report_html else _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        options = "SAMEORIGIN" if is_report_html else "DENY"
        response.headers["X-Frame-Options"] = options
        return response

    # -- error envelope ----------------------------------------------------
    @app.exception_handler(errors.ApiError)
    async def _api_error(request: Request, exc: errors.ApiError):
        return _envelope(exc, redact)

    from pacifica_obd.web.ai.keys import KeyStoreError

    @app.exception_handler(KeyStoreError)
    async def _key_store_error(request: Request, exc: KeyStoreError):
        # Something the user can fix (file permissions), not a server fault.
        return _envelope(errors.ApiError("key_store", "validation", str(exc),
                                         http_status=409), redact)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # Pydantic's raw errors embed the submitted `input` (which may be a key or
        # a password), so only the safe loc/msg/type fields are surfaced.
        safe = [{"loc": [str(part) for part in error.get("loc", ())],
                 "msg": str(error.get("msg", "")),
                 "type": str(error.get("type", ""))}
                for error in exc.errors()[:8]]
        api = errors.ApiError(
            "bad_request", "validation", "request did not match the expected shape",
            status="rejected", detail={"errors": safe},
        )
        return _envelope(api, redact)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        kind = "not_found" if exc.status_code == 404 else "internal"
        code = "not_found" if exc.status_code == 404 else "http_error"
        api = errors.ApiError(code, kind, str(exc.detail), http_status=exc.status_code)
        return _envelope(api, redact)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        api = errors.from_exception(exc)
        if api.http_status >= 500:
            api = errors.ApiError("internal", "internal", redact(str(exc)),
                                  http_status=api.http_status)
        return _envelope(api, redact)

    # -- routers -----------------------------------------------------------
    from pacifica_obd.web.routes import battery as battery_routes
    from pacifica_obd.web.routes import db as db_routes
    from pacifica_obd.web.routes import live as live_routes
    from pacifica_obd.web.routes import obd as obd_routes
    from pacifica_obd.web.routes import raw as raw_routes
    from pacifica_obd.web.routes import repairs as repair_routes
    from pacifica_obd.web.routes import reports as report_routes
    from pacifica_obd.web.routes import security as security_routes
    from pacifica_obd.web.routes import settings as settings_routes
    from pacifica_obd.web.routes import system as system_routes
    from pacifica_obd.web.routes import uds as uds_routes
    from pacifica_obd.web.routes import writes as write_routes
    from pacifica_obd.web.routes import ai as ai_routes

    app.include_router(system_routes.router, prefix="/api")
    app.include_router(obd_routes.router, prefix="/api")
    app.include_router(live_routes.router, prefix="/api")
    app.include_router(uds_routes.router, prefix="/api")
    # The HV battery screen is reads + a local preset file; no bus write exists.
    app.include_router(battery_routes.router, prefix="/api")
    app.include_router(db_routes.router, prefix="/api")
    app.include_router(report_routes.router, prefix="/api")
    app.include_router(repair_routes.router, prefix="/api")
    app.include_router(settings_routes.router, prefix="/api")
    app.include_router(ai_routes.router, prefix="/api")
    # Security explain/seed/preview are reads of the bus; always available.
    app.include_router(security_routes.router, prefix="/api")
    # The raw console is always available; its confirm tier is refused in read-only
    # mode. Registering the refusal *before* the router means FastAPI matches it
    # first, so the read tier keeps working while the confirm tier cannot be
    # reached at all (structural, not a check inside the handler).
    if settings.read_only:
        @app.post("/api/raw/confirm", include_in_schema=False)
        async def _raw_confirm_disabled():
            raise errors.readonly(
                "the raw confirm tier is disabled: restart with --allow-writes to "
                "enable it; read-tier commands still work"
            )

    app.include_router(raw_routes.router, prefix="/api")

    if settings.read_only:
        # Read-only: the write routes are not registered at all. A stray request
        # still gets a documented 403 rather than a bare 405/404.
        _write_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

        @app.api_route("/api/writes/{rest:path}", methods=_write_methods,
                       include_in_schema=False)
        async def _writes_disabled(rest: str):
            raise errors.readonly(
                "the write surface is disabled: restart with --allow-writes to enable it"
            )

        @app.api_route("/api/security/unlock", methods=_write_methods,
                       include_in_schema=False)
        async def _unlock_disabled():
            raise errors.readonly(
                "0x27 unlock is disabled: restart with --allow-writes to enable it"
            )
    else:
        app.include_router(security_routes.unlock_router, prefix="/api")
        app.include_router(write_routes.router, prefix="/api")
        app.include_router(repair_routes.clear_router, prefix="/api")

    # Any unmatched /api path is a documented 404 envelope, for every method: the
    # static mount below would otherwise answer a stray POST with a bare 405.
    @app.api_route("/api/{rest:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                   include_in_schema=False)
    async def _api_not_found(rest: str):
        raise errors.not_found(f"no such endpoint: /api/{rest}")

    # -- static (mounted last so /api wins) --------------------------------
    if STATIC_DIR.exists():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

    return app
