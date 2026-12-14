"""Read-only /admin pages. Login and logout are the only POST routes.

Nothing in this router updates a request, places a call, or changes settings.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.templating import Jinja2Templates

from app import __version__, clock
from app.admin.dashboard import filter_input_from_strings, load_dashboard
from app.admin.limiter import login_limiter, rate_limit_key
from app.admin.passwords import verify_password
from app.admin.redact import known_secrets, scrub_html
from app.admin.session import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    SessionClaims,
    cookie_secure,
    issue_csrf,
    issue_session,
    read_csrf,
    read_session,
    secret_text,
    tokens_match,
)
from app.config import Settings

logger = logging.getLogger("speakease.admin")

router = APIRouter(prefix="/admin", include_in_schema=False)
_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))

_NOT_FOUND_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Not found</title></head>
<body><p>Not found.</p></body></html>"""
_ERROR_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Dashboard unavailable</title></head>
<body><p>The dashboard could not load requests.</p></body></html>"""
_CSRF_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Form expired</title></head>
<body><p>That form expired. Go back and try again.</p></body></html>"""


class LoginRequired(Exception):
    """An /admin page was opened without a valid session."""


def login_required_handler(_request: Request, _exc: LoginRequired) -> RedirectResponse:
    return _finish(RedirectResponse(url="/admin/login", status_code=303))


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request) -> Response:
    if _current_session(request) is not None:
        return _finish(RedirectResponse(url="/admin", status_code=303))
    return _login_page(request, error="", status_code=200)


@router.post("/login")
async def login_submit(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    secret = secret_text(settings.admin_session_secret)
    form = await _form(request)
    password = form.get("password", "")
    if secret is not None and not _csrf_ok(request, secret, form.get("csrf_token", "")):
        logger.warning("admin login rejected missing csrf")
        return _login_page(request, error="Refresh the page and try again.", status_code=403)

    address = _client_address(request)
    now = clock.utcnow().timestamp()
    limit = settings.admin_login_max_failures
    window = float(settings.admin_login_window_seconds)
    if login_limiter.blocked(address, now=now, limit=limit, window=window):
        logger.warning("admin login rate limited")
        return _limited(request, address, now, window)

    stored_hash = secret_text(settings.admin_password_hash)
    # Always run the hash check so a missing hash is not a fast rejection.
    verified = verify_password(password, stored_hash)
    if secret is None or stored_hash is None or not verified:
        blocked = login_limiter.record_failure(address, now=now, limit=limit, window=window)
        logger.warning("admin login failed")
        if blocked:
            return _limited(request, address, now, window)
        return _login_page(request, error="Invalid credentials.", status_code=401)

    login_limiter.clear(address)
    token, _csrf = issue_session(secret, ttl_seconds=settings.admin_session_ttl_seconds)
    logger.info("admin login succeeded")
    response = RedirectResponse(url="/admin", status_code=303)
    _set_cookie(
        response,
        SESSION_COOKIE,
        token,
        max_age=settings.admin_session_ttl_seconds,
        settings=settings,
    )
    _clear_cookie(response, CSRF_COOKIE, settings)
    return _finish(response)


@router.post("/logout")
async def logout(request: Request) -> Response:
    identity = _require_session(request)
    form = await _form(request)
    if not tokens_match(form.get("csrf_token", ""), identity.csrf_token):
        return _finish(HTMLResponse(_CSRF_HTML, status_code=403))
    response = RedirectResponse(url="/admin/login", status_code=303)
    _clear_cookie(response, SESSION_COOKIE, request.app.state.settings)
    _clear_cookie(response, CSRF_COOKIE, request.app.state.settings)
    return _finish(response)


@router.get("/logout")
def logout_get(request: Request) -> Response:
    if _current_session(request) is None:
        raise LoginRequired()
    return _finish(RedirectResponse(url="/admin", status_code=303))


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> Response:
    identity = _require_session(request)
    settings: Settings = request.app.state.settings
    filters = filter_input_from_strings(
        from_date=request.query_params.get("from_date", ""),
        to_date=request.query_params.get("to_date", ""),
        request_id=request.query_params.get("request_id", ""),
        scenario_type=request.query_params.get("scenario_type", ""),
        status=request.query_params.get("status", ""),
        outcome=request.query_params.get("outcome", ""),
    )
    try:
        factory = request.app.state.session_factory
        with factory() as db:
            page = load_dashboard(db, filters, known_secrets(settings))
    except Exception:
        logger.error("admin dashboard query failed")
        return _finish(HTMLResponse(_ERROR_HTML, status_code=500))
    return _render(
        "admin/dashboard.html",
        {"page": page, "csrf_token": identity.csrf_token, "version": __version__},
        settings,
    )


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def unknown(request: Request, path: str) -> Response:
    del path
    _require_session(request)
    return _finish(HTMLResponse(_NOT_FOUND_HTML, status_code=404))


def _login_page(request: Request, *, error: str, status_code: int) -> Response:
    settings: Settings = request.app.state.settings
    secret = secret_text(settings.admin_session_secret)
    csrf_token = ""
    csrf_cookie: str | None = None
    if secret is not None:
        csrf_cookie, csrf_token = issue_csrf(secret, ttl_seconds=settings.admin_session_ttl_seconds)
    response = _render(
        "admin/login.html",
        {"error": error, "csrf_token": csrf_token, "version": __version__},
        settings,
        status_code=status_code,
    )
    if csrf_cookie is not None:
        _set_cookie(response, CSRF_COOKIE, csrf_cookie, max_age=min(1800, settings.admin_session_ttl_seconds), settings=settings)
    return response


def _limited(request: Request, address: str, now: float, window: float) -> Response:
    response = _login_page(request, error="Too many attempts. Try again later.", status_code=429)
    response.headers["Retry-After"] = str(login_limiter.retry_after(address, now=now, window=window))
    return response


def _current_session(request: Request) -> SessionClaims | None:
    settings: Settings = request.app.state.settings
    secret = secret_text(settings.admin_session_secret)
    if secret is None:
        return None
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    return read_session(token, secret)


def _require_session(request: Request) -> SessionClaims:
    identity = _current_session(request)
    if identity is None:
        raise LoginRequired()
    return identity


def _csrf_ok(request: Request, secret: str, form_token: str) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    expected = read_csrf(cookie, secret) if cookie else None
    return tokens_match(form_token, expected)


async def _form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "")
    if (
        "application/x-www-form-urlencoded" not in content_type
        and "multipart/form-data" not in content_type
    ):
        return {}
    try:
        parsed = await request.form()
    except Exception:
        return {}
    values: dict[str, str] = {}
    for key in ("password", "csrf_token"):
        item = parsed.get(key)
        if isinstance(item, str):
            values[key] = item
    return values


def _client_address(request: Request) -> str:
    settings: Settings = request.app.state.settings
    socket_host = None if request.client is None else request.client.host
    return rate_limit_key(
        socket_host=socket_host,
        forwarded_for=request.headers.get("x-forwarded-for"),
        trusted_hops=settings.trusted_proxy_hops,
    )


def _render(name: str, context: dict[str, object], settings: Settings, *, status_code: int = 200) -> HTMLResponse:
    html = scrub_html(_TEMPLATES.get_template(name).render(context), settings)
    return _finish(HTMLResponse(html, status_code=status_code))


def _set_cookie(response: Response, key: str, value: str, *, max_age: int, settings: Settings) -> None:
    response.set_cookie(key, value, max_age=max_age, **_cookie_flags(settings))


def _clear_cookie(response: Response, key: str, settings: Settings) -> None:
    response.delete_cookie(key, **_cookie_flags(settings))


def _cookie_flags(settings: Settings) -> dict[str, object]:
    return {
        "path": "/admin",
        "httponly": True,
        "secure": cookie_secure(settings),
        "samesite": "lax",
    }


def _finish(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
